"""Settings, all read from environment variables. Secrets are never logged."""
import os
from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _db_url() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///monitor.db")
    # Railway gives postgresql://; SQLAlchemy needs the driver named.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass(frozen=True)
class Settings:
    portal_base_url: str = os.environ.get("PORTAL_BASE_URL", "https://members.evolutiongolf.co.uk")
    shop_base_url: str = os.environ.get("SHOP_BASE_URL", "https://evolutiongolf.co.uk")
    reporting_api_key: str = os.environ.get("REPORTING_API_KEY", "")
    agent_api_key: str = os.environ.get("AGENT_API_KEY", "")  # optional; used for GET only
    database_url: str = _db_url()
    dashboard_token: str = os.environ.get("DASHBOARD_TOKEN", "")
    dashboard_password: str = os.environ.get("DASHBOARD_PASSWORD", "")
    alert_webhook_url: str = os.environ.get("ALERT_WEBHOOK_URL", "")
    web_health_url: str = os.environ.get("WEB_HEALTH_URL", "")
    tz: ZoneInfo = ZoneInfo(os.environ.get("TZ_NAME", "Europe/London"))
    run_at: time = time.fromisoformat(os.environ.get("RUN_AT", "06:30"))
    max_attempts: int = int(os.environ.get("MAX_ATTEMPTS", 4))
    # A run with no heartbeat for this long is treated as dead.
    heartbeat_timeout_min: float = _f("HEARTBEAT_TIMEOUT_MIN", 10)
    # Alert if there has been no successful daily run for this long.
    stale_after_hours: float = _f("STALE_AFTER_HOURS", 26)
    # Alert if the watchdog itself has not checked in for this long.
    watchdog_stale_hours: float = _f("WATCHDOG_STALE_HOURS", 3)
    # Deal rules (placeholders until the business confirms them).
    min_saving_pct: float = _f("MIN_SAVING_PCT", 15)
    # Changes to the portal: off unless switched on, and capped per day.
    writes_enabled: bool = os.environ.get("WRITES_ENABLED", "0") == "1"
    max_writes_per_day: int = int(os.environ.get("MAX_WRITES_PER_DAY", 30))
    check_shopify: bool = os.environ.get("CHECK_SHOPIFY", "1") == "1"


settings = Settings()
