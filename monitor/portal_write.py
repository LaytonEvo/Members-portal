"""The only place the monitor can change the portal.

Kept apart from portal.py (which stays GET-only) and deliberately narrow:
- on a member deal: PATCH its status (retire), and ask the portal to refresh it
  from Shopify (optionally resetting the display RRP)
- instant deals: create one, or edit a fixed list of fields
- giveaway: save one month's campaign
- every body is checked field by field; anything not on the list is refused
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
KINDS.update({"instant_create": "Create instant deal", "instant_edit": "Edit instant deal",
              "giveaway_save": "Save giveaway", "reward_save": "Save monthly reward",
              "deal_reprice": "Change portal price"})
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


# ---------------------------------------------------------------- instant deals and giveaways

MANUAL_OPS = {
    "instant_create": ("POST", "/api/agent/instant-deals"),
    "instant_edit": ("PATCH", "/api/agent/instant-deals/{id}"),
    "giveaway_save": ("PUT", "/api/agent/giveaway"),
    "reward_save": ("PUT", "/api/agent/monthly-rewards"),
    "deal_reprice": ("PATCH", "/api/agent/member-deals/{id}"),
}
TIERS = ("club_access", "evolution_pro", "annual_pro")
REWARD_TYPES = ("DISCOUNT", "LOYALTY_POINTS", "SHIPPING_PERK", "COMPETITION_ENTRIES")


def _iso(v) -> bool:
    from datetime import datetime
    try:
        return isinstance(v, str) and datetime.fromisoformat(v.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _whole(v, lo, hi) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def validate(kind: str, b: dict) -> dict:
    """Returns the body if every field is allowed and sane, else raises WriteRefused."""
    def need(cond, msg):
        if not cond:
            raise WriteRefused(msg)

    need(kind in MANUAL_OPS and isinstance(b, dict) and b, "Nothing to send.")
    if kind == "instant_create":
        allowed = {"shopify_product_id", "discount_percent", "qty", "start", "end", "title", "description", "status"}
        need(not set(b) - allowed, "That field cannot be set from the dashboard.")  # never allow_below_cost
        need(str(b.get("shopify_product_id", "")).isdigit(), "Product is missing.")
        need(_whole(b.get("discount_percent"), 1, 90), "Discount must be a whole number from 1 to 90.")
        need(_whole(b.get("qty"), 1, 500), "Quantity must be from 1 to 500.")
        need(_iso(b.get("start")), "Start time is missing.")
        need("end" not in b or (_iso(b["end"]) and b["end"] > b["start"]), "End must be after the start.")
        need(b.get("status", "ACTIVE") in ("ACTIVE", "INACTIVE"), "Unknown status.")
    elif kind == "instant_edit":
        allowed = {"status", "discount_percent", "qty_total", "qty_remaining", "start", "end", "title"}
        need(not set(b) - allowed, "That field cannot be changed from the dashboard.")
        need("discount_percent" not in b or _whole(b["discount_percent"], 1, 90), "Discount must be 1 to 90.")
        for k in ("qty_total", "qty_remaining"):
            need(k not in b or _whole(b[k], 0 if k == "qty_remaining" else 1, 500), "Quantity must be up to 500.")
        for k in ("start", "end"):
            need(k not in b or _iso(b[k]), "Dates must be valid.")
        need("status" not in b or b["status"] in ("ACTIVE", "INACTIVE"), "Unknown status.")
        need("title" not in b or (isinstance(b["title"], str) and b["title"].strip()), "Title cannot be blank.")
    elif kind == "deal_reprice":
        need(set(b) == {"member_price"}, "Only the portal price can be changed here.")
        v = b["member_price"]
        need(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 20000, "Enter a price in pounds.")
    elif kind == "reward_save":
        allowed = {"year", "month", "reward_type", "title", "description", "image_url", "is_active", "values",
                   "shipping_perk", "discount_type"}
        need(not set(b) - allowed, "That field cannot be set from the dashboard.")
        need(_whole(b.get("year"), 2024, 2100) and _whole(b.get("month"), 1, 12), "Month is missing.")
        need(b.get("reward_type") in REWARD_TYPES, "Choose a reward type.")
        need(isinstance(b.get("title"), str) and b["title"].strip(), "The title is missing.")
        vals = b.get("values")
        need(isinstance(vals, dict) and set(vals) == set(TIERS), "A value is needed for each membership level.")
        for v in vals.values():
            need(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0, "Values must be numbers.")
            if b["reward_type"] in ("LOYALTY_POINTS", "COMPETITION_ENTRIES"):
                need(float(v).is_integer(), "Points and entries must be whole numbers.")
        need(any(v > 0 for v in vals.values()), "At least one value must be above zero.")
        if b["reward_type"] == "DISCOUNT":
            need(b.get("discount_type", "FIXED_AMOUNT") in ("FIXED_AMOUNT", "PERCENTAGE"), "Unknown discount type.")
            cap = 100 if b.get("discount_type") == "PERCENTAGE" else 500
            need(max(vals.values()) <= cap, f"That voucher value is above the dashboard limit of {cap}.")
        else:
            need("discount_type" not in b, "Discount type only applies to vouchers.")
        need("shipping_perk" not in b or b["reward_type"] == "SHIPPING_PERK", "Shipping text only applies to shipping perks.")
        need("is_active" not in b or isinstance(b["is_active"], bool), "Bad value.")
        need("image_url" not in b or str(b["image_url"]).startswith("https://"), "Image link must start with https://")
    else:
        allowed = {"year", "month", "title", "description", "image_url", "status", "close_others"}
        need(not set(b) - allowed, "That field cannot be set from the dashboard.")
        need(_whole(b.get("year"), 2024, 2100) and _whole(b.get("month"), 1, 12), "Month is missing.")
        need(isinstance(b.get("title"), str) and b["title"].strip(), "The prize is missing.")
        need(b.get("status", "DRAFT") in ("DRAFT", "LIVE", "CLOSED"), "Unknown status.")
        need("image_url" not in b or str(b["image_url"]).startswith("https://"), "Image link must start with https://")
        need("close_others" not in b or isinstance(b["close_others"], bool), "Bad value.")
    return b


def send_manual(kind: str, target_id: int, title: str, body: dict, approved_by: str, idem_key: str | None = None,
                transport: httpx.BaseTransport | None = None) -> Action:
    """Record, send once, record the outcome. Same rules as apply()."""
    if not settings.writes_enabled:
        raise WriteRefused("Changes are switched off (WRITES_ENABLED is not 1).")
    if not settings.agent_api_key:
        raise WriteRefused("AGENT_API_KEY is not set.")
    validate(kind, body)
    if sent_today() >= settings.max_writes_per_day:
        raise WriteRefused(f"Daily limit of {settings.max_writes_per_day} changes reached.")
    method, path = MANUAL_OPS[kind]
    path = path.replace("{id}", str(int(target_id)))
    with session() as s:
        act = Action(kind=kind, deal_id=int(target_id), title=title[:300], check="manual", payload=body,
                     before={"idempotency_key": idem_key} if idem_key else None,
                     approved_by=approved_by[:60] or "unknown", status="sending")
        s.add(act)
        s.commit()
        act_id = act.id
    headers = {"Authorization": f"Bearer {settings.agent_api_key}", "X-Actor": _actor(approved_by)}
    if kind == "instant_create":
        headers["Idempotency-Key"] = (idem_key or f"dash-{act_id}")[:200]
    status, http_status, error, result = "unclear", None, None, None
    try:
        with httpx.Client(base_url=settings.portal_base_url, timeout=30, transport=transport) as c:
            r = c.request(method, path, json=body, headers=headers)
        http_status = r.status_code
        try:
            reply = r.json()
        except ValueError:
            reply = {}
        if r.status_code in (200, 201):
            status, result = "confirmed", reply
        elif r.status_code == 409:
            error = "The portal says an identical request is still being processed. Check the list before trying again."
        elif 400 <= r.status_code < 500:
            status, error = "failed", str(reply.get("error") or f"HTTP {r.status_code}")[:500]
        else:
            error = f"HTTP {r.status_code}: the change may or may not have been made."
    except httpx.HTTPError as ex:
        error = f"{type(ex).__name__}: no reply, so the change may or may not have been made."
    with session() as s:
        act = s.get(Action, act_id)
        act.status, act.http_status, act.error, act.result, act.finished_at = status, http_status, error, result, utcnow()
        s.commit()
        return act
