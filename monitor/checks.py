"""The daily checks. Report only: nothing here changes the portal.

Each check returns a list of findings: dicts with check, severity, title, detail.
Severity: action (someone should fix this), warning, info.
"""
import time
from datetime import datetime

from .config import settings
from .portal import ReadOnlyPortal, Shop


def finding(check: str, severity: str, title: str, **detail) -> dict:
    return {"check": check, "severity": severity, "title": title, "detail": detail}


def _parse(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def check_member_products(products: list[dict], now: datetime) -> list[dict]:
    """Reporting API: the prices members actually pay."""
    out = []
    for p in products:
        ends = _parse(p.get("ends_at"))
        if ends and ends < now:
            out.append(finding("deal_ended", "action", f"{p['title']}: deal end date has passed",
                               deal_id=p["deal_id"], ends_at=p["ends_at"]))
        if not p.get("available"):
            out.append(finding("deal_unavailable", "warning", f"{p['title']}: not available to buy",
                               deal_id=p["deal_id"]))
        for v in p.get("variants", []):
            rrp, mp = v.get("rrp"), v.get("member_price")
            if not rrp or mp is None:
                out.append(finding("deal_price_missing", "action", f"{p['title']}: price missing",
                                   deal_id=p["deal_id"], variant=v.get("title")))
                continue
            saving = round((1 - mp / rrp) * 100, 1)
            if saving < settings.min_saving_pct - 0.05:
                out.append(finding("deal_low_saving", "action",
                                   f"{p['title']}: member saving is {saving}%, below the {settings.min_saving_pct:g}% minimum",
                                   deal_id=p["deal_id"], variant=v.get("title"), rrp=rrp,
                                   member_price=mp, saving_pct=saving))
    return out


REASONS = {
    "member_price_above_live_price": "shop now sells below the member price",
    "product_not_found": "product deleted on Shopify",
    "product_not_active": "product is draft or archived on Shopify",
    "sold_out": "sold out",
    "no_matching_variants": "none of its variants exist any more",
    "missing_shopify_product_id": "not linked to a Shopify product",
    "rrp_above_live_price": "RRP shown is above the shop price",
    "stored_prices_stale": "stored prices differ from Shopify",
}


def check_portal_flags(products: list[dict]) -> list[dict]:
    """What the portal's own daily Shopify check says, so the two views can be compared."""
    out = []
    for p in products:
        reasons = p.get("review_reasons") or []
        if p.get("needs_review") and reasons:
            out.append(finding("portal_flag", "info",
                               f"{p['title']}: " + ", ".join(REASONS.get(r, r) for r in reasons),
                               deal_id=p["deal_id"], reasons=reasons))
    return out


def check_against_shop(products: list[dict], shop: Shop, beat=lambda: None) -> list[dict]:
    """Compare what the portal believes with the live public storefront."""
    out, errors = [], 0
    for p in products:
        beat()
        handle = p.get("shopify_handle")
        if not handle:
            continue
        try:
            live = shop.product(handle)
        except Exception:
            errors += 1
            if errors >= 10:  # the shop is blocking or down: stop, do not hammer it
                break
            continue
        time.sleep(0.25)
        if live is None:
            out.append(finding("deal_product_gone", "action", f"{p['title']}: product no longer on the shop",
                               deal_id=p["deal_id"], handle=handle))
            continue
        if p.get("available") and not live.get("available"):
            out.append(finding("deal_sold_out", "action", f"{p['title']}: sold out on the shop but still shown as available",
                               deal_id=p["deal_id"]))
        live_prices = {str(v["id"]): v["price"] / 100 for v in live.get("variants", [])}
        # One finding per deal, however many sizes or colours are affected.
        no_saving, drift = [], []
        for v in p.get("variants", []):
            pub = live_prices.get(str(v.get("shopify_variant_id")))
            mp = v.get("member_price")
            if pub is None or mp is None:
                continue
            row = {"variant": v.get("title"), "rrp": v.get("rrp"), "member_price": mp, "public_price": pub}
            if pub <= mp:
                no_saving.append(row)
            elif v.get("rrp") and abs(pub - v["rrp"]) > 0.01:
                drift.append(row)
        if no_saving:
            out.append(finding("deal_no_saving", "action",
                               f"{p['title']}: shop price is the same as or lower than the member price",
                               deal_id=p["deal_id"], variants=no_saving))
        elif drift:
            out.append(finding("deal_rrp_drift", "warning",
                               f"{p['title']}: RRP in the portal does not match the shop price, so the saving shown is wrong",
                               deal_id=p["deal_id"], variants=drift))
    if errors:
        out.append(finding("shop_unreachable", "warning",
                           f"Could not read {errors} product(s) from the shop; shop comparison is incomplete",
                           errors=errors))
    return out


def check_agent_deals(deals: list[dict], reporting_count: int) -> list[dict]:
    """Agent API deal records: stored RRP against the Shopify price held alongside it."""
    out = []
    for d in deals:
        if d.get("status") != "ACTIVE":
            continue
        prices = {v.get("shopify_price") for v in d.get("variants", []) if v.get("shopify_price") is not None}
        if prices and d.get("rrp") is not None and d["rrp"] not in prices:
            out.append(finding("deal_stored_rrp_wrong", "action",
                               f"{d['title']}: stored RRP {d['rrp']:g} matches no Shopify variant price",
                               deal_id=d["id"], rrp=d["rrp"], shopify_prices=sorted(prices)))
    if len(deals) < reporting_count:
        out.append(finding("agent_list_short", "info",
                           f"Agent API lists {len(deals)} deals but {reporting_count} are live; its list is capped",
                           agent=len(deals), reporting=reporting_count))
    return out


def check_instant_deals(deals: list[dict], now: datetime) -> list[dict]:
    live = [d for d in deals if d.get("status") == "ACTIVE"
            and (_parse(d.get("start")) or now) <= now <= (_parse(d.get("end")) or now)]
    stale = [d for d in deals if d.get("status") == "ACTIVE" and (_parse(d.get("end")) or now) < now]
    out = []
    if not live:
        last = max((_parse(d["end"]) for d in deals if d.get("end")), default=None)
        out.append(finding("no_instant_deal", "warning", "No instant deal is live",
                           last_ended=last.isoformat() if last else None))
    if stale:
        out.append(finding("instant_deals_stale", "info",
                           f"{len(stale)} instant deals have ended but are still marked ACTIVE", count=len(stale)))
    return out


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def check_calendar(portal: ReadOnlyPortal, now_local: datetime) -> list[dict]:
    """Is there a giveaway and a reward for this month, and for next month once we are close?"""
    out = []
    months = [(now_local.year, now_local.month, "action")]
    if now_local.day >= 20:
        months.append((*_next_month(now_local.year, now_local.month), "warning"))
    cache: dict[tuple[str, int], list] = {}

    def fetch(name: str, year: int, key: str) -> list:
        if (name, year) not in cache:
            cache[(name, year)] = portal.agent(name, year=year).get(key, [])
        return cache[(name, year)]

    for year, month, sev in months:
        label = f"{year}-{month:02d}"
        g = [c for c in fetch("giveaway", year, "campaigns") if c.get("month") == month]
        if not g:
            out.append(finding("giveaway_missing", sev, f"No giveaway set up for {label}", month=label))
        elif (year, month) == (now_local.year, now_local.month) and not any(c.get("status") == "LIVE" for c in g):
            out.append(finding("giveaway_not_live", "action", f"Giveaway for {label} exists but is not live",
                               month=label, status=g[0].get("status")))
        r = [x for x in fetch("monthly_rewards", year, "rewards") if x.get("month") == month and x.get("is_active")]
        if not r:
            out.append(finding("reward_missing", sev, f"No active monthly reward for {label}", month=label))
    return out
