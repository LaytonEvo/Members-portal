"""Independent check, run on its own schedule as a separate Railway cron service.

It does not trust the web service: it reads the run log directly and also
probes the web service from outside. Exits 0 unless it cannot do its job, so a
red watchdog run in Railway always means the watchdog itself is broken.
"""
import logging
import sys

import httpx

from . import alerts, runner
from .config import settings
from .db import JobRun, session, utcnow

log = logging.getLogger("monitor.watchdog")


def check() -> list[str]:
    problems = [p for p in runner.health()["problems"] if "watchdog" not in p]
    if settings.web_health_url:
        try:
            r = httpx.get(settings.web_health_url, timeout=20)
            if r.status_code not in (200, 503):  # 503 = up but reporting a problem already listed
                problems.append(f"web service health check returned HTTP {r.status_code}")
        except httpx.HTTPError as e:
            problems.append(f"web service is not reachable ({type(e).__name__})")
    return problems


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    problems = check()
    if problems:
        alerts.send_once("watchdog:problem", ":warning: Portal monitor is not healthy: " + "; ".join(problems),
                         every_hours=6)
    elif alerts.clear("watchdog:problem"):
        alerts.send(":white_check_mark: Portal monitor has recovered.")
    with session() as s:  # check in, so the web service can tell the watchdog is alive
        now = utcnow()
        s.add(JobRun(job="watchdog", slot=now.isoformat(), attempt=1,
                     status="success", finished_at=now, summary={"problems": problems}))
        s.commit()
    log.info("watchdog done: %s", problems or "healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
