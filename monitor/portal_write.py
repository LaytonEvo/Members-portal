"""The only place the monitor can change the portal.

Kept apart from portal.py (which stays GET-only) and deliberately narrow:
- two operations on a member deal: PATCH its status (retire), and ask the
  portal to refresh it from Shopify (optionally resetting the display RRP)
- off unless WRITES_ENABLED=1
- never called by a scheduled job, only when a person approves in the dashboard
- never retried automatically; an unclear result is recorded as unclear
- every attempt is written to the actions table BEFORE it is sent, because the
  portal itself keeps no audit log of agent writes
"""
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from .config import settings
from .db import Action, session, utcnow

# kind -> (button label, method, path suffix, body). Nothing else can be sent.
OPS = {
    "retire": ("Retire deal", "PATCH", "", {"status": "INACTIVE"}),
    "refresh": ("Refresh from Shopify", "POST", "/refresh", {}),
    "refresh_rrp": ("Refresh and reset RRP", "POST", "/refresh", {"reset_rrp": True}),
}
KINDS = {k: v[0] for k, v in OPS.items()}
REPEATABLE = {"refresh", "refresh_rrp"}  # the portal documents these as safe to repeat
REFUSALS = {
    "member_price_above_live_price": "The shop now sells this below the member price, so refreshing would make "
                                     "it a markup. Lower the member price in the portal, or retire the deal.",
    "product_not_found": "The product no longer exists on Shopify. Retire the deal.",
    "no_matching_variants": "None of this deal's variants exist on Shopify any more. Retire the deal.",
    "missing_shopify_product_id": "This old deal is not linked to a Shopify product, so it cannot be refreshed.",
}


class WriteRefused(Exception):
    pass


def build_payload(kind: str, detail: dict | None = None) -> dict:
    if kind not in OPS:
        raise WriteRefused(f"Unknown action {kind}")
    return dict(OPS[kind][3])


def _actor(name: str) -> str:
    clean = "".join(ch for ch in name if ch.isascii() and ch.isprintable()).strip() or "unknown"
    return f"dashboard:{clean}"[:200]


def _reconcile(kind: str, deal_id: int, since) -> tuple[str, str] | None:
    """After an unclear reply, read the deal back (GET) to see whether the change landed."""
    from .db import aware
    from .portal import PortalError, ReadOnlyPortal
    try:
        deal = ReadOnlyPortal().agent_deal(deal_id)
    except (PortalError, httpx.HTTPError):
        return None
    if kind == "retire":
        return ("confirmed", "") if deal.get("status") == "INACTIVE" else (
            "failed", "No clear reply from the portal, and the deal is still active, so nothing changed.")
    ts = deal.get("shopify_refreshed_at")
    if ts:
        from datetime import datetime
        if datetime.fromisoformat(ts.replace("Z", "+00:00")) >= aware(since):
            return "confirmed", ""
    return "failed", "No clear reply from the portal, and the deal shows no refresh, so nothing changed."


def sent_today() -> int:
    with session() as s:
        return s.scalar(select(func.count()).select_from(Action)
                        .where(Action.requested_at > utcnow() - timedelta(hours=24))) or 0


def apply(kind: str, deal_id: int, title: str, check: str, detail: dict, approved_by: str,
          transport: httpx.BaseTransport | None = None, reconcile=_reconcile) -> Action:
    """Record, send once, record the outcome. Returns the action row."""
    if not settings.writes_enabled:
        raise WriteRefused("Changes are switched off (WRITES_ENABLED is not 1).")
    if not settings.agent_api_key:
        raise WriteRefused("AGENT_API_KEY is not set.")
    payload = build_payload(kind, detail)
    _, method, suffix, _ = OPS[kind]
    if sent_today() >= settings.max_writes_per_day:
        raise WriteRefused(f"Daily limit of {settings.max_writes_per_day} changes reached.")
    with session() as s:
        blocking = ("sending",) if kind in REPEATABLE else ("sending", "confirmed", "unclear")
        q = select(Action).where(Action.deal_id == deal_id, Action.kind == kind, Action.status.in_(blocking))
        if kind in REPEATABLE:  # a stuck "sending" row only blocks for a few minutes
            q = q.where(Action.requested_at > utcnow() - timedelta(minutes=5))
        dup = s.scalars(q).first()
        if dup:
            raise WriteRefused("This change has already been sent for this deal.")
        act = Action(kind=kind, deal_id=deal_id, title=title, check=check, payload=payload,
                     before=detail, approved_by=approved_by[:60] or "unknown", status="sending")
        s.add(act)
        s.commit()  # on record before anything leaves
        act_id, started = act.id, act.requested_at

    status, http_status, error, result = "unclear", None, None, None
    try:
        with httpx.Client(base_url=settings.portal_base_url, timeout=30, transport=transport) as c:
            r = c.request(method, f"/api/agent/member-deals/{int(deal_id)}{suffix}", json=payload,
                          headers={"Authorization": f"Bearer {settings.agent_api_key}",
                                   "X-Actor": _actor(approved_by)})
        http_status = r.status_code
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200:
            deal = body.get("deal") or {}
            result = {"deal": deal, "changed": body.get("changed"), "unchanged": body.get("unchanged")}
            ok = bool(deal) and (kind != "retire" or deal.get("status") == "INACTIVE")
            status = "confirmed" if ok else "unclear"
            if not ok:
                error = "Portal accepted the change but its reply did not show the new value."
            elif deal.get("needs_review"):
                error = "Done, but the portal still flags this deal: " + ", ".join(deal.get("review_reasons") or [])
        elif 400 <= r.status_code < 500:  # refused outright: nothing changed
            status = "failed"
            error = REFUSALS.get(body.get("reason")) or str(body.get("error") or f"HTTP {r.status_code}")[:500]
            if body.get("cheapest_shopify_price") is not None:
                error += f" Cheapest shop price now: £{body['cheapest_shopify_price']:g}."
        else:
            error = f"HTTP {r.status_code}: the change may or may not have been made."
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: no reply, so the change may or may not have been made."

    if status == "unclear" and reconcile:
        found = reconcile(kind, deal_id, started)
        if found:
            status, error = found[0], found[1] or None

    with session() as s:
        act = s.get(Action, act_id)
        act.status, act.http_status, act.error, act.result, act.finished_at = status, http_status, error, result, utcnow()
        s.commit()
        return act
