from datetime import datetime, timezone

from monitor import checks, watchdog
from monitor.db import JobRun, session

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)


def prod(**kw):
    p = {"deal_id": 1, "title": "Bag", "shopify_handle": "bag", "available": True, "ends_at": None,
         "variants": [{"shopify_variant_id": "11", "title": "Black", "rrp": 100, "member_price": 85}]}
    p.update(kw)
    return p


class FakeShop:
    def __init__(self, data):
        self.data = data

    def product(self, handle):
        d = self.data[handle]
        if isinstance(d, Exception):
            raise d
        return d


def kinds(fs):
    return [f["check"] for f in fs]


def test_healthy_deal_has_no_findings():
    assert checks.check_member_products([prod()], NOW) == []
    shop = FakeShop({"bag": {"available": True, "variants": [{"id": 11, "price": 10000}]}})
    assert checks.check_against_shop([prod()], shop) == []


def test_member_product_problems():
    fs = checks.check_member_products([
        prod(ends_at="2026-12-01T00:00:00.000Z"),
        prod(available=False),
        prod(variants=[{"title": "x", "rrp": 100, "member_price": 95}]),
        prod(variants=[{"title": "x", "rrp": None, "member_price": None}]),
    ], NOW)
    assert kinds(fs) == ["deal_ended", "deal_unavailable", "deal_low_saving", "deal_price_missing"]


def test_shop_comparison():
    shop = FakeShop({
        "gone": None,
        "soldout": {"available": False, "variants": [{"id": 11, "price": 10000}]},
        "cheaper": {"available": True, "variants": [{"id": 11, "price": 8000}]},
        "drift": {"available": True, "variants": [{"id": 11, "price": 12000}]},
        "err": RuntimeError("blocked"),
    })
    fs = checks.check_against_shop([prod(shopify_handle=h) for h in shop.data], shop)
    assert kinds(fs) == ["deal_product_gone", "deal_sold_out", "deal_no_saving", "deal_rrp_drift", "shop_unreachable"]


def test_agent_deals_and_instant_deals():
    deals = [{"id": 1, "title": "A", "status": "ACTIVE", "rrp": 99, "variants": [{"shopify_price": 79}]},
             {"id": 2, "title": "B", "status": "ACTIVE", "rrp": 79, "variants": [{"shopify_price": 79}]}]
    assert kinds(checks.check_agent_deals(deals, 5)) == ["deal_stored_rrp_wrong", "agent_list_short"]
    old = [{"status": "ACTIVE", "start": "2026-11-27T13:00:00.000Z", "end": "2026-11-28T13:00:00.000Z"}]
    assert kinds(checks.check_instant_deals(old, NOW)) == ["no_instant_deal", "instant_deals_stale"]
    live = [{"status": "ACTIVE", "start": "2026-12-04T08:00:00.000Z", "end": "2026-12-05T08:00:00.000Z"}]
    assert checks.check_instant_deals(live, NOW) == []


class FakePortal:
    def agent(self, name, year):
        if name == "giveaway":
            return {"campaigns": [{"month": 11, "status": "LIVE"}]}
        return {"rewards": [{"month": 12, "is_active": True}]}


def test_calendar_flags_missing_months():
    fs = checks.check_calendar(FakePortal(), datetime(2026, 12, 21, 9, 0))
    assert [(f["check"], f["detail"]["month"], f["severity"]) for f in fs] == [
        ("giveaway_missing", "2026-12", "action"),
        ("giveaway_missing", "2027-01", "warning"),
        ("reward_missing", "2027-01", "warning"),
    ]


def test_watchdog_alerts_once_then_reports_recovery(monkeypatch):
    sent = []
    monkeypatch.setattr(watchdog.alerts, "send", lambda t: sent.append(t))
    watchdog.main()
    watchdog.main()
    assert len(sent) == 1 and "not healthy" in sent[0]  # not repeated
    with session() as s:
        from monitor.db import utcnow
        s.add(JobRun(job="daily_report", slot="d", attempt=1, status="success", finished_at=utcnow()))
        s.commit()
    watchdog.main()
    assert "recovered" in sent[-1]


def test_portal_flags_are_reported():
    fs = checks.check_portal_flags([prod(), prod(needs_review=True, review_reasons=["sold_out", "new_reason"])])
    assert len(fs) == 1 and fs[0]["title"] == "Bag: sold out, new_reason"
