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
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from garmin_mcp.errors import (
    GarminAuthError,
    GarminMCPError,
    GarminNotFoundError,
    GarminRateLimitError,
    GarminUnavailableError,
)
from garmin_mcp.garmin.auth import RELOGIN_MESSAGE, check_token_store

# The only garminconnect.Garmin methods the server is ever allowed to invoke.
# All of them are read-only GET endpoints. Anything else (upload/add/set/delete/...)
# must never be called. LiveGarminSource enforces this list at call time.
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
    }
)


@runtime_checkable
class GarminSource(Protocol):
    """Async read-only facade over Garmin Connect. Returns raw Garmin JSON."""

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


# ---------------------------------------------------------------------------
# Live implementation
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def _relogin_error() -> GarminAuthError:
    return GarminAuthError(RELOGIN_MESSAGE)


class LiveGarminSource:
    """``GarminSource`` backed by ``garminconnect.Garmin`` using stored tokens only.

    Authentication: ``Garmin()`` is created without e-mail/password and ``login(tokenstore=
    <token_dir>)`` loads ``<token_dir>/garmin_tokens.json`` (garminconnect 0.3.22). The
    library refreshes the DI access token shortly before expiry (on login and on 401) and
    writes the refreshed tokens back to the same file itself (``_persist_tokens``), so the
    token directory must be writable. No password ever exists on the server; when the
    refresh token is dead every call raises ``GarminAuthError`` and the next call retries
    the login (e.g. after a new token file was copied to the server).

    Only methods listed in ``READ_ONLY_METHODS`` can be dispatched. Library calls are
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
        if method_name not in READ_ONLY_METHODS:
            raise PermissionError(f"Garmin method not allowed (read-only whitelist): {method_name}")
        attempt = 0
        while True:
            self._check_breaker()
            await self._wait_shared_backoff()
            self._check_breaker()
            client = await self.ensure_logged_in()
            try:
                async with self._semaphore:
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
                raise GarminUnavailableError() from None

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
