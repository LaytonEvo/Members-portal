"""The portal client must never send anything but GET."""
import ast
import pathlib

import httpx
import pytest

from monitor import portal as portal_mod
from monitor.portal import PortalError, ReadOnlyPortal


def test_client_only_sends_get(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req.method)
        return httpx.Response(200, json={"deals": []})

    object.__setattr__(portal_mod.settings, "reporting_api_key", "r")
    object.__setattr__(portal_mod.settings, "agent_api_key", "a")
    p = ReadOnlyPortal(transport=httpx.MockTransport(handler))
    for n in portal_mod.REPORTING_PATHS:
        p.reporting(n)
    for n in portal_mod.AGENT_PATHS:
        p.agent(n)
    p.agent_deal(314)
    assert set(seen) == {"GET"} and len(seen) == 8


def test_no_write_verbs_in_portal_source():
    """Guard against someone adding a write call to the portal client later."""
    src = pathlib.Path(portal_mod.__file__).read_text()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"post", "put", "patch", "delete"}, node.attr
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value.upper() not in {"POST", "PUT", "PATCH", "DELETE"}


def test_rejected_key_stops_immediately():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401)

    object.__setattr__(portal_mod.settings, "reporting_api_key", "r")
    p = ReadOnlyPortal(transport=httpx.MockTransport(handler))
    with pytest.raises(PortalError, match="401"):
        p.reporting("customer_metrics")
    assert len(calls) == 1  # no retries, no workarounds
