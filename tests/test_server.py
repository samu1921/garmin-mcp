"""Auth middleware, /health and a real MCP round trip over HTTP (uvicorn on a free port)."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from datetime import date

import httpx2 as httpx  # fastmcp vendors httpx2 (plain httpx is not installed)
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import ValidationError

from garmin_mcp.cache import MemoryCache
from garmin_mcp.config import Settings
from garmin_mcp.server import create_app
from tests.test_tools import StubSource

TOKEN = "0123456789abcdef" * 3
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    settings = Settings(mcp_bearer_token=TOKEN, garmin_fake=False)  # type: ignore[call-arg]
    app = create_app(settings, StubSource(), MemoryCache(), today=lambda: date(2026, 12, 11))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def test_health_needs_no_auth_and_leaks_nothing(base_url):
    r = httpx.get(f"{base_url}/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_only_for_get(base_url):
    assert httpx.post(f"{base_url}/health").status_code == 401


def test_missing_header_is_401(base_url):
    r = httpx.post(f"{base_url}/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert r.json() == {"error": "unauthorized"}
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        "Bearer " + "x" * 40,
        "Bearer " + TOKEN[:-1],
        "Bearer " + TOKEN + "x",
        "Bearer  " + TOKEN,
        "bearer " + TOKEN,
        "BEARER " + TOKEN,
        "Bearer",
        "Basic " + TOKEN,
        TOKEN,
    ],
)
def test_wrong_header_variants_are_401(base_url, header):
    r = httpx.post(f"{base_url}/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": header})
    assert r.status_code == 401


def test_token_in_query_string_is_not_accepted(base_url):
    r = httpx.post(
        f"{base_url}/mcp?token={TOKEN}&access_token={TOKEN}", json=INIT, headers=MCP_HEADERS
    )
    assert r.status_code == 401


def test_other_paths_and_methods_are_protected(base_url):
    assert httpx.get(f"{base_url}/mcp").status_code == 401
    assert httpx.get(f"{base_url}/nope").status_code == 401
    assert httpx.delete(f"{base_url}/mcp").status_code == 401


def test_correct_token_initialises(base_url):
    r = httpx.post(
        f"{base_url}/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    )
    assert r.status_code == 200
    assert "garmin-connect" in r.text


async def test_full_mcp_round_trip(base_url):
    transport = StreamableHttpTransport(
        f"{base_url}/mcp", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    async with Client(transport) as client:
        tools = await client.list_tools()
        assert len(tools) == 13
        result = await client.call_tool("get_daily_summary", {"date": "2026-12-10"})
        assert result.structured_content["steps"] == 11234
        result = await client.call_tool("get_race_predictions", {})
        assert result.structured_content["predictions"]["10k"]["time"] == "45:30"


async def test_client_with_wrong_token_fails(base_url):
    transport = StreamableHttpTransport(f"{base_url}/mcp", headers={"Authorization": "Bearer nope"})
    with pytest.raises(Exception):  # noqa: B017 - exact type depends on the transport
        async with Client(transport) as client:
            await client.list_tools()


def test_settings_reject_short_or_padded_tokens():
    with pytest.raises(ValidationError):
        Settings(mcp_bearer_token="short")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(mcp_bearer_token=" " + "a" * 40)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(mcp_bearer_token="a" * 40)  # low entropy  # type: ignore[call-arg]
