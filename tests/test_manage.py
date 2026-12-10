import json

import httpx
import pytest
from fastapi.testclient import TestClient

from monitor import dashboard, manage, portal_write, terms
from monitor.config import settings
from monitor.db import Action, GiveawayTerms, Setting, session
from monitor.web import app

GOOD = {"shopify_product_id": "123", "discount_percent": 40, "qty": 5, "start": "2026-12-12T08:00:00Z"}
ONCE = {k: "x" for k in terms.ONCE}
EACH = {k: "y" for k in terms.EACH}


def setup():
    object.__setattr__(settings, "writes_enabled", True)
    object.__setattr__(settings, "agent_api_key", "a")
    object.__setattr__(settings, "max_writes_per_day", 30)
    object.__setattr__(settings, "dashboard_password", "pw")
    dashboard._fails.clear()


def signed_in_client():
    c = TestClient(app, follow_redirects=False, base_url="https://testserver")
    c.cookies.set(dashboard.COOKIE, c.post("/login", content="password=pw").cookies[dashboard.COOKIE])
    return c


def test_instant_create_rules():
    assert portal_write.validate("instant_create", dict(GOOD)) == GOOD
    for bad in ({"allow_below_cost": True}, {"discount_percent": 95}, {"discount_percent": 40.5}, {"qty": 0},
                {"qty": 501}, {"start": "tomorrow"}, {"end": "2026-12-11T08:00:00Z"}, {"status": "LIVE"},
                {"shopify_product_id": "abc"}, {"rrp": 1}):
        with pytest.raises(portal_write.WriteRefused):
            portal_write.validate("instant_create", {**GOOD, **bad})


def test_edit_and_giveaway_rules():
    portal_write.validate("instant_edit", {"status": "INACTIVE"})
    portal_write.validate("giveaway_save", {"year": 2026, "month": 12, "title": "Bag", "status": "DRAFT"})
    for kind, bad in (("instant_edit", {}), ("instant_edit", {"allow_below_cost": True}),
                      ("instant_edit", {"discount_percent": 0}), ("giveaway_save", {"year": 2026, "month": 13, "title": "x"}),
                      ("giveaway_save", {"year": 2026, "month": 12, "title": " "}),
                      ("giveaway_save", {"year": 2026, "month": 12, "title": "x", "status": "WON"}),
                      ("giveaway_save", {"year": 2026, "month": 12, "title": "x", "winner": "me"})):
        with pytest.raises(portal_write.WriteRefused):
            portal_write.validate(kind, bad)


def test_create_sends_idempotency_key_once_and_logs():
    setup()
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, json.loads(req.content), req.headers.get("idempotency-key"),
                     req.headers.get("x-actor")))
        return httpx.Response(201, json={"deal": {"id": 90}})
    a = portal_write.send_manual("instant_create", 0, "Bag", dict(GOOD), "Layton", "key1", httpx.MockTransport(handler))
    assert seen == [("POST", "/api/agent/instant-deals", GOOD, "key1", "dashboard:Layton")]
    assert a.status == "confirmed" and a.before == {"idempotency_key": "key1"}


def test_unclear_and_refused_are_recorded_not_retried():
    setup()
    n = []
    t = lambda code: httpx.MockTransport(lambda r: n.append(1) or httpx.Response(code, json={"error": "below cost"}))
    assert portal_write.send_manual("instant_create", 0, "B", dict(GOOD), "L", "k", t(422)).error == "below cost"
    assert portal_write.send_manual("instant_create", 0, "B", dict(GOOD), "L", "k", t(502)).status == "unclear"
    assert portal_write.send_manual("instant_create", 0, "B", dict(GOOD), "L", "k", t(409)).status == "unclear"
    assert len(n) == 3


