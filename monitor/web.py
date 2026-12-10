"""Always-on service: runs the scheduler and serves health and the report API."""
import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from sqlalchemy import select

from . import daily, dashboard, manage, runner
from .config import settings
from .db import Finding, JobRun, aware, get_engine, session

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps request URLs out of the logs
log = logging.getLogger("monitor.web")


def scheduler_pass() -> str:
    if not settings.reporting_api_key:
        return "not configured"  # do not burn the day's attempts on a missing key
    now_local = datetime.now(settings.tz)
    slot = runner.current_slot(now_local)
    result = runner.tick(now_local, daily.run_daily)
    if result == "success":
        daily.announce(runner.last_success(runner.DAILY).summary, slot)
    return result


async def scheduler_loop():
    while True:
        try:
            result = await asyncio.to_thread(scheduler_pass)
            if result not in ("not due", "nothing to do", "not configured"):
                log.info("scheduler: %s", result)
        except Exception:
            log.exception("scheduler pass crashed; will try again")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_engine()
    task = asyncio.create_task(scheduler_loop())
    yield
    task.cancel()


app = FastAPI(title="Evolution Golf portal monitor", lifespan=lifespan, docs_url=None, redoc_url=None)


app.include_router(dashboard.router)
app.include_router(manage.router)


def auth(authorization: str = Header(default="")):
    if not settings.dashboard_token:
        raise HTTPException(503, "DASHBOARD_TOKEN is not set")
    if not hmac.compare_digest(authorization, f"Bearer {settings.dashboard_token}"):
        raise HTTPException(401, "unauthorised")


@app.get("/health/live")
def live():
    """Used by Railway at deploy time: is the process up?"""
    return {"up": True}


@app.get("/health")
def health(response: Response):
    """Public and safe: timings only. 503 when the daily job is late."""
    h = runner.health()
    if not h["ok"]:
        response.status_code = 503
    return h


def _run(r: JobRun) -> dict:
    return {"id": r.id, "job": r.job, "slot": r.slot, "attempt": r.attempt, "status": r.status,
            "started_at": aware(r.started_at).isoformat(),
            "finished_at": aware(r.finished_at).isoformat() if r.finished_at else None,
            "error": r.error, "summary": r.summary}


@app.get("/api/runs", dependencies=[Depends(auth)])
def runs(job: str = runner.DAILY, limit: int = 30):
    with session() as s:
        rows = s.scalars(select(JobRun).where(JobRun.job == job).order_by(JobRun.id.desc()).limit(min(limit, 200)))
        return {"runs": [_run(r) for r in rows]}


@app.get("/api/report/latest", dependencies=[Depends(auth)])
def latest_report():
    r = runner.last_success(runner.DAILY)
    if not r:
        raise HTTPException(404, "no successful run yet")
    with session() as s:
        fs = s.scalars(select(Finding).where(Finding.run_id == r.id).order_by(Finding.severity, Finding.check))
        return {"run": _run(r), "findings": [
            {"check": f.check, "severity": f.severity, "title": f.title, "detail": f.detail} for f in fs]}
