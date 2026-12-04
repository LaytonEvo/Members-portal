"""Alerts go to an incoming webhook (Slack compatible) and always to the logs."""
import logging
from datetime import timedelta

import httpx

from .config import settings
from .db import AlertState, aware, session, utcnow

log = logging.getLogger("monitor.alerts")


def send(text: str) -> bool:
    log.warning("ALERT: %s", text)
    if not settings.alert_webhook_url:
        return False
    try:
        r = httpx.post(settings.alert_webhook_url, json={"text": text}, timeout=15)
        return r.status_code < 300
    except httpx.HTTPError as e:
        log.error("alert webhook failed: %s", type(e).__name__)
        return False


def send_once(key: str, text: str, every_hours: float = 12) -> bool:
    """Send, but not more often than every_hours for the same problem."""
    with session() as s:
        st = s.get(AlertState, key)
        if st and utcnow() - aware(st.last_sent_at) < timedelta(hours=every_hours):
            return False
        if st:
            st.last_sent_at = utcnow()
        else:
            s.add(AlertState(key=key, last_sent_at=utcnow()))
        s.commit()
    send(text)
    return True


def clear(key: str) -> bool:
    """Returns True if the problem had been alerted (so a recovery message is due)."""
    with session() as s:
        st = s.get(AlertState, key)
        if not st:
            return False
        s.delete(st)
        s.commit()
        return True
