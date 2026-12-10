import httpx
import pytest
from fastapi.testclient import TestClient

from monitor import dashboard, portal_write, runner
from monitor.config import settings
from monitor.db import Action, Finding, JobRun, session, utcnow
from monitor.web import app


def setup(enabled=True):
    object.__setattr__(settings, "writes_enabled", enabled)
    object.__setattr__(settings, "agent_api_key", "a")
    object.__setattr__(settings, "max_writes_per_day", 30)


def transport(seen, status=200, body=None):
    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content.decode(), req.headers.get("x-actor")))
        return httpx.Response(status, json=body if body is not None else {"error": "nope"})
    return httpx.MockTransport(handler)


def go(kind, deal, seen, status=200, body=None, who="Layton", reconcile=None):
    return portal_write.apply(kind, deal, "Bag", "c", {"deal_id": deal}, who, transport(seen, status, body), reconcile)


def actions():
    with session() as s:
        return s.query(Action).all()


def test_off_by_default_sends_nothing():
    setup(enabled=False)
    seen = []
    with pytest.raises(portal_write.WriteRefused):
        go("retire", 1, seen)
    assert seen == [] and actions() == []


def test_retire_sends_one_patch_with_actor_and_is_logged():
    setup()
    seen = []
    a = go("retire", 314, seen, body={"deal": {"id": 314, "status": "INACTIVE"}})
    assert seen == [("PATCH", "/api/agent/member-deals/314", '{"status":"INACTIVE"}', "dashboard:Layton")]
    assert a.status == "confirmed" and a.approved_by == "Layton"
    with pytest.raises(portal_write.WriteRefused, match="already"):  # no double send
        go("retire", 314, seen)
    assert len(seen) == 1


def test_refresh_calls_and_can_be_repeated():
    setup()
    seen = []
    body = {"deal": {"id": 5, "status": "ACTIVE"}, "unchanged": False, "changed": {"variants_updated": 2}}
    assert go("refresh", 5, seen, body=body).status == "confirmed"
    assert go("refresh_rrp", 5, seen, body=body).status == "confirmed"
    assert go("refresh", 5, seen, body=body).status == "confirmed"  # safe to repeat
    assert [(m, p, b) for m, p, b, _ in seen] == [
        ("POST", "/api/agent/member-deals/5/refresh", "{}"),
        ("POST", "/api/agent/member-deals/5/refresh", '{"reset_rrp":true}'),
        ("POST", "/api/agent/member-deals/5/refresh", "{}")]


def test_only_the_three_known_operations_exist():
    assert set(portal_write.OPS) == {"retire", "refresh", "refresh_rrp"}
    assert {(m, sfx) for _, m, sfx, _ in portal_write.OPS.values()} == {("PATCH", ""), ("POST", "/refresh")}
    assert portal_write.OPS["retire"][3] == {"status": "INACTIVE"}
    with pytest.raises(portal_write.WriteRefused):
        portal_write.build_payload("delete")


def test_markup_refusal_is_explained_and_nothing_changes():
    setup()
    seen = []
    a = go("refresh", 7, seen, status=422, body={"reason": "member_price_above_live_price",
                                                 "cheapest_shopify_price": 99, "error": "x"})
    assert a.status == "failed" and "markup" in a.error and "£99" in a.error


def test_unclear_reply_is_not_retried_and_is_reconciled_by_reading():
    setup()
    seen = []
    assert go("retire", 2, seen, status=502).status == "unclear" and len(seen) == 1
    a = go("retire", 3, seen, status=502, reconcile=lambda k, d, t: ("confirmed", ""))
    assert a.status == "confirmed" and len(seen) == 2
    b = go("retire", 4, seen, status=502, reconcile=lambda k, d, t: ("failed", "still active"))
    assert b.status == "failed" and b.error == "still active"

    def boom(req):
        raise httpx.ConnectTimeout("t")
    c = portal_write.apply("retire", 5, "C", "c", {}, "L", httpx.MockTransport(boom), None)
    assert c.status == "unclear"


def test_daily_cap():
    setup()
    object.__setattr__(settings, "max_writes_per_day", 1)
    seen = []
    go("retire", 1, seen, body={"deal": {"status": "INACTIVE"}})
    with pytest.raises(portal_write.WriteRefused, match="limit"):
        go("retire", 2, seen)


def test_dashboard_needs_sign_in_csrf_and_an_offered_action(monkeypatch):
    setup()
    object.__setattr__(settings, "dashboard_password", "pw")
    dashboard._fails.clear()
    with session() as s:
        r = JobRun(job=runner.DAILY, slot="d", attempt=1, status="success", finished_at=utcnow(), summary={})
        s.add(r)
        s.flush()
        f = Finding(run_id=r.id, check="deal_rrp_drift", severity="warning", title="Bag: RRP wrong",
                    detail={"deal_id": 9, "variants": [{"variant": "Black", "rrp": 119, "member_price": 101.15, "public_price": 109}]})
        s.add(f)
        s.commit()
        fid = f.id
    calls = []
    monkeypatch.setattr(portal_write, "apply", lambda *a, **k: calls.append(a) or Action(status="confirmed", title="Bag"))
    c = TestClient(app, follow_redirects=False)
    assert c.post("/action", content=f"finding={fid}&kind=refresh&who=x").status_code == 303  # not signed in
    c.cookies.set(dashboard.COOKIE, c.post("/login", content="password=pw").cookies[dashboard.COOKIE])
    assert c.post("/action", content=f"finding={fid}&kind=refresh&who=x&csrf=bad").status_code == 400
    assert c.get(f"/action?finding={fid}&kind=retire").status_code == 404  # not offered for this finding
    page = c.get(f"/action?finding={fid}&kind=refresh")
    assert page.status_code == 200 and calls == []  # preview sends nothing
    token = page.text.split("name=csrf value=")[1].split(">")[0]
    assert c.post("/action", content=f"finding={fid}&kind=retire&who=L&csrf={token}").status_code == 404
    ok = c.post("/action", content=f"finding={fid}&kind=refresh&who=Layton&csrf={token}")
    assert ok.status_code == 200 and calls[0][:2] == ("refresh", 9) and calls[0][5] == "Layton"
    assert "Refresh from Shopify" in c.get("/").text
