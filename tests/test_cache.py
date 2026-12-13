from __future__ import annotations

import asyncio
import os
import stat
from datetime import date
from pathlib import Path

import pytest

from garmin_mcp.cache import (
    TTL_HISTORIC,
    TTL_PROFILE,
    TTL_RECENT,
    TTL_STATUS,
    Cache,
    MemoryCache,
    SQLiteCache,
    make_key,
    ttl_for_activity,
    ttl_for_date,
)

TODAY = date(2026, 12, 13)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(params=["memory", "sqlite"])
def clock_cache(request, tmp_path):
    clock = Clock()
    if request.param == "memory":
        cache = MemoryCache(clock=clock)
    else:
        cache = SQLiteCache(tmp_path / "sub" / "c.db", clock=clock)
    yield clock, cache
    asyncio.run(cache.close())


def test_constants():
    assert (TTL_RECENT, TTL_STATUS, TTL_PROFILE, TTL_HISTORIC) == (900, 1800, 86400, None)


def test_make_key_deterministic():
    assert make_key("m", a=1, b="x") == make_key("m", b="x", a=1)
    assert make_key("m", a=1) != make_key("m", a=2)
    assert make_key("m", a=1) != make_key("n", a=1)
    assert make_key("m", d=date(2026, 1, 2)) == make_key("m", d="2026-01-02")
    assert make_key("m", a=None) != make_key("m")
    assert make_key("m") == make_key("m")


def test_ttl_for_date():
    assert ttl_for_date(date(2026, 12, 11), TODAY) is None
    assert ttl_for_date("2026-12-11", TODAY) is None
    assert ttl_for_date("2020-01-01", TODAY) is None
    assert ttl_for_date(date(2026, 12, 12), TODAY) == TTL_RECENT
    assert ttl_for_date(TODAY, TODAY) == TTL_RECENT
    assert ttl_for_date(date(2027, 1, 1), TODAY) == TTL_RECENT
    assert ttl_for_date(None, TODAY) == TTL_RECENT
    assert ttl_for_date("garbage", TODAY) == TTL_RECENT


def test_ttl_for_activity():
    assert ttl_for_activity({"startTimeLocal": "2026-12-01 07:00:00"}, TODAY) is None
    old = {"summaryDTO": {"startTimeLocal": "2026-12-01T07:00:00.0"}}
    assert ttl_for_activity(old, TODAY) is None
    assert ttl_for_activity({"startTimeLocal": "2026-12-13 07:00:00"}, TODAY) == TTL_RECENT
    recent = {"summaryDTO": {"startTimeLocal": "2026-12-12T07:00:00.0"}}
    assert ttl_for_activity(recent, TODAY) == TTL_RECENT
    bads = (None, [], "x", {}, {"startTimeLocal": "nope"}, {"summaryDTO": None})
    for bad in (*bads, {"startTimeLocal": 5}):
        assert ttl_for_activity(bad, TODAY) == TTL_RECENT


def test_protocol():
    assert isinstance(MemoryCache(), Cache)


async def test_get_set_roundtrip(clock_cache):
    _, cache = clock_cache
    assert await cache.get("k") is None
    await cache.set("k", {"a": [1, 2, None]}, None)
    assert await cache.get("k") == {"a": [1, 2, None]}
    await cache.set("k", "new", 10)
    assert await cache.get("k") == "new"


async def test_expiry(clock_cache):
    clock, cache = clock_cache
    await cache.set("k", 1, 10)
    await cache.set("forever", 2, None)
    clock.now += 9
    assert await cache.get("k") == 1
    clock.now += 2
    assert await cache.get("k") is None
    clock.now += 10**9
    assert await cache.get("forever") == 2


async def test_get_or_fetch_caches_and_expires(clock_cache):
    clock, cache = clock_cache
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return {"n": calls}

    assert await cache.get_or_fetch("k", 10, fetch) == {"n": 1}
    assert await cache.get_or_fetch("k", 10, fetch) == {"n": 1}
    clock.now += 11
    assert await cache.get_or_fetch("k", 10, fetch) == {"n": 2}


async def test_none_is_cached(clock_cache):
    _, cache = clock_cache
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return None

    assert await cache.get_or_fetch("k", None, fetch) is None
    assert await cache.get_or_fetch("k", None, fetch) is None
    assert calls == 1


async def test_callable_ttl(clock_cache):
    clock, cache = clock_cache
    seen = []

    def ttl(value):
        seen.append(value)
        return 5

    async def fetch():
        return {"v": 1}

    await cache.get_or_fetch("k", ttl, fetch)
    assert seen == [{"v": 1}]
    clock.now += 6
    assert await cache.get("k") is None


async def test_exception_not_cached(clock_cache):
    _, cache = clock_cache
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return "ok"

    with pytest.raises(RuntimeError):
        await cache.get_or_fetch("k", None, fetch)
    assert await cache.get_or_fetch("k", None, fetch) == "ok"
    assert calls == 2


async def test_single_flight(clock_cache):
    _, cache = clock_cache
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return calls

    results = await asyncio.gather(*(cache.get_or_fetch("k", 60, fetch) for _ in range(10)))
    assert results == [1] * 10
    assert calls == 1
    assert cache._locks == {}


async def test_different_keys_parallel(clock_cache):
    _, cache = clock_cache

    async def fetch_a():
        await asyncio.sleep(0.01)
        return "a"

    async def fetch_b():
        return "b"

    assert await asyncio.gather(
        cache.get_or_fetch("a", 1, fetch_a), cache.get_or_fetch("b", 1, fetch_b)
    ) == ["a", "b"]


async def test_single_flight_exception_propagates_to_waiters_who_retry(clock_cache):
    _, cache = clock_cache
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        raise ValueError("x")

    results = await asyncio.gather(
        *(cache.get_or_fetch("k", 1, fetch) for _ in range(2)), return_exceptions=True
    )
    assert all(isinstance(r, ValueError) for r in results)
    assert cache._locks == {}


async def test_sqlite_permissions_and_persistence(tmp_path: Path):
    path = tmp_path / "nested" / "dir" / "cache.db"
    c1 = SQLiteCache(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    await c1.set("k", {"x": 1}, None)
    await c1.close()
    c2 = SQLiteCache(path)
    assert await c2.get("k") == {"x": 1}
    await c2.close()


async def test_sqlite_purges_expired_on_init(tmp_path: Path):
    clock = Clock()
    path = tmp_path / "c.db"
    c1 = SQLiteCache(path, clock=clock)
    await c1.set("old", 1, 10)
    await c1.set("keep", 2, None)
    await c1.close()
    clock.now += 100
    c2 = SQLiteCache(path, clock=clock)
    assert c2._conn is not None
    rows = c2._conn.execute("SELECT key FROM cache").fetchall()
    assert rows == [("keep",)]
    await c2.close()


async def test_sqlite_existing_file_mode_tightened(tmp_path: Path):
    path = tmp_path / "c.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    c = SQLiteCache(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    await c.close()
