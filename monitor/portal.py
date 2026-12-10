"""Read-only client for the members portal.

The agent API can change live deals, its writes are not audit-logged and deal
POSTs are not idempotent. This class is the ONLY way the monitor talks to the
portal, and it can only send GET. Do not add other methods here.
"""
import time

import httpx

from .config import settings

REPORTING_PATHS = {
    "customer_metrics": "/api/reporting/customer-metrics",
    "member_products": "/api/reporting/member-products",
    "membership_history": "/api/reporting/membership-history",
}
AGENT_PATHS = {
    "member_deals": "/api/agent/member-deals",
    "instant_deals": "/api/agent/instant-deals",
    "giveaway": "/api/agent/giveaway",
    "monthly_rewards": "/api/agent/monthly-rewards",
}


class PortalError(Exception):
    pass


class ReadOnlyPortal:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(
            base_url=settings.portal_base_url, timeout=30, transport=transport,
            headers={"User-Agent": "evo-portal-monitor/1.0"},
        )

    @property
    def has_agent_key(self) -> bool:
        return bool(settings.agent_api_key)

    def _get(self, path: str, key: str, params: dict | None = None) -> dict:
        last: Exception | None = None
        for _ in range(3):
            try:
                r = self._http.request("GET", path, params=params,
                                       headers={"Authorization": f"Bearer {key}"})
            except httpx.HTTPError as e:  # network trouble: retry
                last = PortalError(f"GET {path}: {type(e).__name__}")
                continue
            if r.status_code in (401, 403):
                raise PortalError(f"GET {path}: HTTP {r.status_code} (key rejected)")
            if r.status_code >= 500:
                last = PortalError(f"GET {path}: HTTP {r.status_code}")
                continue
            if r.status_code != 200:
                raise PortalError(f"GET {path}: HTTP {r.status_code}")
            return r.json()
        raise last  # type: ignore[misc]

    def reporting(self, name: str, **params) -> dict:
        if not settings.reporting_api_key:
            raise PortalError("REPORTING_API_KEY is not set")
        return self._get(REPORTING_PATHS[name], settings.reporting_api_key, params or None)

    def agent_deal(self, deal_id: int) -> dict:
        """One member deal by id (GET)."""
        if not settings.agent_api_key:
            raise PortalError("AGENT_API_KEY is not set")
        return self._get(f"{AGENT_PATHS['member_deals']}/{int(deal_id)}", settings.agent_api_key).get("deal", {})

    def agent_instant_deal(self, deal_id: int) -> dict:
        """One instant deal by id (GET)."""
        if not settings.agent_api_key:
            raise PortalError("AGENT_API_KEY is not set")
        return self._get(f"{AGENT_PATHS['instant_deals']}/{int(deal_id)}", settings.agent_api_key).get("deal", {})

    def agent(self, name: str, **params) -> dict:
        if not settings.agent_api_key:
            raise PortalError("AGENT_API_KEY is not set")
        return self._get(AGENT_PATHS[name], settings.agent_api_key, params or None)


class Shop:
    """Public storefront product JSON. No credentials, GET only."""

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=settings.shop_base_url, timeout=20, transport=transport,
                                  headers={"User-Agent": "evo-portal-monitor/1.0"},
                                  follow_redirects=True)

    def product(self, handle: str) -> dict | None:
        """Returns the product, None if it no longer exists. Raises on other errors."""
        for attempt in range(3):
            r = self._http.request("GET", f"/products/{handle}.js")
            if r.status_code not in (429, 502, 503, 504):
                break
            time.sleep(2 * (attempt + 1))  # rate limited: slow down and retry
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
