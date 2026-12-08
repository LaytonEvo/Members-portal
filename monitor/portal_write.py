"""The only place the monitor can change the portal.

Kept apart from portal.py (which stays GET-only) and deliberately narrow:
- one operation: PATCH a member deal, and only its status or display RRP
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

ALLOWED_FIELDS = {"status", "rrp"}
KINDS = {"retire": "Retire deal", "fix_rrp": "Correct RRP"}


class WriteRefused(Exception):
    pass


def build_payload(kind: str, detail: dict) -> dict:
    if kind == "retire":
        return {"status": "INACTIVE"}
    if kind == "fix_rrp":
        prices = detail.get("shopify_prices") or []
        if len(prices) != 1:
            raise WriteRefused("This product has more than one shop price, so the RRP needs choosing by hand.")
        return {"rrp": prices[0]}
    raise WriteRefused(f"Unknown action {kind}")


def sent_today() -> int:
    with session() as s:
        return s.scalar(select(func.count()).select_from(Action)
                        .where(Action.requested_at > utcnow() - timedelta(hours=24))) or 0


def apply(kind: str, deal_id: int, title: str, check: str, detail: dict, approved_by: str,
          transport: httpx.BaseTransport | None = None) -> Action:
    """Record, send once, record the outcome. Returns the action row."""
    if not settings.writes_enabled:
        raise WriteRefused("Changes are switched off (WRITES_ENABLED is not 1).")
    if not settings.agent_api_key:
        raise WriteRefused("AGENT_API_KEY is not set.")
    payload = build_payload(kind, detail)
    if not payload or set(payload) - ALLOWED_FIELDS:
        raise WriteRefused("That change is not allowed.")
    if sent_today() >= settings.max_writes_per_day:
        raise WriteRefused(f"Daily limit of {settings.max_writes_per_day} changes reached.")
    with session() as s:
        dup = s.scalar(select(Action).where(Action.deal_id == deal_id, Action.kind == kind,
                                            Action.status.in_(("sending", "confirmed", "unclear"))))
        if dup:
            raise WriteRefused("This change has already been sent for this deal.")
        act = Action(kind=kind, deal_id=deal_id, title=title, check=check, payload=payload,
                     before=detail, approved_by=approved_by[:60] or "unknown", status="sending")
        s.add(act)
        s.commit()  # on record before anything leaves
        act_id = act.id

    status, http_status, error, result = "unclear", None, None, None
    try:
        with httpx.Client(base_url=settings.portal_base_url, timeout=30, transport=transport) as c:
            r = c.request("PATCH", f"/api/agent/member-deals/{int(deal_id)}", json=payload,
                          headers={"Authorization": f"Bearer {settings.agent_api_key}"})
        http_status = r.status_code
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200:
            result = body.get("deal")
            ok = bool(result) and all(result.get(k) == v for k, v in payload.items())
            status = "confirmed" if ok else "unclear"
            if not ok:
                error = "Portal accepted the change but its reply did not show the new value."
        elif 400 <= r.status_code < 500:  # refused outright: nothing changed
            status, error = "failed", str(body.get("error") or f"HTTP {r.status_code}")[:500]
        else:
            error = f"HTTP {r.status_code}: the change may or may not have been made."
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: no reply, so the change may or may not have been made."

    with session() as s:
        act = s.get(Action, act_id)
        act.status, act.http_status, act.error, act.result, act.finished_at = status, http_status, error, result, utcnow()
        s.commit()
        return act
