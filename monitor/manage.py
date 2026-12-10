"""Dashboard pages for instant deals and giveaways.

Every change goes through the same steps: a form, a preview page that sends
nothing, then a named approval. The preview carries the exact request in a
signed hidden field, so what was previewed is what gets sent.
"""
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from html import escape as e
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import portal_write, terms
from .config import settings
from .dashboard import NAV, _box, _csrf, _money, page, signed_in
from .db import GiveawayTerms, Setting, session, utcnow
from .portal import PortalError, ReadOnlyPortal, Shop

router = APIRouter()
LOGIN = RedirectResponse("/login", status_code=303)
STATE = {"live": "s-success", "upcoming": "s-running", "sold_out": "s-failed"}


async def _form(request: Request) -> dict:
    return {k: v[0].strip() for k, v in parse_qs((await request.body()).decode(errors="replace")).items()}


def _sig(payload: str) -> str:
    return hmac.new(settings.dashboard_password.encode(), ("confirm:" + payload).encode(), hashlib.sha256).hexdigest()


def _uk(ts: str | None) -> str:
    if not ts:
        return "–"
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(settings.tz).strftime("%a %d %b %Y, %H:%M")


def _to_utc(local: str) -> str | None:
    """'2026-12-12T08:00' typed as UK time -> ISO UTC."""
    try:
        dt = datetime.fromisoformat(local).replace(tzinfo=settings.tz)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(ts: str | None) -> str:
    if not ts:
        return ""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(settings.tz).strftime("%Y-%m-%dT%H:%M")


def _shell(title: str, inner: str, status: int = 200) -> HTMLResponse:
    off = "" if settings.writes_enabled else ("<p class=err>Changes are switched off, so you can fill in and preview "
                                               "but nothing can be sent yet.</p>")
    r = page(title, f"<div class=wrap><header><div><h1>{e(title)}</h1>{NAV}</div></header>{off}{inner}</div>")
    r.status_code = status
    return r


def confirm_page(request: Request, kind: str, target: int, title: str, body: dict, rows: list, note: str = "",
                 extra: dict | None = None, back: str = "/") -> HTMLResponse:
    """The preview. Loading this page sends nothing."""
    try:
        portal_write.validate(kind, body)
    except portal_write.WriteRefused as ex:
        return _box("Please fix this", f"<p>{e(str(ex))}</p><p><a href='{back}'>Go back</a></p>", 400)
    payload = json.dumps({"kind": kind, "target": target, "title": title, "body": body, "extra": extra or {},
                          "idem": uuid.uuid4().hex, "back": back}, sort_keys=True)
    table = "".join(f"<tr><th>{e(k)}<td>{v}</tr>" for k, v in rows)
    off = "" if settings.writes_enabled else "<p class=err>Changes are switched off, so this cannot be sent yet.</p>"
    return _box(portal_write.KINDS[kind], f"""<p><b>{e(title)}</b></p><table>{table}</table>
<p class=muted>{note}</p>{off}
<form method=post action=/confirm><input type=hidden name=payload value="{e(payload)}">
<input type=hidden name=sig value={_sig(payload)}><input type=hidden name=csrf value={_csrf(request)}>
<input name=who placeholder="Your name" required maxlength=60>
<button {'disabled' if off else ''}>Approve and send to the portal</button></form>""")


