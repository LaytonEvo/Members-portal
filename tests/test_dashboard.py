from fastapi.testclient import TestClient

from monitor import dashboard, runner
from monitor.config import settings
from monitor.db import Finding, JobRun, session, utcnow
from monitor.web import app


def client(password="letmein"):
    object.__setattr__(settings, "dashboard_password", password)
    dashboard._fails.clear()
    return TestClient(app, follow_redirects=False)


def seed():
    with session() as s:
        r = JobRun(job=runner.DAILY, slot="2026-12-04", attempt=1, status="success", finished_at=utcnow(),
                   summary={"member_deals": 133, "paid_members": 196, "findings": {"action": 1, "warning": 0, "info": 0}})
        s.add(r)
        s.flush()
        s.add(Finding(run_id=r.id, check="deal_no_saving", severity="action", title="Secret Bag <b>: shop price",
                      detail={"variants": [{"variant": "Black", "rrp": 119, "member_price": 101.15, "public_price": 99}]}))
        s.commit()


def test_nothing_is_shown_without_signing_in():
    seed()
    c = client()
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "101.15" not in c.get("/login").text
    c.cookies.set(dashboard.COOKIE, "9999999999.forged")
    assert c.get("/").status_code == 303


def test_wrong_password_then_right_password():
    seed()
    c = client()
    assert c.post("/login", content="password=nope").status_code == 401
    r = c.post("/login", content="password=letmein")
    assert r.status_code == 303 and dashboard.COOKIE in r.cookies
    c.cookies.set(dashboard.COOKIE, r.cookies[dashboard.COOKIE])
    page = c.get("/")
    assert page.status_code == 200 and "£101.15" in page.text and "No saving for members" in page.text
    assert "<b>:" not in page.text  # titles are escaped


def test_changing_the_password_signs_everyone_out():
    c = client()
    cookie = c.post("/login", content="password=letmein").cookies[dashboard.COOKIE]
    object.__setattr__(settings, "dashboard_password", "new")
    c.cookies.set(dashboard.COOKIE, cookie)
    assert c.get("/").status_code == 303


def test_lockout_after_repeated_failures_and_closed_when_unset():
    c = client()
    for _ in range(8):
        c.post("/login", content="password=x")
    assert c.post("/login", content="password=letmein").status_code == 429
    c = client(password="")
    assert c.get("/login").status_code == 503 and c.get("/").status_code == 303
