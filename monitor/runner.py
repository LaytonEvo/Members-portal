"""Durable job running.

All state is in the database, so a restart or redeploy loses nothing:
- each day's run is a "slot"; a slot is done once one attempt succeeds
- an attempt is claimed by inserting a row (unique constraint = lock)
- a running attempt must heartbeat; one that goes quiet is marked failed
- failed attempts are retried with a growing delay, up to max_attempts
"""
import logging
import traceback
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import alerts
from .config import settings
from .db import Finding, JobRun, aware, session, utcnow

log = logging.getLogger("monitor.runner")
DAILY = "daily_report"
BACKOFF_MIN = [5, 15, 45]


def current_slot(now_local: datetime) -> str | None:
    """Today's slot once the run time has passed, else None."""
    if now_local.time() >= settings.run_at:
        return now_local.date().isoformat()
    return None


def reap_stale(job: str) -> int:
    """Mark attempts that stopped heartbeating (crash, redeploy) as failed."""
    cutoff = utcnow() - timedelta(minutes=settings.heartbeat_timeout_min)
    n = 0
    with session() as s:
        for r in s.scalars(select(JobRun).where(JobRun.job == job, JobRun.status == "running")):
            if aware(r.heartbeat_at) < cutoff:
                r.status, r.finished_at, r.error = "failed", utcnow(), "abandoned: no heartbeat"
                n += 1
        s.commit()
    return n


def claim(job: str, slot: str) -> int | None:
    """Claim the next attempt for this slot if one is due. Returns run id or None."""
    with session() as s:
        runs = list(s.scalars(select(JobRun).where(JobRun.job == job, JobRun.slot == slot)
                              .order_by(JobRun.attempt)))
        if any(r.status in ("success", "running") for r in runs):
            return None
        if len(runs) >= settings.max_attempts:
            return None
        if runs:
            wait = BACKOFF_MIN[min(len(runs) - 1, len(BACKOFF_MIN) - 1)]
            if utcnow() - aware(runs[-1].finished_at) < timedelta(minutes=wait):
                return None
        run = JobRun(job=job, slot=slot, attempt=len(runs) + 1, status="running")
        s.add(run)
        try:
            s.commit()
        except IntegrityError:  # another process claimed it first
            s.rollback()
            return None
        return run.id


def heartbeat(run_id: int) -> None:
    with session() as s:
        r = s.get(JobRun, run_id)
        if r and r.status == "running":
            r.heartbeat_at = utcnow()
            s.commit()


def execute(run_id: int, fn) -> bool:
    """Run fn(beat) -> (summary, findings) and record the outcome."""
    last_beat = [utcnow()]

    def beat():
        if utcnow() - last_beat[0] > timedelta(seconds=30):
            heartbeat(run_id)
            last_beat[0] = utcnow()

    try:
        summary, findings = fn(beat)
    except Exception as e:
        log.error("run %s failed: %s", run_id, traceback.format_exc(limit=5))
        with session() as s:
            r = s.get(JobRun, run_id)
            r.status, r.finished_at, r.error = "failed", utcnow(), f"{type(e).__name__}: {e}"[:2000]
            final = r.attempt >= settings.max_attempts
            job, slot, attempt, err = r.job, r.slot, r.attempt, r.error
            s.commit()
        if final:
            alerts.send(f":red_circle: Portal monitor: {job} for {slot} FAILED after {attempt} attempts. "
                        f"Last error: {err}")
        return False
    with session() as s:
        r = s.get(JobRun, run_id)
        if r.status != "running":  # was reaped while still working; do not double-record
            log.warning("run %s finished after being marked %s", run_id, r.status)
        r.status, r.finished_at, r.error, r.summary = "success", utcnow(), None, summary
        for f in findings:
            s.add(Finding(run_id=run_id, **f))
        s.commit()
    return True


def tick(now_local: datetime, fn) -> str:
    """One scheduler pass. Safe to call as often as you like, from any process."""
    reap_stale(DAILY)
    slot = current_slot(now_local)
    if slot is None:
        return "not due"
    run_id = claim(DAILY, slot)
    if run_id is None:
        return "nothing to do"
    return "success" if execute(run_id, fn) else "failed"


def last_success(job: str) -> JobRun | None:
    with session() as s:
        return s.scalars(select(JobRun).where(JobRun.job == job, JobRun.status == "success")
                         .order_by(JobRun.finished_at.desc()).limit(1)).first()


def health(now: datetime | None = None) -> dict:
    """Is the daily job running on time, and is the watchdog watching?"""
    now = now or utcnow()
    problems = []
    if not settings.reporting_api_key and not settings.web_health_url:  # web service only
        problems.append("REPORTING_API_KEY is not set")
    ls = last_success(DAILY)
    daily_age = (now - aware(ls.finished_at)).total_seconds() / 3600 if ls else None
    if daily_age is None:
        problems.append("daily report has never succeeded")
    elif daily_age > settings.stale_after_hours:
        problems.append(f"no successful daily report for {daily_age:.1f} hours")
    wd = last_success("watchdog")
    wd_age = (now - aware(wd.finished_at)).total_seconds() / 3600 if wd else None
    if wd_age is not None and wd_age > settings.watchdog_stale_hours:
        problems.append(f"watchdog has not checked in for {wd_age:.1f} hours")
    return {
        "ok": not problems,
        "problems": problems,
        "daily_last_success": aware(ls.finished_at).isoformat() if ls else None,
        "daily_last_slot": ls.slot if ls else None,
        "watchdog_last_checkin": aware(wd.finished_at).isoformat() if wd else None,
    }