def test_terms_gaps_and_public_page():
    setup()
    b = terms.build("2026-12", {}, {}, "Ping Bag", "https://x/terms/2026-12")
    assert "PROMOTER LEGAL NAME" in b["missing"] and "Ping Bag" in b["clauses"][6][1]
    full = terms.build("2026-12", ONCE, EACH, "Ping Bag", "https://x/terms/2026-12")
    assert full["missing"] == [] and "TikTok" in full["short"]["TikTok"] and full["title"].startswith("December 2026")
    c = TestClient(app)
    with session() as s:
        s.add(GiveawayTerms(ym="2026-12", fields={**EACH, "prize": "Ping Bag", "link": "l"}, published=True))
        s.commit()
    assert c.get("/terms/2026-12").status_code == 404  # company details missing: never public with gaps
    with session() as s:
        s.add(Setting(key="giveaway_once", value=ONCE))
        s.commit()
    r = c.get("/terms/2026-12")
    assert r.status_code == 200 and "Ping Bag" in r.text and "[" not in r.text.split("<h1>")[1]
    with session() as s:
        s.get(GiveawayTerms, "2026-12").published = False
        s.commit()
    assert c.get("/terms/2026-12").status_code == 404  # drafts are not public


def test_pages_need_sign_in():
    setup()
    c = TestClient(app, follow_redirects=False)
    for path in ("/instant", "/giveaway", "/how", "/rewards", "/reprice?deal=1", "/giveaway/settings", "/giveaway/terms?ym=2026-12"):
        assert c.get(path).status_code == 303
    assert c.post("/confirm", content="x=1").status_code == 303


def test_giveaway_cannot_go_live_without_terms_and_confirm_is_tamper_proof(monkeypatch):
    setup()
    sent = []
    monkeypatch.setattr(portal_write, "send_manual",
                        lambda *a, **k: sent.append(a) or Action(status="confirmed", title=a[2]))
    c = signed_in_client()
    live = "ym=2026-12&title=Ping+Bag&status=LIVE&" + "&".join(f"{k}=y" for k in terms.EACH)
    assert c.post("/giveaway/preview", content=live).status_code == 400  # company details missing
    draft = c.post("/giveaway/preview", content=live.replace("LIVE", "DRAFT"))
    assert draft.status_code == 200 and sent == []  # preview sends nothing
    payload = draft.text.split('name=payload value="')[1].split('"')[0]
    import html
    payload = html.unescape(payload)
    sig = draft.text.split("name=sig value=")[1].split(">")[0]
    csrf = draft.text.split("name=csrf value=")[1].split(">")[0]
    from urllib.parse import quote
    tampered = payload.replace("DRAFT", "LIVE")
    assert c.post("/confirm", content=f"payload={quote(tampered)}&sig={sig}&csrf={csrf}&who=L").status_code == 400
    ok = c.post("/confirm", content=f"payload={quote(payload)}&sig={sig}&csrf={csrf}&who=Layton")
    assert ok.status_code == 200 and sent[0][0] == "giveaway_save" and sent[0][1] == 202612
    assert sent[0][3] == {"year": 2026, "month": 12, "title": "Ping Bag", "status": "DRAFT"}
    with session() as s:
        row = s.get(GiveawayTerms, "2026-12")
        assert row.fields["prize"] == "Ping Bag" and row.published is False
        assert row.fields["link"] == "https://testserver/terms/2026-12"


def test_instant_preview_builds_request_from_shop_product(monkeypatch):
    setup()

    class FakeShop:
        def product(self, handle):
            assert handle == "ping-bag"
            return {"id": 555, "title": "Ping Bag", "variants": [{"price": 10000}, {"price": 12000}]}
    monkeypatch.setattr(manage, "Shop", FakeShop)
    c = signed_in_client()
    r = c.post("/instant/preview", content="link=https%3A%2F%2Fevolutiongolf.co.uk%2Fproducts%2Fping-bag%3Fx%3D1"
                                           "&discount=40&qty=5&start=2026-12-12T08%3A00&status=INACTIVE")
    assert r.status_code == 200 and "£60 to £72" in r.text
    import html
    body = json.loads(html.unescape(r.text.split('name=payload value="')[1].split('"')[0]))["body"]
    assert body == {"shopify_product_id": "555", "discount_percent": 40, "qty": 5,
                    "start": "2026-12-12T08:00:00Z", "status": "INACTIVE"}
    assert c.post("/instant/preview", content="link=ping-bag&discount=95&qty=5&start=2026-12-12T08%3A00").status_code == 400


def test_how_page_reflects_live_settings():
    setup()
    c = signed_in_client()
    on = c.get("/how").text
    assert "Refresh from Shopify" in on and ">On<" in on and "0 of 30" in on
    object.__setattr__(settings, "writes_enabled", False)
    assert ">Off<" in c.get("/how").text