@router.post("/confirm")
async def confirm(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    payload = f.get("payload", "")
    if not hmac.compare_digest(f.get("csrf", ""), _csrf(request)) or not hmac.compare_digest(f.get("sig", ""), _sig(payload)):
        return _box("Not sent", "<p>The form expired. Go back and try again.</p>", 400)
    p = json.loads(payload)
    kind, body = p["kind"], p["body"]
    try:
        if kind == "giveaway_save":
            _save_terms(p["extra"], body, request)
        act = portal_write.send_manual(kind, p["target"], p["title"], body, f.get("who", ""), p["idem"])
    except portal_write.WriteRefused as ex:
        return _box("Not sent", f"<p>{e(str(ex))}</p>", 400)
    back = f"<p><a href='{e(p['back'])}'>Back to the list</a></p>"
    if act.status == "confirmed" and kind == "deal_reprice":
        # step 2 of the previewed change: bring the stored shop prices up to date
        try:
            ref = portal_write.apply("refresh", p["target"], p["title"], "manual", {}, f.get("who", ""))
        except portal_write.WriteRefused as ex:
            return _box("Price changed, refresh not sent", f"<p>The new portal price is saved. The refresh was not "
                        f"sent: {e(str(ex))}</p>{back}")
        if ref.status == "confirmed":
            return _box("Done", f"<p>The portal confirmed the new price on <b>{e(act.title)}</b> and refreshed it "
                                f"from Shopify.</p><p class=muted>{e(ref.error or '')}</p>{back}")
        return _box("Price changed, refresh did not go through", f"<p>The new portal price is saved on "
                    f"<b>{e(act.title)}</b>, but the refresh was not confirmed: {e(ref.error or '')}</p>"
                    f"<p>Use Refresh from Shopify on the deal after the next check.</p>{back}")
    if act.status == "confirmed":
        if kind == "giveaway_save":
            _publish_terms(body)
        return _box("Done", f"<p>The portal confirmed: <b>{e(act.title)}</b>.</p>{back}")
    if act.status == "failed":
        return _box("Not changed", f"<p>Nothing was changed. The portal said: {e(act.error or '')}</p>{back}")
    again = (" Pressing Back and approving this same preview again is safe: the portal will not create a second deal."
             if kind == "instant_create" else " Saving the same thing again is safe.")
    if kind == "deal_reprice":
        again += " The refresh step was not sent."
    return _box("Please check this one", f"<p>{e(act.error or '')}</p><p>It was not sent again automatically.{again}</p>{back}")


# ------------------------------------------------------------------ instant deals

def _handle(link: str) -> str:
    link = link.strip()
    if "/products/" in link:
        link = urlparse(link).path.split("/products/")[1]
    return link.strip("/").split("/")[0].split("?")[0].removesuffix(".js")


@router.get("/instant")
def instant(request: Request):
    if not signed_in(request):
        return LOGIN
    try:
        deals = ReadOnlyPortal().agent("instant_deals", limit=500).get("deals", [])
    except PortalError as ex:
        return _shell("Instant deals", f"<p class=err>Could not read instant deals from the portal: {e(str(ex))}</p>", 502)
    deals.sort(key=lambda d: d.get("start") or "", reverse=True)
    current = [d for d in deals if d.get("state") in ("live", "upcoming", "sold_out", "inactive")]
    ended = [d for d in deals if d.get("state") == "ended"][:8]
    rows = []
    for d in current + ended:
        st = d.get("state", "")
        acts = ""
        if st in ("upcoming", "inactive"):
            acts += f"<a class=btn href='/instant/edit?id={d['id']}'>Edit</a> "
        if st in ("upcoming", "live", "sold_out"):
            acts += f"<a class=btn href='/instant/toggle?id={d['id']}&to=INACTIVE'>Hide</a>"
        elif st == "inactive":
            acts += f"<a class=btn href='/instant/toggle?id={d['id']}&to=ACTIVE'>Make visible</a>"
        rows.append(f"<tr><td class='{STATE.get(st, 'muted')}'>{e(st.replace('_', ' '))}<td class=t>{e(d['title'])}"
                    f"<td class=num>{d['discount_percent']}%<td class=num>{d['qty_remaining']} of {d['qty_total']}"
                    f"<td>{_uk(d.get('start'))}<td>{_uk(d.get('end'))}<td>{acts}")
    live_now = "" if any(d.get("state") == "live" for d in deals) else "<p class=err>No instant deal is live right now.</p>"
    return _shell("Instant deals", f"""{live_now}
<h2>New instant deal</h2><form class=card style="padding:16px" method=post action=/instant/preview><div class=grid>
<label>Product link from the shop<input name=link required placeholder="https://evolutiongolf.co.uk/products/..."></label>
<label>Discount %<input name=discount type=number min=1 max=90 required></label>
<label>Units on offer<input name=qty type=number min=1 max=500 required></label>
<label>Starts (UK time)<input name=start type=datetime-local required></label>
<label>Ends (blank = 24 hours)<input name=end type=datetime-local></label>
<label>Visibility<select name=status><option value=INACTIVE>Hidden, to check in the portal first</option>
<option value=ACTIVE>Visible to members</option></select></label></div>
<button style="max-width:220px">Preview</button></form>
<h2>Deals</h2><div class=card><div class=scroll style="border:0"><table>
<tr><th>State<th>Deal<th class=num>Off<th class=num>Left<th>Starts<th>Ends<th></tr>{''.join(rows)}</table></div></div>
<p class=muted>Showing everything upcoming, live or hidden, and the last 8 that ended. Times are UK time.</p>""")


@router.post("/instant/preview")
async def instant_preview(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    try:
        product = Shop().product(_handle(f.get("link", "")))
    except Exception:
        product = None
    if not product:
        return _box("Product not found", "<p>That link did not match a product on the shop. Paste the full product "
                    "link.</p><p><a href=/instant>Go back</a></p>", 400)
    try:
        pct, qty = int(f.get("discount", "")), int(f.get("qty", ""))
    except ValueError:
        return _box("Please fix this", "<p>Discount and units must be whole numbers.</p>", 400)
    start = _to_utc(f.get("start", ""))
    body = {"shopify_product_id": str(product["id"]), "discount_percent": pct, "qty": qty, "start": start or "",
            "status": "ACTIVE" if f.get("status") == "ACTIVE" else "INACTIVE"}
    if f.get("end"):
        body["end"] = _to_utc(f["end"]) or ""
    prices = sorted({v["price"] / 100 for v in product.get("variants", [])})
    rng = _money(prices[0]) if len(prices) == 1 else f"{_money(prices[0])} to {_money(prices[-1])}"
    after = [round(p * (100 - pct) / 100, 2) for p in prices] if 1 <= pct <= 90 else prices
    arng = _money(after[0]) if len(after) == 1 else f"{_money(after[0])} to {_money(after[-1])}"
    rows = [("Shop price now", rng), ("Member pays", f"<b>{arng}</b> ({pct}% off)"), ("Units on offer", str(qty)),
            ("Starts", _uk(start)), ("Ends", _uk(body.get("end")) if body.get("end") else "24 hours after the start"),
            ("Visibility", "Visible to members" if body["status"] == "ACTIVE" else "Hidden until made visible")]
    note = ("The portal checks cost itself and refuses a discount that prices any option below cost. "
            "A visible deal can be claimed by any paid member once it starts, and may be featured on Instagram automatically.")
    return confirm_page(request, "instant_create", 0, product["title"], body, rows, note, back="/instant")


def _deal(request: Request, deal_id: str):
    if not deal_id.isdigit():
        return None
    try:
        return ReadOnlyPortal().agent_instant_deal(int(deal_id)) or None
    except PortalError:
        return None


@router.get("/instant/toggle")
def instant_toggle(request: Request, id: str = "", to: str = ""):
    if not signed_in(request):
        return LOGIN
    d = _deal(request, id)
    if not d or to not in ("ACTIVE", "INACTIVE"):
        return _box("Not available", "<p>That deal could not be read from the portal.</p>", 404)
    rows = [("Now", e(d.get("state", ""))), ("After", "<b>Hidden from members</b>" if to == "INACTIVE" else "<b>Visible to members</b>")]
    return confirm_page(request, "instant_edit", d["id"], d["title"], {"status": to}, rows,
                        "Hiding does not delete the deal. Codes already claimed still work.", back="/instant")


@router.get("/instant/edit")
def instant_edit(request: Request, id: str = ""):
    if not signed_in(request):
        return LOGIN
    d = _deal(request, id)
    if not d or d.get("state") not in ("upcoming", "inactive"):
        return _box("Not available", "<p>Only deals that have not started, or are hidden, can be edited here. "
                    "Changing quantities on a live deal can clash with members claiming.</p>", 400)
    return _shell(f"Edit: {d['title']}", f"""<form class=card style="padding:16px" method=post action=/instant/edit/preview>
<input type=hidden name=id value={d['id']}><div class=grid>
<label>Discount %<input name=discount type=number min=1 max=90 required value={d['discount_percent']}></label>
<label>Units on offer<input name=qty type=number min=1 max=500 required value={d['qty_total']}></label>
<label>Starts (UK time)<input name=start type=datetime-local required value="{_local(d.get('start'))}"></label>
<label>Ends (UK time)<input name=end type=datetime-local required value="{_local(d.get('end'))}"></label></div>
<button style="max-width:220px">Preview</button></form>""")


@router.post("/instant/edit/preview")
async def instant_edit_preview(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    d = _deal(request, f.get("id", ""))
    if not d or d.get("state") not in ("upcoming", "inactive"):
        return _box("Not available", "<p>That deal can no longer be edited here.</p>", 400)
    try:
        pct, qty = int(f.get("discount", "")), int(f.get("qty", ""))
    except ValueError:
        return _box("Please fix this", "<p>Discount and units must be whole numbers.</p>", 400)
    start, end = _to_utc(f.get("start", "")), _to_utc(f.get("end", ""))
    body, rows = {}, []
    if pct != d["discount_percent"]:
        body["discount_percent"] = pct
        rows.append(("Discount", f"{d['discount_percent']}% → <b>{pct}%</b>"))
    if qty != d["qty_total"]:
        body["qty_total"] = body["qty_remaining"] = qty
        rows.append(("Units", f"{d['qty_total']} → <b>{qty}</b>"))
    if start and _local(start) != _local(d.get("start")):
        body["start"] = start
        rows.append(("Starts", f"{_uk(d.get('start'))} → <b>{_uk(start)}</b>"))
    if end and _local(end) != _local(d.get("end")):
        body["end"] = end
        rows.append(("Ends", f"{_uk(d.get('end'))} → <b>{_uk(end)}</b>"))
    if not body:
        return _box("Nothing to change", "<p>Those are the values the deal already has.</p><p><a href=/instant>Back</a></p>")
    return confirm_page(request, "instant_edit", d["id"], d["title"], body, rows, back="/instant")


# ------------------------------------------------------------------ giveaways

def _once() -> dict:
    with session() as s:
        row = s.get(Setting, "giveaway_once")
        return dict(row.value) if row else {}


def _terms_row(ym: str) -> dict:
    with session() as s:
        row = s.get(GiveawayTerms, ym)
        return {"fields": dict(row.fields), "published": row.published} if row else {"fields": {}, "published": False}


def _save_terms(extra: dict, body: dict, request: Request) -> None:
    ym = f"{body['year']}-{body['month']:02d}"
    fields = {k: extra.get(k, "") for k in terms.EACH}
    fields["prize"] = body["title"]
    fields["link"] = str(request.base_url).rstrip("/").replace("http://", "https://") + f"/terms/{ym}"
    with session() as s:
        row = s.get(GiveawayTerms, ym)
        if row:
            row.fields, row.updated_at = fields, utcnow()
        else:
            s.add(GiveawayTerms(ym=ym, fields=fields))
        s.commit()


def _publish_terms(body: dict) -> None:
    ym = f"{body['year']}-{body['month']:02d}"
    with session() as s:
        row = s.get(GiveawayTerms, ym)
        if row:
            row.published = body.get("status") in ("LIVE", "CLOSED")
            s.commit()


def _built(ym: str) -> dict | None:
    t = _terms_row(ym)
    if not t["fields"]:
        return None
    b = terms.build(ym, _once(), t["fields"], t["fields"].get("prize", ""), t["fields"].get("link", "[TERMS LINK]"))
    b["published"] = t["published"]
    return b


def _inputs(spec: dict, values: dict) -> str:
    return "".join(f"<label>{e(label)}<input name={k} value=\"{e(str(values.get(k, '')))}\"></label>"
                   for k, (label, _) in spec.items())


@router.get("/giveaway")
def giveaway(request: Request, ym: str = ""):
    if not signed_in(request):
        return LOGIN
    now = datetime.now(settings.tz)
    try:
        camps = ReadOnlyPortal().agent("giveaway").get("campaigns", [])
    except PortalError as ex:
        return _shell("Giveaways", f"<p class=err>Could not read giveaways from the portal: {e(str(ex))}</p>", 502)
    if not (len(ym) == 7 and ym[:4].isdigit() and ym[5:].isdigit() and 1 <= int(ym[5:]) <= 12):
        ym = f"{now.year}-{now.month:02d}"
    y, m = int(ym[:4]), int(ym[5:])
    cur = next((c for c in camps if c["year"] == y and c["month"] == m), {})
    tf = {"winners": "1", "tiers": "all paid members", **_terms_row(ym)["fields"]}
    this_month = any(c["year"] == now.year and c["month"] == now.month for c in camps)
    warn = "" if this_month else f"<p class=err>No giveaway is set up for {terms.MONTHS[now.month - 1]} {now.year}.</p>"
    missing_once = [label for k, (label, _) in terms.ONCE.items() if not _once().get(k)]
    if missing_once:
        warn += ("<p class=err>Company details for the terms are not filled in yet. "
                 "<a href=/giveaway/settings>Fill them in once</a>.</p>")
    rows = []
    for c in sorted(camps, key=lambda c: (c["year"], c["month"]), reverse=True)[:12]:
        cym = f"{c['year']}-{c['month']:02d}"
        b = _built(cym)
        tstate = "none" if not b else (f"{len(b['missing'])} gaps" if b["missing"] else ("public" if b["published"] else "ready"))
        rows.append(f"<tr><td>{terms.MONTHS[c['month'] - 1]} {c['year']}<td class=t>{e(c['title'])}"
                    f"<td class='{'s-success' if c['status'] == 'LIVE' else 'muted'}'>{e(c['status'].lower())}"
                    f"<td><a href='/giveaway/terms?ym={cym}'>{tstate}</a>"
                    f"<td><a class=btn href='/giveaway?ym={cym}'>Edit</a>")
    opts = "".join(f"<option value={s} {'selected' if cur.get('status', 'DRAFT') == s else ''}>{label}</option>"
                   for s, label in (("DRAFT", "Draft, not shown to members"), ("LIVE", "Live"), ("CLOSED", "Closed")))
    return _shell("Giveaways", f"""{warn}
<h2>{'Edit' if cur else 'Set up'} {terms.MONTHS[m - 1]} {y}</h2>
<form class=card style="padding:16px" method=post action=/giveaway/preview>
<div class=grid><label>Month<input name=ym type=month required value="{ym}"></label>
<label>Prize (full product name)<input name=title required value="{e(cur.get('title') or '')}"></label>
<label>Image link<input name=image_url placeholder="https://..." value="{e(cur.get('image_url') or '')}"></label>
<label>Status<select name=status>{opts}</select></label></div>
<label>Description shown to members (optional)<input name=description value="{e(cur.get('description') or '')}"></label>
<h2>For this giveaway's terms</h2><div class=grid>{_inputs(terms.EACH, tf)}</div>
<button style="max-width:220px">Preview</button></form>
<h2>Campaigns</h2><div class=card><div class=scroll style="border:0"><table>
<tr><th>Month<th>Prize<th>Status<th>Terms<th></tr>{''.join(rows)}</table></div></div>
<p class=muted>Winners are picked in the portal admin, not here. <a href=/giveaway/settings>Company details for the terms</a></p>""")


@router.post("/giveaway/preview")
async def giveaway_preview(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    ym = f.get("ym", "")
    if not (len(ym) == 7 and ym[:4].isdigit() and ym[5:].isdigit()):
        return _box("Please fix this", "<p>Choose a month.</p>", 400)
    body = {"year": int(ym[:4]), "month": int(ym[5:]), "title": f.get("title", ""),
            "status": f.get("status") if f.get("status") in ("DRAFT", "LIVE", "CLOSED") else "DRAFT"}
    for k in ("description", "image_url"):
        if f.get(k):
            body[k] = f[k]
    extra = {k: f.get(k, "") for k in terms.EACH}
    link = str(request.base_url).rstrip("/").replace("http://", "https://") + f"/terms/{ym}"
    built = terms.build(ym, _once(), extra, body["title"], link)
    if body["status"] == "LIVE" and built["missing"]:
        gaps = ", ".join(x.capitalize() for x in built["missing"])
        return _box("Terms are not complete", f"<p>A giveaway cannot go live without complete terms. Still missing: "
                    f"{e(gaps)}.</p><p>Save it as a draft, or fill those in. Company details are on the "
                    f"<a href=/giveaway/settings>settings page</a>.</p><p><a href='/giveaway?ym={ym}'>Go back</a></p>", 400)
    rows = [("Month", f"{terms.MONTHS[body['month'] - 1]} {body['year']}"), ("Prize", e(body["title"])),
            ("Status", f"<b>{body['status'].lower()}</b>"),
            ("Terms", "complete" if not built["missing"] else f"{len(built['missing'])} gaps (fine for a draft)")]
    if body.get("image_url", "").startswith("https://"):
        rows.append(("Image", f"<img src=\"{e(body['image_url'])}\" style='max-width:180px;border-radius:8px'>"))
    note = ""
    if body["status"] == "LIVE":
        try:
            others = [c["title"] for c in ReadOnlyPortal().agent("giveaway").get("campaigns", [])
                      if c["status"] == "LIVE" and (c["year"], c["month"]) != (body["year"], body["month"])]
        except PortalError:
            others = []
        note = ("Going live closes the giveaway that is live now: <b>" + e("; ".join(others)) + "</b>. "
                if others else "") + f"The terms will be public at {e(link)}."
    return confirm_page(request, "giveaway_save", body["year"] * 100 + body["month"],
                        f"{terms.MONTHS[body['month'] - 1]} {body['year']} giveaway: {body['title']}", body, rows, note,
                        extra=extra, back=f"/giveaway?ym={ym}")


@router.get("/giveaway/settings")
def giveaway_settings(request: Request, saved: str = ""):
    if not signed_in(request):
        return LOGIN
    ok = "<p class='pill ok'>Saved</p>" if saved else ""
    return _shell("Company details for giveaway terms", f"""{ok}
<p class=muted>Filled in once and used in every giveaway's terms. This is saved in the dashboard only; nothing is sent to the portal.</p>
<form class=card style="padding:16px" method=post action=/giveaway/settings>
<input type=hidden name=csrf value={_csrf(request)}><div class=grid>{_inputs(terms.ONCE, _once())}</div>
<button style="max-width:220px">Save</button></form><p><a href=/giveaway>Back to giveaways</a></p>""")


@router.post("/giveaway/settings")
async def giveaway_settings_save(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    if not hmac.compare_digest(f.get("csrf", ""), _csrf(request)):
        return _box("Not saved", "<p>The form expired. Go back and try again.</p>", 400)
    value = {k: f.get(k, "")[:500] for k in terms.ONCE}
    with session() as s:
        row = s.get(Setting, "giveaway_once")
        if row:
            row.value = value
        else:
            s.add(Setting(key="giveaway_once", value=value))
        s.commit()
    return RedirectResponse("/giveaway/settings?saved=1", status_code=303)


def _terms_html(b: dict, mark: bool) -> str:
    def show(t: str) -> str:
        t = e(t)
        if mark:
            import re
            t = re.sub(r"\[([A-Z ]+)\]", r"<mark>[\1]</mark>", t)
        return t
    return f"<h1>{e(b['title'])}</h1><ol>" + "".join(f"<li><b>{e(h)}.</b> {show(t)}</li>" for h, t in b["clauses"]) + "</ol>"


@router.get("/giveaway/terms")
def giveaway_terms(request: Request, ym: str = ""):
    if not signed_in(request):
        return LOGIN
    b = _built(ym) if len(ym) == 7 else None
    if not b:
        return _box("No terms yet", "<p>Terms are created when the giveaway is saved from the dashboard.</p>"
                    f"<p><a href='/giveaway?ym={e(ym)}'>Set them up</a></p>", 404)
    state = (f"<p class=err>{len(b['missing'])} gaps to fill, highlighted below. Not public.</p>" if b["missing"] else
             "<p class='pill ok'>Complete and public</p>" if b["published"] else
             "<p class='pill ok'>Complete</p> <span class=muted>Becomes public when the giveaway goes live.</span>")
    short = "".join(f"<h2>Short terms for {p}</h2><p>{e(t)}</p>" for p, t in b["short"].items())
    return _shell("Giveaway terms", f"{state}<p class=muted>This template has not been reviewed by a solicitor yet.</p>"
                  f"<div class='card terms' style='padding:8px 20px'>{_terms_html(b, True)}</div>{short}"
                  f"<p><a href='/giveaway?ym={e(ym)}'>Edit this giveaway</a></p>")


@router.get("/terms/{ym}")
def public_terms(ym: str):
    """Public: the terms for a giveaway that is live or closed. Never shows unfinished terms."""
    b = _built(ym) if len(ym) == 7 and ym[4] == "-" else None
    if not b or b["missing"] or not b["published"]:
        r = page("Not found", "<div class=wrap><p>Page not found.</p></div>")
        r.status_code = 404
        return r
    return page(b["title"], f"<div class='wrap terms' style='max-width:760px'>{_terms_html(b, False)}</div>")


# ------------------------------------------------------------------ repricing a member deal

MEMBER_PCT = 15  # every paid member, per the portal's API document


def _reprice_data(deal_id: str):
    """The deal as the portal holds it, and the cheapest live shop price. Reads only."""
    if not deal_id.isdigit():
        return None, None
    try:
        deal = ReadOnlyPortal().agent_deal(int(deal_id))
    except PortalError:
        return None, None
    if not deal:
        return None, None
    live = None
    try:
        product = Shop().product(_handle(deal.get("link") or ""))
        if product:
            live = min(v["price"] for v in product["variants"]) / 100
    except Exception:
        pass
    return deal, live


@router.get("/reprice")
def reprice(request: Request, deal: str = ""):
    if not signed_in(request):
        return LOGIN
    d, live = _reprice_data(deal)
    if not d:
        return _box("Not available", "<p>That deal could not be read from the portal.</p>", 404)
    if live is None:
        return _box("Shop price not found", "<p>The product could not be read from the shop, so a safe price cannot "
                    "be worked out. Try Refresh from Shopify, or retire the deal.</p>", 400)
    now_member = round(d["member_price"] * (100 - MEMBER_PCT) / 100, 2)
    return _shell(f"Reprice: {d['title']}", f"""
<div class=tiles><div class=tile><b>{_money(live)}</b><span>cheapest shop price today</span></div>
<div class=tile><b>{_money(d['member_price'])}</b><span>portal price now</span></div>
<div class=tile><b>{_money(now_member)}</b><span>members pay now ({MEMBER_PCT}% off the portal price)</span></div></div>
<form class=card style="padding:16px;margin-top:14px" method=post action=/reprice/preview>
<input type=hidden name=deal value={int(d['id'])}>
<label>New portal price in pounds (members then get {MEMBER_PCT}% off this)
<input name=price type=number step=0.01 min=0.01 max="{live}" required value="{live:g}"></label>
<p class=muted>It cannot be above today's shop price of {_money(live)}: the portal refuses a markup. Set to the shop
price, members save exactly {MEMBER_PCT}%. Lower it for a bigger saving.</p>
<button style="max-width:220px">Preview</button></form>""")


@router.post("/reprice/preview")
async def reprice_preview(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    d, live = _reprice_data(f.get("deal", ""))
    if not d or live is None:
        return _box("Not available", "<p>That deal or its shop price could not be read.</p>", 400)
    try:
        price = round(float(f.get("price", "")), 2)
    except ValueError:
        return _box("Please fix this", "<p>Enter a price in pounds.</p>", 400)
    back = f"/reprice?deal={int(d['id'])}"
    if price > live:
        return _box("Too high", f"<p>{_money(price)} is above today's shop price of {_money(live)}. The portal "
                    f"would refuse it.</p><p><a href='{back}'>Go back</a></p>", 400)
    if price == d["member_price"]:
        return _box("Nothing to change", f"<p>That is the price the deal already has.</p><p><a href='{back}'>Go back</a></p>")
    pays = round(price * (100 - MEMBER_PCT) / 100, 2)
    saving = round((1 - pays / live) * 100, 1)
    if saving < settings.min_saving_pct - 0.05:
        return _box("Saving too small", f"<p>Members would save {saving:g}%, below the {settings.min_saving_pct:g}% "
                    f"minimum.</p><p><a href='{back}'>Go back</a></p>", 400)
    rows = [("Shop price today", _money(live)),
            ("Portal price", f"{_money(d['member_price'])} → <b>{_money(price)}</b>"),
            ("Members pay", f"<b>{_money(pays)}</b>, saving {saving:g}% on the shop price"),
            ("Then", "Refresh from Shopify, so the prices shown match")]
    note = ("Two steps are sent under this one approval: the new portal price, then a refresh from Shopify. "
            "If the first is refused, the second is not sent. The figures are for the cheapest option; other sizes "
            "or colours get the same percentage off their own shop price.")
    if price > d["member_price"]:
        note = "<b>This raises the price members pay.</b> " + note
    return confirm_page(request, "deal_reprice", int(d["id"]), d["title"], {"member_price": price}, rows, note, back="/")


# ------------------------------------------------------------------ monthly rewards

TYPE_LABEL = {"DISCOUNT": "Money-off voucher", "LOYALTY_POINTS": "Loyalty points", "SHIPPING_PERK": "Shipping perk",
              "COMPETITION_ENTRIES": "Extra giveaway entries"}
TIER_LABEL = {"club_access": "Club Access", "evolution_pro": "Evolution Pro", "annual_pro": "Annual Pro"}


def _reward_value(r: dict) -> str:
    vals = r.get("values") or {}
    if r.get("reward_type") == "SHIPPING_PERK":
        return e(r.get("shipping_perk") or "Free shipping")
    unit = {"LOYALTY_POINTS": " points", "COMPETITION_ENTRIES": " entries"}.get(r.get("reward_type"), "")
    pre = "" if unit or r.get("discount_type") == "PERCENTAGE" else "£"
    post = "%" if r.get("discount_type") == "PERCENTAGE" else unit
    return " / ".join(f"{pre}{vals.get(t, 0):g}{post}" for t in portal_write.TIERS)


@router.get("/rewards")
def rewards(request: Request, ym: str = ""):
    if not signed_in(request):
        return LOGIN
    now = datetime.now(settings.tz)
    try:
        items = ReadOnlyPortal().agent("monthly_rewards").get("rewards", [])
    except PortalError as ex:
        return _shell("Monthly rewards", f"<p class=err>Could not read rewards from the portal: {e(str(ex))}</p>", 502)
    if not (len(ym) == 7 and ym[:4].isdigit() and ym[5:].isdigit() and 1 <= int(ym[5:]) <= 12):
        ny, nm = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
        has_this = any(r["year"] == now.year and r["month"] == now.month and r.get("is_active") for r in items)
        ym = f"{ny}-{nm:02d}" if has_this else f"{now.year}-{now.month:02d}"
    y, m = int(ym[:4]), int(ym[5:])
    cur = next((r for r in items if r["year"] == y and r["month"] == m), {})
    vals = cur.get("values") or {}
    warn = ""
    if not any(r["year"] == now.year and r["month"] == now.month and r.get("is_active") for r in items):
        warn = f"<p class=err>No active reward for {terms.MONTHS[now.month - 1]} {now.year}.</p>"
    rows = []
    for r in sorted(items, key=lambda r: (r["year"], r["month"]), reverse=True)[:12]:
        rym = f"{r['year']}-{r['month']:02d}"
        rows.append(f"<tr><td>{terms.MONTHS[r['month'] - 1]} {r['year']}<td class=t>{e(r['title'])}"
                    f"<td>{e(TYPE_LABEL.get(r['reward_type'], r['reward_type']))}<td>{_reward_value(r)}"
                    f"<td class='{'s-success' if r.get('is_active') else 'muted'}'>{'active' if r.get('is_active') else 'off'}"
                    f"<td><a class=btn href='/rewards?ym={rym}'>Edit</a>")
    topts = "".join(f"<option value={k} {'selected' if cur.get('reward_type', 'DISCOUNT') == k else ''}>{v}</option>"
                    for k, v in TYPE_LABEL.items())
    dopts = "".join(f"<option value={k} {'selected' if cur.get('discount_type', 'FIXED_AMOUNT') == k else ''}>{v}</option>"
                    for k, v in (("FIXED_AMOUNT", "Pounds off"), ("PERCENTAGE", "Percent off")))
    vin = "".join(f"<label>{TIER_LABEL[t]}<input name={t} type=number step=0.01 min=0 required "
                  f"value=\"{vals.get(t, '')}\"></label>" for t in portal_write.TIERS)
    return _shell("Monthly rewards", f"""{warn}
<h2>{'Edit' if cur else 'Set up'} {terms.MONTHS[m - 1]} {y}</h2>
<form class=card style="padding:16px" method=post action=/rewards/preview><div class=grid>
<label>Month<input name=ym type=month required value="{ym}"></label>
<label>Type<select name=reward_type>{topts}</select></label>
<label>Title shown to members<input name=title required value="{e(cur.get('title') or '')}"></label>
<label>Vouchers only: pounds or percent<select name=discount_type>{dopts}</select></label></div>
<h2>What each membership level receives</h2>
<p class=muted>All paid members now have the same benefits, so these would normally match. For a shipping perk enter 1 in each.</p>
<div class=grid>{vin}
<label>Shipping perks only: wording<input name=shipping_perk value="{e(cur.get('shipping_perk') or '')}" placeholder="Free next-day delivery"></label></div>
<label>Description (optional)<input name=description value="{e(cur.get('description') or '')}"></label>
<label>Image link (optional)<input name=image_url value="{e(cur.get('image_url') or '')}" placeholder="https://..."></label>
<label>Active<select name=is_active><option value=1>Yes, members can claim it</option>
<option value=0 {'selected' if cur and not cur.get('is_active') else ''}>No, switched off</option></select></label>
<button style="max-width:220px">Preview</button></form>
<h2>Rewards</h2><div class=card><div class=scroll style="border:0"><table>
<tr><th>Month<th>Title<th>Type<th>Club / Pro / Annual<th>State<th></tr>{''.join(rows)}</table></div></div>""")


@router.post("/rewards/preview")
async def rewards_preview(request: Request):
    if not signed_in(request):
        return LOGIN
    f = await _form(request)
    ym = f.get("ym", "")
    if not (len(ym) == 7 and ym[:4].isdigit() and ym[5:].isdigit()):
        return _box("Please fix this", "<p>Choose a month.</p>", 400)
    rtype = f.get("reward_type", "")
    try:
        vals = {t: float(f.get(t, "")) for t in portal_write.TIERS}
    except ValueError:
        return _box("Please fix this", "<p>Enter a value for each membership level.</p>", 400)
    vals = {t: int(v) if v.is_integer() else v for t, v in vals.items()}
    body = {"year": int(ym[:4]), "month": int(ym[5:]), "reward_type": rtype, "title": f.get("title", ""),
            "values": vals, "is_active": f.get("is_active") != "0"}
    if rtype == "DISCOUNT":
        body["discount_type"] = "PERCENTAGE" if f.get("discount_type") == "PERCENTAGE" else "FIXED_AMOUNT"
    if rtype == "SHIPPING_PERK" and f.get("shipping_perk"):
        body["shipping_perk"] = f["shipping_perk"]
    for k in ("description", "image_url"):
        if f.get(k):
            body[k] = f[k]
    month = f"{terms.MONTHS[body['month'] - 1]} {body['year']}"
    rows = [("Month", month), ("Type", e(TYPE_LABEL.get(rtype, rtype))), ("Title", e(body["title"])),
            ("Club / Pro / Annual", f"<b>{_reward_value(body)}</b>"),
            ("State", "Active: members can claim it" if body["is_active"] else "Switched off")]
    note = "Saving the same month again replaces it. "
    now = datetime.now(settings.tz)
    if (body["year"], body["month"]) <= (now.year, now.month):
        note += ("<b>This month has already started.</b> Members who have claimed keep what they claimed; "
                 "anyone claiming from now gets the new reward.")
    return confirm_page(request, "reward_save", body["year"] * 100 + body["month"], f"{month} reward: {body['title']}",
                        body, rows, note, back=f"/rewards?ym={ym}")


# ------------------------------------------------------------------ how it works

SEV_LABEL = {"action": "Needs action", "warning": "Warning", "info": "Note"}
CHECK_SEV = {"deal_no_saving": "action", "deal_sold_out": "action", "deal_product_gone": "action",
             "deal_ended": "action", "deal_low_saving": "action", "deal_price_missing": "action",
             "deal_stored_rrp_wrong": "action", "giveaway_missing": "action", "giveaway_not_live": "action",
             "reward_missing": "action", "deal_rrp_drift": "warning", "deal_unavailable": "warning",
             "no_instant_deal": "warning", "shop_unreachable": "warning", "check_skipped": "warning"}


@router.get("/how")
def how(request: Request):
    """What this dashboard does, built from the running code and settings so it cannot go out of date."""
    if not signed_in(request):
        return LOGIN
    from .dashboard import CHECKS, OFFERS
    on = settings.writes_enabled

    def chip(ok: bool, yes: str, no: str) -> str:
        return f"<span class='pill {'ok' if ok else 'bad'}'>{e(yes if ok else no)}</span>"

    used = portal_write.sent_today()
    tiles = [
        (chip(on, "On", "Off"), "changes to the portal"),
        (f"<b>{used} of {settings.max_writes_per_day}</b>", "changes used in the last 24 hours"),
        (f"<b>{settings.run_at.strftime('%H:%M')}</b>", "daily check, UK time"),
        (f"<b>{settings.min_saving_pct:g}%</b>", "minimum member saving"),
        (chip(bool(settings.alert_webhook_url), "On", "Not set up"), "alerts when a check fails"),
        (chip(bool(settings.agent_api_key), "On", "Skipped"), "instant deal, giveaway and reward checks"),
    ]
    rows = []
    for key, (title, hint) in CHECKS.items():
        if key in ("check_skipped", "shop_unreachable", "agent_list_short"):
            continue
        elsewhere = {"giveaway_missing": "Set up on the Giveaways page", "giveaway_not_live": "Set live on the Giveaways page",
                     "no_instant_deal": "Create on the Instant deals page"}.get(key)
        offers = (", ".join(portal_write.KINDS[k] for k in OFFERS.get(key, [])) or elsewhere
                  or "<span class=muted>none: fix in the portal</span>")
        rows.append(f"<tr><td class=t><b>{e(title)}</b><br><span class=muted>{e(hint)}</span>"
                    f"<td>{SEV_LABEL[CHECK_SEV.get(key, 'info')]}<td class=t>{offers}")
    steps = " → ".join(f"<span class=step>{s}</span>" for s in
                       ("Form or button", "Preview: nothing sent", "Your name + Approve", "Sent once", "Logged"))

    def card(title: str, can: list, cannot: list) -> str:
        return (f"<div class=tile style='padding:16px'><b style='font-size:16px'>{title}</b>"
                + "".join(f"<div class=yes>✓ {e(x)}</div>" for x in can)
                + "".join(f"<div class=no>✕ {e(x)}</div>" for x in cannot) + "</div>")

    return _shell("How this dashboard works", f"""
<style>.step{{display:inline-block;background:#fff;border:1px solid #E1E5E1;border-radius:8px;padding:6px 10px;margin:3px 0;font-weight:600}}
.yes{{color:#1F5E3B;margin-top:8px;font-size:14px}}.no{{color:#8A2A1F;margin-top:8px;font-size:14px}}
.tile .pill{{font-size:18px}}.three{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}}</style>
<p class=muted>This page is built from the running code and settings, so it always describes what the dashboard does now.</p>
<div class=tiles>{''.join(f"<div class=tile>{v}<span style='display:block;margin-top:6px'>{e(l)}</span></div>" for v, l in tiles)}</div>

<h2>1. Every morning, automatically (read only)</h2>
<p class=muted>Reads every live member deal, compares it with today's shop price and stock, and checks instant deals,
this month's giveaway and reward. Scheduled checks never change anything.</p>
<div class=card><div class=scroll style="border:0"><table>
<tr><th>What it looks for<th>Shown as<th>Buttons offered</tr>{''.join(rows)}</table></div></div>

<h2>2. Every change follows the same steps</h2>
<p>{steps}</p>

<h2>3. What can be changed from here</h2>
<div class=three>
{card("Member deals", ["Retire a deal (hidden, not deleted)", "Refresh a deal's prices from Shopify",
                        "Refresh and reset the RRP shown",
                        f"Change the portal price, then refresh (never above the shop price, and members must save at least {settings.min_saving_pct:g}%)"],
      ["Create or delete a deal"])}
{card("Instant deals", ["Create from a shop product link", "Create hidden, then make visible",
                         "Edit discount, units and times before it starts", "Hide or show a deal"],
      ["Price below cost (the portal refuses, and the override cannot be sent)", "Edit units on a live deal", "Delete a deal"])}
{card("Giveaways", ["Set up or edit a month's prize", "Draft, live or closed", "Build full and short terms for each one",
                     "Publish complete terms at a public link when live"],
      ["Go live with gaps in the terms", "Pick a winner (done in the portal admin)"])}
{card("Monthly rewards", ["Set up or edit a month's reward", "Voucher, points, shipping perk or extra entries",
                           "Switch a reward on or off"],
      ["Voucher above £500 or 100%", "Change what members have already claimed"])}
</div>

<h2>4. Safeguards</h2>
<div class=three>
{card("Before sending", ["Signed in with the shared password", "Exact change shown on a preview", "Approver's name required",
                          "Every field checked against a fixed list"], [])}
{card("When sending", ["Sent once, never retried automatically", f"At most {settings.max_writes_per_day} changes in 24 hours",
                        "A repeated instant deal create cannot make a duplicate",
                        "Unclear replies are checked by reading the deal back"], [])}
{card("Afterwards", ["Logged here with name, change and result", "Logged in the portal's own audit log with your name",
                      "Hourly watchdog checks the daily run happened"], [])}
</div>

<h2>5. Not covered yet</h2>
<div class=three>
{card("Not built", [], ["Member emails and texts",
                          "Social posts for deals and giveaways", "Renewal and lapsed-member lists"])}
{card("Not possible through the portal", [], ["Partnership codes", "Picking giveaway winners"])}
{card("Waiting on a decision", [], ["Deal rules: minimum saving, margin, stock floor", "Solicitor review of the giveaway terms",
                                      "Tracking of page views, logins and clicks"])}
</div>""")
