"""GarminSource protocol (frozen contract) and the live implementation.

Every protocol method mirrors the ``garminconnect.Garmin`` method of the same name, is
async, takes ISO ``YYYY-MM-DD`` strings for dates and returns the *raw* decoded JSON
(dict/list/None) exactly as Garmin Connect delivers it. Normalisation happens elsewhere
(``garmin_mcp.formatting``). See CONTRACTS.md section 3.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from garmin_mcp.errors import (
    GarminAuthError,
    GarminMCPError,
    GarminNotFoundError,
    GarminRateLimitError,
    GarminUnavailableError,
    GarminWriteError,
)
from garmin_mcp.garmin.auth import RELOGIN_MESSAGE, check_token_store

# The only garminconnect.Garmin methods the server is ever allowed to invoke are the read-only
# GET endpoints in READ_ONLY_METHODS and, if GARMIN_WRITE_ENABLED is set, WRITE_METHODS.
# LiveGarminSource enforces both lists at call time.
READ_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "get_activities_by_date",
        "get_activity",
        "get_activity_splits",
        "get_activity_hr_in_timezones",
        "get_activity_weather",
        "get_activity_details",
        "get_user_summary",
        "get_sleep_data",
        "get_hrv_data",
        "get_training_status",
        "get_training_readiness",
        "get_race_predictions",
        "get_personal_record",
        "get_heart_rate_zones",
        "get_user_profile",
        "get_lactate_threshold",
        "get_workouts",
        "get_workout_by_id",
        "get_scheduled_workouts",
    }
)
WRITE_METHODS: frozenset[str] = frozenset({"upload_workout", "schedule_workout", "delete_workout"})


@runtime_checkable
class GarminSource(Protocol):
    """Async facade over Garmin Connect. Returns raw Garmin JSON."""

    async def get_activities_by_date(
        self, startdate: str, enddate: str, activitytype: str | None = None
    ) -> list[dict[str, Any]]: ...

    async def get_activity(self, activity_id: int) -> dict[str, Any]: ...

    async def get_activity_splits(self, activity_id: int) -> dict[str, Any]: ...

    async def get_activity_hr_in_timezones(self, activity_id: int) -> list[dict[str, Any]]: ...

    async def get_activity_weather(self, activity_id: int) -> dict[str, Any] | None: ...

    async def get_activity_details(
        self, activity_id: int, maxchart: int = 2000
    ) -> dict[str, Any]: ...

    async def get_user_summary(self, cdate: str) -> dict[str, Any]: ...

    async def get_sleep_data(self, cdate: str) -> dict[str, Any]: ...

    async def get_hrv_data(self, cdate: str) -> dict[str, Any] | None: ...

    async def get_training_status(self, cdate: str) -> dict[str, Any]: ...

    async def get_training_readiness(self, cdate: str) -> list[dict[str, Any]]: ...

    async def get_race_predictions(self) -> dict[str, Any]: ...

    async def get_personal_record(self) -> list[dict[str, Any]]: ...

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]: ...

    async def get_user_profile(self) -> dict[str, Any]: ...

    async def get_lactate_threshold(self) -> dict[str, Any]: ...

    async def get_workouts(self) -> list[dict[str, Any]]: ...

    async def get_workout_by_id(self, workout_id: int) -> dict[str, Any]: ...

    async def get_scheduled_workouts(self, year: int, month: int) -> dict[str, Any]: ...

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def schedule_workout(self, workout_id: int, cdate: str) -> dict[str, Any]: ...

    async def delete_workout(self, workout_id: int) -> None: ...


# ---------------------------------------------------------------------------
# Live implementation
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def _relogin_error() -> GarminAuthError:
    return GarminAuthError(RELOGIN_MESSAGE)


def _invoke_write(method: Callable[..., Any], *args: Any) -> Any:
    """Call a write method of the lib and classify its HTTP errors.

    Unlike the getters, the lib's write methods raise a plain ``GarminConnectConnectionError``
    for every HTTP error, including 401 and 429.
    """
    try:
        return method(*args)
    except GarminConnectNotFoundError:
        raise
    except GarminConnectConnectionError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 429:
            raise GarminConnectTooManyRequestsError("429") from None
        if status == 401:
            raise GarminConnectAuthenticationError("401") from None
        if isinstance(status, int) and 400 <= status < 500:
            raise GarminWriteError(
                f"Garmin rejected the request (HTTP {status}). Nothing was changed."
            ) from None
        raise GarminWriteError() from None


class LiveGarminSource:
    """``GarminSource`` backed by ``garminconnect.Garmin`` using stored tokens only.

    Authentication: ``Garmin()`` is created without e-mail/password and ``login(tokenstore=
    <token_dir>)`` loads ``<token_dir>/garmin_tokens.json`` (garminconnect 0.3.22). The
    library refreshes the DI access token shortly before expiry (on login and on 401) and
    writes the refreshed tokens back to the same file itself (``_persist_tokens``), so the
    token directory must be writable. No password ever exists on the server; when the
    refresh token is dead every call raises ``GarminAuthError`` and the next call retries
    the login (e.g. after a new token file was copied to the server).

    Only methods listed in ``READ_ONLY_METHODS`` can be dispatched, plus ``WRITE_METHODS`` if
    ``write_enabled``. Writes run one at a time, at least ``write_interval_s`` apart and at most
    ``max_writes_per_hour``; only a 429 is retried, because after any other error the write may
    already have been applied. Library calls are
    synchronous and run in worker threads, limited by a semaphore. HTTP 429 is retried with
    exponential backoff plus jitter, then surfaces as ``GarminRateLimitError``.

    Circuit breaker (protects the Garmin account from request storms, e.g. a 90-day range
    fanning out into 90 parallel calls): a 429 sets a *shared* backoff that every pending
    call waits for; after an auth failure or exhausted 429 retries all further calls fail
    fast for ``auth_cooldown_s`` / ``rate_limit_cooldown_s`` without contacting Garmin.
    """

    def __init__(
        self,
        token_dir: Path,
        *,
        max_concurrency: int = 3,
        max_retries: int = 3,
        backoff_base_s: float = 2.0,
        client_factory: Callable[[], Any] | None = None,
        auth_cooldown_s: float = 60.0,
        rate_limit_cooldown_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        write_enabled: bool = False,
        write_interval_s: float = 2.0,
        max_writes_per_hour: int = 20,
    ) -> None:
        self._token_dir = Path(token_dir)
        self._max_retries = max(0, max_retries)
        self._backoff_base_s = backoff_base_s
        self._client_factory = client_factory
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._login_lock = asyncio.Lock()
        self._client: Any | None = None
        self._auth_cooldown_s = auth_cooldown_s
        self._rate_limit_cooldown_s = rate_limit_cooldown_s
        self._clock = clock
        self._blocked_until = 0.0
        self._blocked_error: Callable[[], GarminMCPError] | None = None
        self._backoff_until = 0.0
        self._write_enabled = write_enabled
        self._write_interval_s = write_interval_s
        self._max_writes_per_hour = max_writes_per_hour
        self._write_lock = asyncio.Lock()
        self._write_times: deque[float] = deque()

    # -- circuit breaker ---------------------------------------------------------

    def _check_breaker(self) -> None:
        if self._blocked_error is not None and self._clock() < self._blocked_until:
            raise self._blocked_error()

    def _trip(self, error_factory: Callable[[], GarminMCPError], seconds: float) -> None:
        if seconds > 0:
            self._blocked_until = self._clock() + seconds
            self._blocked_error = error_factory
            logger.warning("Garmin circuit breaker open for %.0fs", seconds)

    async def _wait_shared_backoff(self) -> None:
        delay = self._backoff_until - self._clock()
        if delay > 0:
            await asyncio.sleep(delay)

    # -- login ---------------------------------------------------------------

    def _login_sync(self) -> Any:
        if self._client_factory is None:
            check_token_store(self._token_dir)
            client = Garmin()
        else:
            client = self._client_factory()
        client.login(tokenstore=str(self._token_dir))
        return client

    async def ensure_logged_in(self) -> Any:
        """Log in lazily (once, even with concurrent callers) and return the lib client."""
        client = self._client
        if client is not None:
            return client
        async with self._login_lock:
            if self._client is not None:
                return self._client
            # Re-check inside the lock: callers queued behind a failed login fail fast.
            self._check_breaker()
            try:
                self._client = await asyncio.to_thread(self._login_sync)
            except GarminMCPError:
                raise
            except GarminConnectAuthenticationError:
                self._trip(_relogin_error, self._auth_cooldown_s)
                raise GarminAuthError(RELOGIN_MESSAGE) from None
            except GarminConnectTooManyRequestsError:
                self._trip(GarminRateLimitError, self._rate_limit_cooldown_s)
                raise GarminRateLimitError() from None
            except Exception as exc:
                logger.warning("Garmin login failed: %s", type(exc).__name__)
                raise GarminUnavailableError() from None
            return self._client

    # -- dispatcher ------------------------------------------------------------

    async def _call(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        is_write = method_name in WRITE_METHODS
        if not (method_name in READ_ONLY_METHODS or (is_write and self._write_enabled)):
            raise PermissionError(f"Garmin method not allowed (whitelist): {method_name}")
        attempt = 0
        while True:
            self._check_breaker()
            await self._wait_shared_backoff()
            self._check_breaker()
            client = await self.ensure_logged_in()
            try:
                async with self._semaphore:
                    if is_write:
                        return await asyncio.to_thread(
                            _invoke_write, getattr(client, method_name), *args
                        )
                    return await asyncio.to_thread(getattr(client, method_name), *args, **kwargs)
            except GarminConnectTooManyRequestsError:
                if attempt >= self._max_retries:
                    self._trip(GarminRateLimitError, self._rate_limit_cooldown_s)
                    raise GarminRateLimitError() from None
                delay = self._backoff_base_s * 2**attempt
                delay += random.uniform(0, delay * 0.25)  # noqa: S311 - jitter, not security
                attempt += 1
                # Shared: every queued call waits, not only this one.
                self._backoff_until = max(self._backoff_until, self._clock() + delay)
                logger.info("Garmin 429 on %s, retry %d in %.1fs", method_name, attempt, delay)
            except GarminConnectAuthenticationError:
                self._client = None  # force a fresh login on the next call
                self._trip(_relogin_error, self._auth_cooldown_s)
                raise GarminAuthError(RELOGIN_MESSAGE) from None
            except GarminConnectNotFoundError:
                raise GarminNotFoundError() from None
            except GarminMCPError:
                raise
            except Exception as exc:  # incl. GarminConnectConnectionError
                logger.warning("Garmin call %s failed: %s", method_name, type(exc).__name__)
                raise (GarminWriteError() if is_write else GarminUnavailableError()) from None

    async def _write(self, method_name: str, *args: Any) -> Any:
        async with self._write_lock:
            now = self._clock()
            while self._write_times and now - self._write_times[0] >= 3600:
                self._write_times.popleft()
            if len(self._write_times) >= self._max_writes_per_hour:
                raise GarminRateLimitError(
                    f"Write limit of this server reached ({self._max_writes_per_hour} per hour). "
                    "Please try again later."
                )
            if self._write_times:
                delay = self._write_times[-1] + self._write_interval_s - now
                if delay > 0:
                    await asyncio.sleep(delay)
            self._write_times.append(self._clock())
            return await self._call(method_name, *args)

    # -- protocol methods --------------------------------------------------------

    async def get_activities_by_date(
        self, startdate: str, enddate: str, activitytype: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._call("get_activities_by_date", startdate, enddate, activitytype)

    async def get_activity(self, activity_id: int) -> dict[str, Any]:
        return await self._call("get_activity", str(activity_id))

    async def get_activity_splits(self, activity_id: int) -> dict[str, Any]:
        return await self._call("get_activity_splits", str(activity_id))

    async def get_activity_hr_in_timezones(self, activity_id: int) -> list[dict[str, Any]]:
        return await self._call("get_activity_hr_in_timezones", str(activity_id))

    async def get_activity_weather(self, activity_id: int) -> dict[str, Any] | None:
        return await self._call("get_activity_weather", str(activity_id))

    async def get_activity_details(self, activity_id: int, maxchart: int = 2000) -> dict[str, Any]:
        return await self._call("get_activity_details", str(activity_id), maxchart=maxchart)

    async def get_user_summary(self, cdate: str) -> dict[str, Any]:
        return await self._call("get_user_summary", cdate)

    async def get_sleep_data(self, cdate: str) -> dict[str, Any]:
        return await self._call("get_sleep_data", cdate)

    async def get_hrv_data(self, cdate: str) -> dict[str, Any] | None:
        return await self._call("get_hrv_data", cdate)

    async def get_training_status(self, cdate: str) -> dict[str, Any]:
        return await self._call("get_training_status", cdate)

    async def get_training_readiness(self, cdate: str) -> list[dict[str, Any]]:
        return await self._call("get_training_readiness", cdate)

    async def get_race_predictions(self) -> dict[str, Any]:
        return await self._call("get_race_predictions")

    async def get_personal_record(self) -> list[dict[str, Any]]:
        return await self._call("get_personal_record")

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]:
        return await self._call("get_heart_rate_zones")

    async def get_user_profile(self) -> dict[str, Any]:
        return await self._call("get_user_profile")

    async def get_lactate_threshold(self) -> dict[str, Any]:
        return await self._call("get_lactate_threshold", latest=True)

    async def get_workouts(self) -> list[dict[str, Any]]:
        """The 100 most recently created workouts of the library (without their steps)."""
        return await self._call("get_workouts", 0, 100, order_by="CREATED_DATE", order_seq="DESC")

    async def get_workout_by_id(self, workout_id: int) -> dict[str, Any]:
        return await self._call("get_workout_by_id", workout_id)

    async def get_scheduled_workouts(self, year: int, month: int) -> dict[str, Any]:
        return await self._call("get_scheduled_workouts", year, month)

    # -- writes (only with write_enabled) -----------------------------------------

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._write("upload_workout", payload)

    async def schedule_workout(self, workout_id: int, cdate: str) -> dict[str, Any]:
        return await self._write("schedule_workout", workout_id, cdate)

    async def delete_workout(self, workout_id: int) -> None:
        await self._write("delete_workout", workout_id)
