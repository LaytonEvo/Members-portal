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


def transport(seen, status=200, deal=None):
    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content.decode()))
        return httpx.Response(status, json={"deal": deal} if status == 200 else {"error": "nope"})
    return httpx.MockTransport(handler)


def actions():
    with session() as s:
        return s.query(Action).all()


def test_off_by_default_sends_nothing():
    setup(enabled=False)
    seen = []
    with pytest.raises(portal_write.WriteRefused):
        portal_write.apply("retire", 1, "Bag", "deal_sold_out", {"deal_id": 1}, "L", transport(seen))
    assert seen == [] and actions() == []


def test_retire_sends_one_patch_and_is_logged():
    setup()
    seen = []
    a = portal_write.apply("retire", 314, "Bag", "deal_sold_out", {"deal_id": 314}, "Layton",
                           transport(seen, deal={"id": 314, "status": "INACTIVE"}))
    assert seen == [("PATCH", "/api/agent/member-deals/314", '{"status":"INACTIVE"}')]
    assert a.status == "confirmed" and a.approved_by == "Layton"
    with pytest.raises(portal_write.WriteRefused, match="already"):  # no double send
        portal_write.apply("retire", 314, "Bag", "deal_sold_out", {"deal_id": 314}, "L", transport(seen))
    assert len(seen) == 1


def test_only_status_and_rrp_can_ever_be_sent():
    setup()
    assert portal_write.build_payload("fix_rrp", {"shopify_prices": [79]}) == {"rrp": 79}
    with pytest.raises(portal_write.WriteRefused):
        portal_write.build_payload("fix_rrp", {"shopify_prices": [79, 99]})
    with pytest.raises(portal_write.WriteRefused):
        portal_write.build_payload("delete", {})
    assert portal_write.ALLOWED_FIELDS == {"status", "rrp"}


def test_refusal_and_unclear_outcomes_are_recorded_and_not_retried():
    setup()
    seen = []
    a = portal_write.apply("retire", 1, "A", "c", {}, "L", transport(seen, status=422))
    assert a.status == "failed" and a.error == "nope"
    b = portal_write.apply("retire", 2, "B", "c", {}, "L", transport(seen, status=502))
    assert b.status == "unclear" and len(seen) == 2

    def boom(req):
        raise httpx.ConnectTimeout("t")
    c = portal_write.apply("retire", 3, "C", "c", {}, "L", httpx.MockTransport(boom))
    assert c.status == "unclear"


def test_daily_cap():
    setup()
    object.__setattr__(settings, "max_writes_per_day", 1)
    seen = []
    portal_write.apply("retire", 1, "A", "c", {}, "L", transport(seen, deal={"status": "INACTIVE"}))
    with pytest.raises(portal_write.WriteRefused, match="limit"):
        portal_write.apply("retire", 2, "B", "c", {}, "L", transport(seen))


def test_dashboard_needs_sign_in_and_csrf_to_send(monkeypatch):
    setup()
    object.__setattr__(settings, "dashboard_password", "pw")
    dashboard._fails.clear()
    with session() as s:
        r = JobRun(job=runner.DAILY, slot="d", attempt=1, status="success", finished_at=utcnow(), summary={})
        s.add(r)
        s.flush()
        f = Finding(run_id=r.id, check="deal_sold_out", severity="action", title="Bag: sold out", detail={"deal_id": 9})
        s.add(f)
        s.commit()
        fid = f.id
    calls = []
    monkeypatch.setattr(portal_write, "apply", lambda *a, **k: calls.append(a) or Action(status="confirmed", title="Bag"))
    c = TestClient(app, follow_redirects=False)
    assert c.post("/action", content=f"finding={fid}&who=x").status_code == 303  # not signed in
    c.cookies.set(dashboard.COOKIE, c.post("/login", content="password=pw").cookies[dashboard.COOKIE])
    assert c.post("/action", content=f"finding={fid}&who=x&csrf=bad").status_code == 400
    page = c.get(f"/action?finding={fid}")
    assert page.status_code == 200 and calls == []  # preview sends nothing
    token = page.text.split("name=csrf value=")[1].split(">")[0]
    ok = c.post("/action", content=f"finding={fid}&who=Layton&csrf={token}")
    assert ok.status_code == 200 and calls[0][:2] == ("retire", 9) and calls[0][5] == "Layton"
    assert "Retire deal" in c.get("/").text
