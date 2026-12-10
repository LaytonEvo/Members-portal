"""The daily report job: read the portal, run the checks, store the result."""
from datetime import datetime, timezone

from . import alerts, checks
from .config import settings
from .portal import PortalError, ReadOnlyPortal, Shop


def run_daily(beat=lambda: None, portal: ReadOnlyPortal | None = None, shop: Shop | None = None,
              now: datetime | None = None):
    portal = portal or ReadOnlyPortal()
    now = now or datetime.now(timezone.utc)
    now_local = now.astimezone(settings.tz)
    findings: list[dict] = []
    skipped: list[str] = []

    # Reporting API is required: if it fails the whole run fails and is retried.
    metrics = portal.reporting("customer_metrics")
    beat()
    products = portal.reporting("member_products").get("products", [])
    beat()
    history = portal.reporting("membership_history", days=7).get("days", [])
    beat()
    findings += checks.check_member_products(products, now)
    findings += checks.check_portal_flags(products)

    if settings.check_shopify:
        findings += checks.check_against_shop(products, shop or Shop(), beat)
    else:
        skipped.append("shop comparison (CHECK_SHOPIFY=0)")

    # Agent API is optional and GET only. A failure here is reported, not fatal.
    if portal.has_agent_key:
        for name, fn in (
            ("agent deal records", lambda: checks.check_agent_deals(
                portal.agent("member_deals", limit=500, status="ACTIVE").get("deals", []), len(products))),
            ("instant deals", lambda: checks.check_instant_deals(
                portal.agent("instant_deals").get("deals", []), now)),
            ("giveaway and reward calendar", lambda: checks.check_calendar(portal, now_local)),
        ):
            try:
                findings += fn()
            except PortalError as e:
                skipped.append(f"{name} ({e})")
                findings.append(checks.finding("check_skipped", "warning", f"Could not check {name}: {e}"))
            beat()
    else:
        skipped.append("instant deals, giveaway, rewards, stored RRP (AGENT_API_KEY not set)")

    counts = {"action": 0, "warning": 0, "info": 0}
    by_check: dict[str, int] = {}
    for f in findings:
        counts[f["severity"]] += 1
        by_check[f["check"]] = by_check.get(f["check"], 0) + 1
    last_day = history[-1] if history else {}
    summary = {
        "member_deals": len(products),
        "paid_members": metrics.get("memberships", {}).get("totalPaid"),
        "members_by_tier": last_day.get("byTier"),
        "joined_7d": sum(d.get("started", 0) for d in history),
        "cancelled_7d": sum(d.get("cancelled", 0) for d in history),
        "active_90d": metrics.get("customers", {}).get("activeLast90Days"),
        "findings": counts,
        "by_check": by_check,
        "skipped": skipped,
    }
    return summary, findings


def announce(summary: dict, slot: str) -> None:
    """Morning message. Counts only: member prices never leave the database."""
    c = summary["findings"]
    lines = [f":white_check_mark: Portal daily check {slot}: {summary['member_deals']} member deals, "
             f"{summary['paid_members']} paid members (+{summary['joined_7d']} / -{summary['cancelled_7d']} in 7 days).",
             f"{c['action']} need action, {c['warning']} warnings, {c['info']} notes."]
    top = sorted(summary["by_check"].items(), key=lambda kv: -kv[1])[:6]
    if top:
        lines.append(", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in top))
    if summary["skipped"]:
        lines.append("Skipped: " + "; ".join(summary["skipped"]))
    alerts.send("\n".join(lines))
