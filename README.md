# Evolution Golf portal monitor

A report-only daily check of the members portal. It reads the portal and the
public shop, records what it finds, and tells you if anything needs attention.
**It never changes anything on the portal.**

## What it checks, every morning at 06:30 UK time

| Check | Source |
| --- | --- |
| Member deals where the shop price is now the same as or lower than the member price | Reporting API + public shop |
| Member deals where the RRP in the portal no longer matches the shop | Reporting API + public shop |
| Deals sold out on the shop, or whose product page has gone | Reporting API + public shop |
| Deals past their end date, or with a saving under the minimum | Reporting API |
| Stored RRP that matches no Shopify price | Agent API (GET) |
| Is an instant deal live? | Agent API (GET) |
| Giveaway and monthly reward set up for this month (and next month from the 20th) | Agent API (GET) |
| Member numbers, joins and cancellations | Reporting API |

## Safety

- `monitor/portal.py` is the only code that talks to the portal and it can only
  send GET. A test fails the build if a write call is ever added to it.
- A rejected key (401/403) stops that call at once: no retries, no workarounds.
- API keys are read from environment variables and never logged.
- Member prices are stored in the database and served only behind
  `DASHBOARD_TOKEN`. Alert messages carry counts only.

## Changes to the portal (off by default)

The dashboard can send three changes to a member deal, each only when a
signed-in person approves one deal on a preview page. Code: `monitor/portal_write.py`.

| Action | Call | Offered on |
| --- | --- | --- |
| Retire deal | `PATCH {id}` with `status: INACTIVE` | sold out, no saving, past end date, page missing |
| Refresh from Shopify | `POST {id}/refresh` | RRP out of date, page missing |
| Refresh and reset RRP | `POST {id}/refresh` with `reset_rrp` | stored RRP wrong |

Two more pages use the same form, preview, named approval steps:

- **Instant deals** (`/instant`): create one from a shop product link, edit one
  that has not started, hide or show one. Creation sends an `Idempotency-Key`,
  so a repeat cannot make a second deal. `allow_below_cost` can never be sent.
- **Giveaways** (`/giveaway`): save a month's campaign. Each one gets terms built
  from the template in `monitor/terms.py`. A giveaway cannot be set live until
  its terms have no gaps; complete terms for a live or closed giveaway are
  public at `/terms/YYYY-MM`.

- **Monthly rewards** (`/rewards`): save a month's reward. Vouchers are capped
  at £500 or 100% in the dashboard.
- **Reprice** (`/reprice?deal=ID`, offered on no-saving deals): change a member
  deal's portal price, then refresh it from Shopify, under one approval. The
  new price cannot be above today's cheapest shop price, and members must still
  save at least `MIN_SAVING_PCT`.

The approver's name is sent as `X-Actor` so it appears in the portal's audit log.
After an unclear reply the deal is read back (GET) to see whether the change landed.

- Off unless `WRITES_ENABLED=1` is set on the web service.
- Scheduled jobs never write. `monitor/portal.py` stays GET-only.
- Every attempt is logged in the `actions` table before it is sent, with who
  approved it, what was sent and what the portal replied.
- Never retried automatically. If the result is unclear it says so.
- At most `MAX_WRITES_PER_DAY` (default 30) in 24 hours.

## How it stays running

Two Railway services share one Postgres database.

- **web** (always on): every minute it asks "has today's run succeeded?". If
  not, it claims the run in the database and does it. Failed runs are retried
  after 5, 15 and 45 minutes. A run that dies mid-way (crash, redeploy) stops
  heartbeating, is marked failed and retried. All state is in the database, so
  a restart loses nothing.
- **watchdog** (cron, hourly): a separate process that reads the run log and
  probes the web service from outside. It alerts if there has been no
  successful run for 26 hours or the web service is down, and says when it has
  recovered. The web service in turn reports if the watchdog stops checking in.

`GET /health` returns 200 when everything is on time and 503 with the reason
when it is not, so any uptime monitor can watch it too.

## Settings (environment variables)

| Variable | Needed | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | yes | Postgres |
| `REPORTING_API_KEY` | yes | Portal reporting API (read-only key) |
| `AGENT_API_KEY` | optional | Instant deal, giveaway, reward and stored-RRP checks. Used for GET only. Without it those checks are skipped and the report says so. |
| `ALERT_WEBHOOK_URL` | recommended | Slack incoming webhook for the morning summary and alerts |
| `DASHBOARD_PASSWORD` | for the dashboard | Shared password for the dashboard at `/`. Changing it signs everyone out. |
| `DASHBOARD_TOKEN` | for the API | Bearer token for `/api/report/latest` and `/api/runs` |
| `WEB_HEALTH_URL` | watchdog | Full URL of the web service `/health/live` |
| `MIN_SAVING_PCT` | optional | Minimum member saving, default 15 |
| `RUN_AT` | optional | Daily run time, UK time, default `06:30` |

## Run locally

    pip install -r requirements-dev.txt
    pytest
    python -m monitor.run_once    # one read-only pass, prints a summary, stores nothing

Watchdog start command on Railway: `python -m monitor.watchdog`
