"""Read-only dashboard, behind one shared password.

Shows member prices, so nothing here is served without a valid session.
It only reads the monitor's own database: it never calls the portal.
"""
import hashlib
import hmac
import time
from collections import defaultdict
from datetime import datetime
from html import escape as e
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from . import runner
from .config import settings
from .db import Finding, JobRun, aware, session

router = APIRouter()
COOKIE = "evo_session"
SESSION_DAYS = 14
_fails: dict[str, list[float]] = defaultdict(list)  # login attempts per address

# check -> (heading, what to do)
CHECKS = {
    "deal_no_saving": ("No saving for members", "Shop price is at or below the member price. Reprice or retire."),
    "deal_sold_out": ("Sold out but still showing", "Sold out on the shop. Retire or restock."),
    "deal_product_gone": ("Product page missing", "The shop page no longer exists. Retire the deal."),
    "deal_ended": ("Past end date", "Deal should have ended. Retire it."),
    "deal_low_saving": ("Saving below minimum", "Member saving is under the minimum."),
    "deal_price_missing": ("Price missing", "A price is blank in the portal."),
    "deal_stored_rrp_wrong": ("Stored RRP wrong", "The RRP saved on the deal matches no shop price."),
    "giveaway_missing": ("Giveaway missing", "No giveaway is set up."),
    "giveaway_not_live": ("Giveaway not live", "This month's giveaway exists but is not live."),
    "reward_missing": ("Monthly reward missing", "No active reward is set up."),
    "deal_rrp_drift": ("RRP out of date", "Shop price has moved, so the saving shown is wrong."),
    "deal_unavailable": ("Not available to buy", "Marked unavailable in the portal."),
    "no_instant_deal": ("No instant deal live", "Nothing is running right now."),
    "shop_unreachable": ("Shop check incomplete", "Some products could not be read from the shop."),
    "check_skipped": ("Check skipped", "A check could not run."),
    "instant_deals_stale": ("Old instant deals still marked active", "Housekeeping only."),
    "agent_list_short": ("Deal list is capped", "The portal's write API lists fewer deals than are live."),
}
SEV = {"action": ("Needs action", "#B3261E", "#FCEEEC"), "warning": ("Warnings", "#8A5A00", "#FFF4DD"),
       "info": ("Notes", "#3B5B7A", "#EAF1F8")}

CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
background:#F5F6F4;color:#1C2420}a{color:#1F5E3B}.wrap{max-width:1120px;margin:0 auto;padding:20px 16px 60px}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin-bottom:18px}
h1{font-size:20px;margin:0}h2{font-size:16px;margin:28px 0 10px}.muted{color:#66706A;font-size:13px}
.pill{display:inline-block;padding:4px 10px;border-radius:999px;font-weight:600;font-size:13px}
.ok{background:#E3F2E8;color:#1F5E3B}.bad{background:#FCEEEC;color:#B3261E}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.tile{background:#fff;border:1px solid #E1E5E1;border-radius:12px;padding:14px}
.tile b{display:block;font-size:28px;line-height:1.1}.tile span{font-size:13px;color:#66706A}
.card{background:#fff;border:1px solid #E1E5E1;border-radius:12px;margin-bottom:10px;overflow:hidden}
summary{cursor:pointer;padding:12px 14px;display:flex;gap:12px;align-items:center;list-style:none}
summary::-webkit-details-marker{display:none}.n{flex:0 0 44px;text-align:center;font-weight:700;font-size:18px;
border-radius:8px;padding:4px 0}.what{flex:1}.what small{display:block;color:#66706A}
.scroll{overflow-x:auto;border-top:1px solid #EEF0EE}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:8px 14px;border-bottom:1px solid #EEF0EE;white-space:nowrap}
td.t{white-space:normal;min-width:220px}th{font-size:12px;color:#66706A;font-weight:600}
.num{text-align:right;font-variant-numeric:tabular-nums}.s-success{color:#1F5E3B;font-weight:600}
.s-failed{color:#B3261E;font-weight:600}.s-running{color:#8A5A00;font-weight:600}
.login{max-width:340px;margin:12vh auto;background:#fff;border:1px solid #E1E5E1;border-radius:12px;padding:24px}
input,button{font:inherit;width:100%;padding:10px;border-radius:8px;border:1px solid #C9CFCA;margin-top:10px}
button{background:#1F5E3B;color:#fff;border:0;font-weight:600;cursor:pointer}.err{color:#B3261E;font-size:14px}
"""


def page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=en><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta name=robots content=noindex><title>{e(title)}</title><style>{CSS}</style></head>"
        f"<body>{body}</body></html>", headers={"Cache-Control": "no-store"})


def _sign(exp: int) -> str:
    return hmac.new(settings.dashboard_password.encode(), f"session:{exp}".encode(), hashlib.sha256).hexdigest()


def signed_in(request: Request) -> bool:
    if not settings.dashboard_password:
        return False
    exp, _, sig = request.cookies.get(COOKIE, "").partition(".")
    return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _sign(int(exp)))


def login_page(error: str = "", status: int = 200) -> HTMLResponse:
    if not settings.dashboard_password:
        r = page("Portal dashboard", "<div class=login><h1>Portal dashboard</h1>"
                 "<p class=muted>Not set up yet. Add DASHBOARD_PASSWORD to the web service in Railway.</p></div>")
        r.status_code = 503
        return r
    r = page("Sign in", f"<form class=login method=post action=/login><h1>Portal dashboard</h1>"
             f"<p class=muted>Evolution Golf, internal use only.</p>"
             f"{f'<p class=err>{e(error)}</p>' if error else ''}"
             f"<input type=password name=password placeholder=Password autofocus required>"
             f"<button>Sign in</button></form>")
    r.status_code = status
    return r


@router.get("/login")
def login_form():
    return login_page()


@router.post("/login")
async def login(request: Request):
    if not settings.dashboard_password:
        return login_page()
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    now = time.time()
    _fails[ip] = [t for t in _fails[ip] if now - t < 900]
    if len(_fails[ip]) >= 8:
        return login_page("Too many attempts. Try again in 15 minutes.", 429)
    given = parse_qs((await request.body()).decode(errors="replace")).get("password", [""])[0]
    if not hmac.compare_digest(given.encode(), settings.dashboard_password.encode()):
        _fails[ip].append(now)
        return login_page("Wrong password.", 401)
    exp = int(now) + SESSION_DAYS * 86400
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(COOKIE, f"{exp}.{_sign(exp)}", max_age=SESSION_DAYS * 86400, httponly=True,
                 secure=request.url.hostname not in ("localhost", "127.0.0.1", "testserver"), samesite="lax")
    return r


@router.get("/logout")
def logout():
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(COOKIE)
    return r


def _when(dt: datetime | None) -> str:
    return aware(dt).astimezone(settings.tz).strftime("%a %d %b, %H:%M") if dt else "never"


def _money(v) -> str:
    return f"£{v:,.2f}".replace(".00", "") if isinstance(v, (int, float)) else "–"


def _rows(check: str, items: list[Finding]) -> str:
    """Table for one group of findings."""
    priced = check in ("deal_no_saving", "deal_rrp_drift")
    head = ("<th>Deal<th>Option<th class=num>Portal RRP<th class=num>Member<th class=num>Shop now"
            if priced else "<th>Item<th>Detail")
    out = []
    for f in items:
        d = f.detail or {}
        name = e(f.title.split(": ")[0]) if ": " in f.title else e(f.title)
        if priced:
            vs = d.get("variants", [])
            for v in vs[:3]:
                out.append(f"<tr><td class=t>{name}<td>{e(str(v.get('variant') or '').replace('Default Title', ''))}"
                           f"<td class=num>{_money(v.get('rrp'))}<td class=num>{_money(v.get('member_price'))}"
                           f"<td class=num>{_money(v.get('public_price'))}")
            if len(vs) > 3:
                out.append(f"<tr><td class=t>{name}<td colspan=4 class=muted>and {len(vs) - 3} more option{'s' if len(vs) > 4 else ''}")
        elif check == "deal_stored_rrp_wrong":
            out.append(f"<tr><td class=t>{name}<td>Stored {_money(d.get('rrp'))}, shop "
                       f"{e(', '.join(_money(p) for p in d.get('shopify_prices', [])))}")
        else:
            rest = f.title.split(": ", 1)[1] if ": " in f.title else ""
            extra = d.get("month") or d.get("last_ended") or d.get("ends_at") or ""
            out.append(f"<tr><td class=t>{name}<td class=t>{e(rest)} <span class=muted>{e(str(extra)[:16])}</span>")
    return f"<div class=scroll><table><tr>{head}</tr>{''.join(out)}</table></div>"


@router.get("/")
def dashboard(request: Request):
    if not signed_in(request):
        return RedirectResponse("/login", status_code=303)
    h = runner.health()
    run = runner.last_success(runner.DAILY)
    with session() as s:
        findings = list(s.scalars(select(Finding).where(Finding.run_id == run.id))) if run else []
        history = list(s.scalars(select(JobRun).where(JobRun.job == runner.DAILY)
                                 .order_by(JobRun.id.desc()).limit(14)))
    status = ("<span class='pill ok'>Checks running on time</span>" if h["ok"] else
              f"<span class='pill bad'>Problem: {e('; '.join(h['problems']))}</span>")
    body = [f"<div class=wrap><header><div><h1>Members portal</h1>"
            f"<div class=muted>Last check {_when(run.finished_at) if run else 'never'} · read only · "
            f"<a href=/logout>Sign out</a></div></div>{status}</header>"]
    if not run:
        body.append("<p>No check has finished yet. The first one runs within a minute of the keys being set.</p>")
    else:
        sm = run.summary or {}
        c = sm.get("findings", {})
        tier = sm.get("members_by_tier") or {}
        tiles = [(c.get("action", 0), "need action"), (c.get("warning", 0), "warnings"),
                 (sm.get("member_deals"), "member deals live"), (sm.get("paid_members"), "paid members"),
                 (f"+{sm.get('joined_7d', 0)} / −{sm.get('cancelled_7d', 0)}", "joined / left, 7 days"),
                 (sm.get("active_90d"), "active in 90 days")]
        body.append("<div class=tiles>" + "".join(
            f"<div class=tile><b>{e(str(v if v is not None else '–'))}</b><span>{e(l)}</span></div>"
            for v, l in tiles) + "</div>")
        if tier:
            body.append("<p class=muted>Paid members by tier: " + " · ".join(
                f"{e(k.replace('_', ' ').title())} {v}" for k, v in tier.items()) + "</p>")
        groups: dict[str, list[Finding]] = defaultdict(list)
        for f in findings:
            groups[f.check].append(f)
        order = list(CHECKS)
        for sev, (label, fg, bg) in SEV.items():
            mine = sorted((k for k, v in groups.items() if v[0].severity == sev),
                          key=lambda k: order.index(k) if k in order else 99)
            if not mine:
                continue
            body.append(f"<h2 style='color:{fg}'>{label}</h2>")
            for k in mine:
                title, hint = CHECKS.get(k, (k.replace("_", " ").capitalize(), ""))
                body.append(f"<details class=card><summary><span class=n style='background:{bg};color:{fg}'>"
                            f"{len(groups[k])}</span><span class=what>{e(title)}<small>{e(hint)}</small></span>"
                            f"<span class=muted>show</span></summary>{_rows(k, groups[k])}</details>")
        if not findings:
            body.append("<h2>Nothing needs attention</h2>")
        if sm.get("skipped"):
            body.append(f"<p class=muted>Skipped: {e('; '.join(sm['skipped']))}</p>")
    body.append("<h2>Check history</h2><div class=card><div class=scroll style='border:0'><table>"
                "<tr><th>Day<th>Attempt<th>Result<th>Finished<th class=num>Action<th class=num>Warnings<th>Error</tr>")
    for r in history:
        c = (r.summary or {}).get("findings", {})
        body.append(f"<tr><td>{e(r.slot)}<td>{r.attempt}<td class='s-{e(r.status)}'>{e(r.status)}"
                    f"<td>{_when(r.finished_at)}<td class=num>{c.get('action', '')}<td class=num>{c.get('warning', '')}"
                    f"<td class=t>{e(r.error or '')}")
    body.append(f"</table></div></div><p class=muted>Watchdog last checked in: "
                f"{_when(datetime.fromisoformat(h['watchdog_last_checkin'])) if h['watchdog_last_checkin'] else 'never'}"
                f"</p></div>")
    return page("Members portal dashboard", "".join(body))
