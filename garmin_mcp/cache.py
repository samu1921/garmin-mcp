"""Async key/value caches (SQLite + in-memory) and TTL policy helpers.

Values are JSON-serialised. Values are never logged (health data).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

TTL = float | None  # seconds; None = never expires
TtlSpec = TTL | Callable[[Any], TTL]  # callable receives the fetched value

TTL_RECENT: float = 900
TTL_STATUS: float = 1800
TTL_PROFILE: float = 86400
TTL_HISTORIC: TTL = None

_MISS = object()


@runtime_checkable
class Cache(Protocol):
    async def get(self, key: str) -> Any | None: ...

    async def set(self, key: str, value: Any, ttl: TTL) -> None: ...

    async def get_or_fetch(
        self, key: str, ttl: TtlSpec, fetch_fn: Callable[[], Awaitable[Any]]
    ) -> Any: ...

    async def close(self) -> None: ...


def make_key(method: str, **params: Any) -> str:
    """Deterministic cache key: method + JSON of params with sorted keys."""
    return f"{method}:{json.dumps(params, sort_keys=True, default=str, separators=(',', ':'))}"


def _to_date(day: date | str | None) -> date | None:
    if day is None:
        return None
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, date):
        return day
    try:
        return date.fromisoformat(str(day)[:10])
    except ValueError:
        return None


def ttl_for_date(day: date | str | None, today: date) -> TTL:
    """Days up to today-2 never change; yesterday/today/future/unknown are 'recent'."""
    d = _to_date(day)
    if d is None:
        return TTL_RECENT
    if d <= today - timedelta(days=2):
        return TTL_HISTORIC
    return TTL_RECENT


def ttl_for_activity(raw: Any, today: date) -> TTL:
    if not isinstance(raw, dict):
        return TTL_RECENT
    start = raw.get("startTimeLocal")
    if not start:
        summary = raw.get("summaryDTO")
        start = summary.get("startTimeLocal") if isinstance(summary, dict) else None
    if not isinstance(start, str):
        return TTL_RECENT
    try:
        day = date.fromisoformat(start[:10])
    except ValueError:
        return TTL_RECENT
    return ttl_for_date(day, today)


class _BaseCache:
    """Shared single-flight get_or_fetch logic. Subclasses implement _read/_write."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def _read(self, key: str) -> Any:  # returns _MISS on miss
        raise NotImplementedError

    async def _write(self, key: str, value: Any, ttl: TTL) -> None:
        raise NotImplementedError

    async def get(self, key: str) -> Any | None:
        value = await self._read(key)
        return None if value is _MISS else value

    async def set(self, key: str, value: Any, ttl: TTL) -> None:
        await self._write(key, value, ttl)

    async def get_or_fetch(
        self, key: str, ttl: TtlSpec, fetch_fn: Callable[[], Awaitable[Any]]
    ) -> Any:
        value = await self._read(key)
        if value is not _MISS:
            return value
        lock, users = self._locks.get(key, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                value = await self._read(key)  # another caller may have filled it
                if value is not _MISS:
                    return value
                value = await fetch_fn()
                resolved = ttl(value) if callable(ttl) else ttl
                await self._write(key, value, resolved)
                return value
        finally:
            lock_, users_ = self._locks[key]
            if users_ <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock_, users_ - 1)

    def _expiry(self, ttl: TTL) -> float | None:
        return None if ttl is None else self._clock() + ttl

    async def close(self) -> None:
        return None


class MemoryCache(_BaseCache):
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        super().__init__(clock)
        # key -> (json string, expires_at)
        self._data: dict[str, tuple[str, float | None]] = {}

    async def _read(self, key: str) -> Any:
        item = self._data.get(key)
        if item is None:
            return _MISS
        raw, expires_at = item
        if expires_at is not None and expires_at <= self._clock():
            self._data.pop(key, None)
            return _MISS
        return json.loads(raw)

    async def _write(self, key: str, value: Any, ttl: TTL) -> None:
        self._data[key] = (json.dumps(value, default=str), self._expiry(ttl))


class SQLiteCache(_BaseCache):
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        super().__init__(clock)
        self._path = Path(path)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Create the file with restrictive permissions before sqlite touches it.
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(self._path, 0o600)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self._path, check_same_thread=False, isolation_level=None
        )
        with contextlib.suppress(sqlite3.DatabaseError):
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL, expires_at REAL NULL)"
        )
        self._purge_expired()
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.chmod(f"{self._path}{suffix}", 0o600)

    def _purge_expired(self) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.execute(
                "DELETE FROM cache WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (self._clock(),),
            )

    def _read_sync(self, key: str) -> Any:
        if self._conn is None:
            return _MISS
        with self._lock:
            row = self._conn.execute(
                "SELECT value, expires_at FROM cache WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return _MISS
            raw, expires_at = row
            if expires_at is not None and expires_at <= self._clock():
                self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                return _MISS
        return json.loads(raw)

    def _write_sync(self, key: str, raw: str, expires_at: float | None) -> None:
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO cache(key, value, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "expires_at=excluded.expires_at",
                (key, raw, expires_at),
            )

    async def _read(self, key: str) -> Any:
        return await asyncio.to_thread(self._read_sync, key)

    async def _write(self, key: str, value: Any, ttl: TTL) -> None:
        raw = json.dumps(value, default=str)
        await asyncio.to_thread(self._write_sync, key, raw, self._expiry(ttl))

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None

        await asyncio.to_thread(_close)