REWARD = {"year": 2027, "month": 1, "reward_type": "DISCOUNT", "title": "January voucher",
          "values": {"club_access": 10, "evolution_pro": 10, "annual_pro": 10}}


def test_reward_and_reprice_rules():
    portal_write.validate("reward_save", dict(REWARD))
    portal_write.validate("deal_reprice", {"member_price": 99.5})
    bad_rewards = ({"values": {"club_access": 10}}, {"reward_type": "CASH"}, {"title": ""},
                   {"values": {"club_access": 600, "evolution_pro": 1, "annual_pro": 1}},
                   {"discount_type": "PERCENTAGE", "values": {"club_access": 150, "evolution_pro": 1, "annual_pro": 1}},
                   {"reward_type": "LOYALTY_POINTS", "values": {"club_access": 1.5, "evolution_pro": 1, "annual_pro": 1}},
                   {"values": {"club_access": 0, "evolution_pro": 0, "annual_pro": 0}}, {"shipping_perk": "x"}, {"winner": 1})
    for bad in bad_rewards:
        with pytest.raises(portal_write.WriteRefused):
            portal_write.validate("reward_save", {**REWARD, **bad})
    for bad in ({"member_price": 0}, {"member_price": "9"}, {"member_price": 9, "status": "INACTIVE"}, {"rrp": 9}):
        with pytest.raises(portal_write.WriteRefused):
            portal_write.validate("deal_reprice", bad)


def test_reward_preview_builds_the_request():
    setup()
    c = signed_in_client()
    r = c.post("/rewards/preview", content="ym=2027-01&reward_type=DISCOUNT&title=January+voucher&discount_type=FIXED_AMOUNT"
                                           "&club_access=10&evolution_pro=10&annual_pro=10&is_active=1&shipping_perk=ignored")
    assert r.status_code == 200 and "£10 / £10 / £10" in r.text
    import html
    body = json.loads(html.unescape(r.text.split('name=payload value="')[1].split('"')[0]))["body"]
    assert body == {**REWARD, "is_active": True, "discount_type": "FIXED_AMOUNT"}


def test_reprice_limits_and_two_step_send(monkeypatch):
    setup()
    deal = {"id": 7, "title": "Mizuno Bag", "member_price": 119, "link": "https://evolutiongolf.co.uk/products/bag"}
    monkeypatch.setattr(manage, "_reprice_data", lambda i: (deal, 99.0))
    c = signed_in_client()
    assert "£99" in c.get("/reprice?deal=7").text
    assert c.post("/reprice/preview", content="deal=7&price=105").status_code == 400  # above the shop price
    assert c.post("/reprice/preview", content="deal=7&price=119").status_code == 400
    ok = c.post("/reprice/preview", content="deal=7&price=99")
    assert ok.status_code == 200 and "£84.15" in ok.text and "saving 15%" in ok.text
    import html
    from urllib.parse import quote
    payload = html.unescape(ok.text.split('name=payload value="')[1].split('"')[0])
    sig = ok.text.split("name=sig value=")[1].split(">")[0]
    csrf = ok.text.split("name=csrf value=")[1].split(">")[0]
    calls = []
    monkeypatch.setattr(portal_write, "send_manual",
                        lambda *a, **k: calls.append(("patch", a[0], a[1], a[3])) or Action(status="confirmed", title=a[2]))
    monkeypatch.setattr(portal_write, "apply",
                        lambda *a, **k: calls.append(("then", a[0], a[1])) or Action(status="confirmed", title=a[2]))
    done = c.post("/confirm", content=f"payload={quote(payload)}&sig={sig}&csrf={csrf}&who=Layton")
    assert done.status_code == 200 and "refreshed" in done.text
    assert calls == [("patch", "deal_reprice", 7, {"member_price": 99.0}), ("then", "refresh", 7)]
    calls.clear()  # if the price change is refused, the refresh is never sent
    monkeypatch.setattr(portal_write, "send_manual",
                        lambda *a, **k: calls.append("patch") or Action(status="failed", title=a[2], error="no"))
    c.post("/confirm", content=f"payload={quote(payload)}&sig={sig}&csrf={csrf}&who=Layton")
    assert calls == ["patch"]
