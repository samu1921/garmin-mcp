"""Workout calls of LiveGarminSource through the real garminconnect client, HTTP mocked.

Only ``requests.Session.request`` of the lib's API session is replaced, so URLs, HTTP methods,
JSON bodies and the error translation of the lib are the real ones.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import requests
from garminconnect import Garmin

from garmin_mcp.errors import (
    GarminAuthError,
    GarminNotFoundError,
    GarminRateLimitError,
    GarminWriteError,
)
from garmin_mcp.garmin import source as source_module
from garmin_mcp.garmin.source import LiveGarminSource

API = "https://connectapi.garmin.com"
PAYLOAD = {"workoutName": "[Claude] x", "workoutSegments": []}
WRITES = {
    "upload": lambda s: s.upload_workout(PAYLOAD),
    "schedule": lambda s: s.schedule_workout(77, "2026-12-15"),
    "delete": lambda s: s.delete_workout(77),
}


class Response:
    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status_code = status
        self.body = {} if body is None else body

    def json(self) -> Any:
        return self.body


class Http:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.queue: list[Response | Exception] = []
        self.default: Response | Exception = Response()

    def __call__(self, method: str, url: str, **kwargs: Any) -> Response:
        self.requests.append((method, url, kwargs))
        result = self.queue.pop(0) if self.queue else self.default
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def http(monkeypatch) -> Http:
    fake = Http()

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected network access")

    monkeypatch.setattr(requests.Session, "request", no_network)
    return fake


def make(http: Http, **kwargs: Any) -> LiveGarminSource:
    def factory() -> Garmin:
        client = Garmin()
        client.client.di_token = "test-token"  # not a JWT: never treated as expiring
        client.client._api_session.request = http
        client.login = lambda tokenstore=None: (None, None)  # type: ignore[method-assign]
        return client

    kwargs.setdefault("write_enabled", True)
    kwargs.setdefault("write_interval_s", 0)
    kwargs.setdefault("backoff_base_s", 0)
    kwargs.setdefault("auth_cooldown_s", 0)
    kwargs.setdefault("rate_limit_cooldown_s", 0)
    return LiveGarminSource(Path("/nonexistent"), client_factory=factory, **kwargs)


def sent(http: Http) -> list[tuple[str, str, Any]]:
    return [(m, u, k.get("json")) for m, u, k in http.requests]


async def test_write_requests(http: Http) -> None:
    source = make(http)
    http.queue = [Response(body={"workoutId": 77}), Response(body={"workoutScheduleId": 9})]
    http.default = Response(204)
    assert await source.upload_workout(PAYLOAD) == {"workoutId": 77}
    assert await source.schedule_workout(77, "2026-12-15") == {"workoutScheduleId": 9}
    assert await source.delete_workout(77) is None
    assert sent(http) == [
        ("POST", f"{API}/workout-service/workout", PAYLOAD),
        ("POST", f"{API}/workout-service/schedule/77", {"date": "2026-12-15"}),
        ("DELETE", f"{API}/workout-service/workout/77", None),
    ]
    assert http.requests[0][2]["headers"]["Authorization"] == "Bearer test-token"


async def test_read_requests(http: Http) -> None:
    source = make(http, write_enabled=False)
    await source.get_workout_by_id(77)
    await source.get_scheduled_workouts(2026, 12)
    await source.get_scheduled_workouts(2027, 1)
    await source.get_workouts()
    assert [(m, u) for m, u, _ in http.requests] == [
        ("GET", f"{API}/workout-service/workout/77"),
        ("GET", f"{API}/calendar-service/year/2026/month/11"),  # months are 0-based
        ("GET", f"{API}/calendar-service/year/2027/month/0"),
        ("GET", f"{API}/workout-service/workouts"),
    ]
    assert http.requests[3][2]["params"] == {
        "start": 0,
        "limit": 100,
        "orderBy": "CREATED_DATE",
        "orderSeq": "DESC",
    }


@pytest.mark.parametrize("write", list(WRITES))
async def test_disabled_writes_send_nothing(http: Http, write: str) -> None:
    with pytest.raises(PermissionError):
        await WRITES[write](make(http, write_enabled=False))
    assert http.requests == []


@pytest.mark.parametrize("write", list(WRITES))
@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (Response(400, {"message": "secret detail"}), "rejected the request (HTTP 400)"),
        (Response(500), "did not confirm"),
        (requests.ConnectionError("Bearer abc.def"), "did not confirm"),
        (requests.Timeout("read timed out"), "did not confirm"),
    ],
    ids=["400", "500", "connection", "timeout"],
)
async def test_failed_write_is_not_repeated(
    http: Http, write: str, failure: Response | Exception, text: str
) -> None:
    http.default = failure
    with pytest.raises(GarminWriteError) as info:
        await WRITES[write](make(http))
    assert text in info.value.message
    assert "secret" not in info.value.message and "abc" not in info.value.message
    assert len(http.requests) == 1


@pytest.mark.parametrize("write", list(WRITES))
async def test_429_is_retried(http: Http, write: str) -> None:
    http.queue = [Response(429), Response(429)]
    await WRITES[write](make(http))
    assert len(http.requests) == 3
    assert len({(m, u) for m, u, _ in http.requests}) == 1


async def test_429_exhausted(http: Http) -> None:
    http.default = Response(429)
    with pytest.raises(GarminRateLimitError):
        await make(http, max_retries=2).upload_workout(PAYLOAD)
    assert len(http.requests) == 3


@pytest.mark.parametrize("write", list(WRITES))
async def test_401(http: Http, write: str) -> None:
    http.default = Response(401)
    with pytest.raises(GarminAuthError):
        await WRITES[write](make(http))
    # The lib itself re-sends once after trying to refresh the token; we add nothing.
    assert len(http.requests) == 2


@pytest.mark.parametrize("write", list(WRITES))
async def test_404(http: Http, write: str) -> None:
    http.default = Response(404)
    with pytest.raises(GarminNotFoundError):
        await WRITES[write](make(http))
    assert len(http.requests) == 1


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_spacing_between_writes(http: Http, monkeypatch) -> None:
    clock = Clock()
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(source_module.asyncio, "sleep", fake_sleep)
    times: list[float] = []
    original = Http.__call__

    def timed(method: str, url: str, **kwargs: Any) -> Response:
        times.append(clock.now)
        return original(http, method, url, **kwargs)

    source = make(timed, clock=clock, write_interval_s=2.0)  # type: ignore[arg-type]
    await asyncio.gather(*(WRITES[w](source) for w in WRITES))
    assert times == [1000.0, 1002.0, 1004.0]
    assert slept == [2.0, 2.0]
    clock.now += 1.5
    await source.delete_workout(77)
    assert slept[-1] == pytest.approx(0.5)
    clock.now += 10
    await source.delete_workout(77)
    assert len(slept) == 3  # no wait needed


async def test_hourly_cap(http: Http) -> None:
    clock = Clock()
    source = make(http, clock=clock, max_writes_per_hour=3)
    http.queue = [Response(), Response(500), Response()]
    await source.upload_workout(PAYLOAD)
    with pytest.raises(GarminWriteError):
        await source.upload_workout(PAYLOAD)  # failed writes count too
    await source.upload_workout(PAYLOAD)
    with pytest.raises(GarminRateLimitError, match="3 per hour"):
        await source.upload_workout(PAYLOAD)
    assert len(http.requests) == 3
    await source.get_workout_by_id(77)  # reads are not capped
    clock.now += 3599
    with pytest.raises(GarminRateLimitError):
        await source.delete_workout(77)
    clock.now += 1
    await source.delete_workout(77)
    assert len(http.requests) == 5
