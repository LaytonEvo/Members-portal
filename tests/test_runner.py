from datetime import datetime, timedelta

from monitor import runner
from monitor.config import settings
from monitor.db import JobRun, session, utcnow

AFTER = datetime(2026, 12, 4, 7, 0, tzinfo=settings.tz)
BEFORE = datetime(2026, 12, 4, 5, 0, tzinfo=settings.tz)
ok = lambda beat: ({"n": 1}, [{"check": "c", "severity": "info", "title": "t", "detail": {}}])


def boom(beat):
    raise RuntimeError("portal down")


def runs():
    with session() as s:
        return s.query(JobRun).order_by(JobRun.id).all()


def test_not_due_before_run_time():
    assert runner.tick(BEFORE, ok) == "not due"
    assert runs() == []


def test_runs_once_per_day():
    assert runner.tick(AFTER, ok) == "success"
    assert runner.tick(AFTER, ok) == "nothing to do"
    assert len(runs()) == 1 and runner.health()["ok"]


def test_failure_retries_after_backoff_then_gives_up(monkeypatch):
    sent = []
    monkeypatch.setattr(runner.alerts, "send", lambda t: sent.append(t))
    assert runner.tick(AFTER, boom) == "failed"
    assert runner.tick(AFTER, boom) == "nothing to do"  # backoff not elapsed
    for _ in range(settings.max_attempts - 1):
        with session() as s:  # pretend time has passed
            for r in s.query(JobRun):
                r.finished_at = utcnow() - timedelta(hours=2)
            s.commit()
        assert runner.tick(AFTER, boom) == "failed"
    assert len(runs()) == settings.max_attempts
    assert len(sent) == 1 and "FAILED" in sent[0]  # one alert, only on the final failure
    with session() as s:
        for r in s.query(JobRun):
            r.finished_at = utcnow() - timedelta(hours=2)
        s.commit()
    assert runner.tick(AFTER, boom) == "nothing to do"


def test_recovers_on_retry():
    runner.tick(AFTER, boom)
    with session() as s:
        s.query(JobRun).update({"finished_at": utcnow() - timedelta(hours=1)})
        s.commit()
    assert runner.tick(AFTER, ok) == "success"
    assert [r.status for r in runs()] == ["failed", "success"]


def test_crashed_run_is_reaped_and_retried():
    with session() as s:  # a run that died mid-flight (redeploy, crash)
        s.add(JobRun(job=runner.DAILY, slot="2026-12-04", attempt=1, status="running",
                     heartbeat_at=utcnow() - timedelta(hours=1)))
        s.commit()
    assert runner.tick(AFTER, ok) == "nothing to do"  # reaped; backoff starts now
    assert runs()[0].status == "failed" and "abandoned" in runs()[0].error
    with session() as s:
        s.query(JobRun).update({"finished_at": utcnow() - timedelta(hours=1)})
        s.commit()
    assert runner.tick(AFTER, ok) == "success"


def test_live_run_is_not_duplicated():
    with session() as s:
        s.add(JobRun(job=runner.DAILY, slot="2026-12-04", attempt=1, status="running"))
        s.commit()
    assert runner.tick(AFTER, ok) == "nothing to do"
    assert len(runs()) == 1


def test_health_flags_stale_daily_and_stale_watchdog():
    assert not runner.health()["ok"]  # never run
    runner.tick(AFTER, ok)
    assert runner.health()["ok"]
    later = utcnow() + timedelta(hours=settings.stale_after_hours + 1)
    assert "no successful daily report" in runner.health(later)["problems"][0]
    with session() as s:
        s.add(JobRun(job="watchdog", slot="x", attempt=1, status="success", finished_at=utcnow()))
        s.commit()
    soon = utcnow() + timedelta(hours=settings.watchdog_stale_hours + 1)
    assert any("watchdog" in p for p in runner.health(soon)["problems"])
