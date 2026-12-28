"""LiveGarminSource tests with an injected fake lib client (no network, no tokens)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from garmin_mcp.errors import (
    GarminAuthError,
    GarminNotFoundError,
    GarminRateLimitError,
    GarminUnavailableError,
)
from garmin_mcp.garmin.source import (
    READ_ONLY_METHODS,
    WRITE_METHODS,
    GarminSource,
    LiveGarminSource,
)


class FakeLibClient:
    def __init__(self) -> None:
        self.login_calls: list[str | None] = []
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.errors: list[Exception] = []  # popped one per call, before succeeding
        self.login_error: Exception | None = None
        self.delay = 0.0
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def login(self, tokenstore: str | None = None) -> None:
        time.sleep(0.02)
        self.login_calls.append(tokenstore)
        if self.login_error:
            raise self.login_error

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append((name, args, kwargs))
            error = self.errors.pop(0) if self.errors else None
        try:
            time.sleep(self.delay)
            if error:
                raise error
            return {"ok": name}
        finally:
            with self._lock:
                self.active -= 1

    def __getattr__(self, name: str) -> Any:
        if name.startswith("get_") or name == "delete_activity":
            return lambda *a, **k: self._record(name, a, k)
        raise AttributeError(name)


def make(client: FakeLibClient | None = None, **kwargs: Any) -> tuple[LiveGarminSource, Any]:
    client = client or FakeLibClient()
    kwargs.setdefault("backoff_base_s", 0)
    kwargs.setdefault("auth_cooldown_s", 0)
    kwargs.setdefault("rate_limit_cooldown_s", 0)
    return LiveGarminSource(Path("/nonexistent"), client_factory=lambda: client, **kwargs), client


def test_satisfies_protocol() -> None:
    source, _ = make()
    assert isinstance(source, GarminSource)


async def test_whitelist_rejects_before_touching_client() -> None:
    created: list[int] = []

    def factory() -> Any:
        created.append(1)
        return FakeLibClient()

    source = LiveGarminSource(Path("/x"), client_factory=factory)
    for name in ("delete_activity", "upload_activity", "login", "__class__"):
        with pytest.raises(PermissionError):
            await source._call(name, "1")
    # Writes are refused unless write_enabled (default: off).
    for call in (
        source.upload_workout({}),
        source.schedule_workout(1, "2026-12-01"),
        source.delete_workout(1),
    ):
        with pytest.raises(PermissionError):
            await call
    for name in WRITE_METHODS:
        with pytest.raises(PermissionError):
            await source._call(name, "1")
    # write_enabled opens exactly WRITE_METHODS, nothing else.
    enabled = LiveGarminSource(Path("/x"), client_factory=factory, write_enabled=True)
    for name in ("delete_activity", "upload_activity", "update_workout", "unschedule_workout"):
        with pytest.raises(PermissionError):
            await enabled._call(name, "1")
    assert created == []


async def test_all_protocol_methods_dispatch() -> None:
    source, client = make()
    await source.get_activities_by_date("2026-12-01", "2026-12-02", "running")
    await source.get_activity(5)
    await source.get_activity_splits(5)
    await source.get_activity_hr_in_timezones(5)
    await source.get_activity_weather(5)
    await source.get_activity_details(5, maxchart=100)
    for name in ("get_user_summary", "get_sleep_data", "get_hrv_data"):
        await getattr(source, name)("2026-12-01")
    await source.get_training_status("2026-12-01")
    await source.get_training_readiness("2026-12-01")
    for name in (
        "get_race_predictions",
        "get_personal_record",
        "get_heart_rate_zones",
        "get_user_profile",
        "get_lactate_threshold",
    ):
        await getattr(source, name)()
    await source.get_workouts()
    await source.get_workout_by_id(7)
    await source.get_scheduled_workouts(2026, 12)
    called = {c[0] for c in client.calls}
    assert called == READ_ONLY_METHODS
    by_name = {c[0]: c for c in client.calls}
    assert by_name["get_lactate_threshold"][2] == {"latest": True}
    assert by_name["get_activity"][1] == ("5",)  # activity ids are passed as str
    assert by_name["get_activity_details"][2] == {"maxchart": 100}


async def test_returns_raw_list_for_hr_zones() -> None:
    client = FakeLibClient()
    client.get_activity_hr_in_timezones = lambda *a, **k: [{"zoneNumber": 1}]  # type: ignore[method-assign]
    source, _ = make(client)
    assert await source.get_activity_hr_in_timezones(1) == [{"zoneNumber": 1}]


async def test_retry_on_429_then_success() -> None:
    client = FakeLibClient()
    client.errors = [
        GarminConnectTooManyRequestsError("429"),
        GarminConnectTooManyRequestsError("x"),
    ]
    source, _ = make(client)
    assert await source.get_user_summary("2026-12-01") == {"ok": "get_user_summary"}
    assert len(client.calls) == 3


async def test_429_exhaustion_raises_rate_limit() -> None:
    client = FakeLibClient()
    client.errors = [GarminConnectTooManyRequestsError("429")] * 10
    source, _ = make(client, max_retries=2)
    with pytest.raises(GarminRateLimitError):
        await source.get_user_summary("2026-12-01")
    assert len(client.calls) == 3  # first try + 2 retries


async def test_auth_error_mapped_and_login_retried_next_call() -> None:
    client = FakeLibClient()
    client.errors = [GarminConnectAuthenticationError("secret-token-abc")]
    source, _ = make(client)
    with pytest.raises(GarminAuthError) as info:
        await source.get_user_summary("2026-12-01")
    assert "secret" not in info.value.message
    assert "garmin_login.py" in info.value.message
    # next call logs in again and succeeds
    assert await source.get_user_summary("2026-12-01")
    assert len(client.login_calls) == 2


async def test_login_failure_maps_to_auth_error_and_retries_login() -> None:
    client = FakeLibClient()
    client.login_error = GarminConnectAuthenticationError("bad")
    source, _ = make(client)
    with pytest.raises(GarminAuthError):
        await source.get_user_summary("2026-12-01")
    client.login_error = None
    assert await source.get_user_summary("2026-12-01")
    assert len(client.login_calls) == 2


async def test_missing_token_file_with_default_client_is_auth_error(tmp_path: Path) -> None:
    source = LiveGarminSource(tmp_path)
    with pytest.raises(GarminAuthError):
        await source.get_user_summary("2026-12-01")


async def test_not_found_mapping() -> None:
    client = FakeLibClient()
    client.errors = [GarminConnectNotFoundError("404 /activity/1?token=abc")]
    source, _ = make(client)
    with pytest.raises(GarminNotFoundError):
        await source.get_activity(1)


async def test_unexpected_errors_are_generic() -> None:
    client = FakeLibClient()
    client.errors = [
        GarminConnectConnectionError("Bearer abc.def.ghi"),
        RuntimeError("password=hunter2"),
    ]
    source, _ = make(client)
    for _ in range(2):
        with pytest.raises(GarminUnavailableError) as info:
            await source.get_user_summary("2026-12-01")
        assert "abc" not in info.value.message
        assert "hunter2" not in info.value.message


async def test_lazy_login_only_once_with_concurrent_calls() -> None:
    source, client = make()
    assert client.login_calls == []
    await asyncio.gather(*(source.get_user_summary("2026-12-01") for _ in range(8)))
    assert client.login_calls == ["/nonexistent"]


async def test_semaphore_limits_concurrency() -> None:
    client = FakeLibClient()
    client.delay = 0.05
    source, _ = make(client, max_concurrency=2)
    await asyncio.gather(*(source.get_user_summary("2026-12-01") for _ in range(8)))
    assert client.max_active == 2


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_auth_failure_opens_breaker_then_recovers() -> None:
    clock = FakeClock()
    client = FakeLibClient()
    client.login_error = GarminConnectAuthenticationError("bad")
    source, _ = make(client, auth_cooldown_s=60, clock=clock)
    # 20 concurrent calls with dead tokens -> only ONE login attempt reaches Garmin.
    results = await asyncio.gather(
        *(source.get_user_summary("2026-12-01") for _ in range(20)), return_exceptions=True
    )
    assert all(isinstance(r, GarminAuthError) for r in results)
    assert len(client.login_calls) == 1
    # still blocked inside the cooldown, without touching Garmin
    client.login_error = None
    with pytest.raises(GarminAuthError):
        await source.get_user_summary("2026-12-01")
    assert len(client.login_calls) == 1
    # after the cooldown (e.g. new token file copied) it logs in again
    clock.now += 61
    assert await source.get_user_summary("2026-12-01")
    assert len(client.login_calls) == 2


async def test_rate_limit_exhaustion_opens_breaker() -> None:
    clock = FakeClock()
    client = FakeLibClient()
    client.errors = [GarminConnectTooManyRequestsError("429")] * 3
    source, _ = make(client, max_retries=2, rate_limit_cooldown_s=300, clock=clock)
    with pytest.raises(GarminRateLimitError):
        await source.get_user_summary("2026-12-01")
    calls_after_first = len(client.calls)
    results = await asyncio.gather(
        *(source.get_sleep_data("2026-12-01") for _ in range(30)), return_exceptions=True
    )
    assert all(isinstance(r, GarminRateLimitError) for r in results)
    assert len(client.calls) == calls_after_first  # no further upstream requests
    clock.now += 301
    assert await source.get_sleep_data("2026-12-01")


async def test_429_backoff_is_shared_between_calls() -> None:
    client = FakeLibClient()
    client.errors = [GarminConnectTooManyRequestsError("429")]
    source, _ = make(client, backoff_base_s=0.2, max_concurrency=1)
    start = time.monotonic()
    await asyncio.gather(*(source.get_user_summary(f"2026-12-0{i}") for i in range(1, 4)))
    # one 429 delays the queue once (~0.2 s), every call eventually succeeds
    assert time.monotonic() - start >= 0.2
    assert len(client.calls) == 4
