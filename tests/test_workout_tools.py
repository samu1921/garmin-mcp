"""Workout tools over an in-memory FastMCP client with FakeGarminSource."""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import date, timedelta
from typing import Any

import pytest
from fastmcp import Client

from garmin_mcp.cache import MemoryCache
from garmin_mcp.config import Settings
from garmin_mcp.errors import GarminWriteError
from garmin_mcp.garmin.fake import FakeGarminSource
from garmin_mcp.tools import build_mcp

TODAY = date(2026, 12, 14)  # a Monday; the owner's workout 1001 is planned today
WRITE_TOOLS = {"create_running_workout", "schedule_workout", "delete_workout"}
OWNER_ID = 1001

STEPS = [
    {"type": "warmup", "duration_min": 12, "hr": [125, 140]},
    {
        "type": "repeat",
        "times": 3,
        "steps": [
            {"type": "interval", "duration_min": 8, "hr": [155, 168]},
            {"type": "recovery", "duration_min": 3, "hr_max": 140},
        ],
    },
    {"type": "cooldown", "duration_min": 10},
]


class SlowSource(FakeGarminSource):
    """Yields to the event loop in every workout call, so that races can happen."""

    async def get_workouts(self):
        await asyncio.sleep(0.001)
        return await super().get_workouts()

    async def get_workout_by_id(self, workout_id):
        await asyncio.sleep(0.001)
        return await super().get_workout_by_id(workout_id)

    async def get_scheduled_workouts(self, year, month):
        result = await super().get_scheduled_workouts(year, month)
        await asyncio.sleep(0.001)
        return result

    async def upload_workout(self, payload):
        await asyncio.sleep(0.001)
        return await super().upload_workout(payload)

    async def schedule_workout(self, workout_id, cdate):
        await asyncio.sleep(0.001)
        return await super().schedule_workout(workout_id, cdate)


def make_mcp(source: FakeGarminSource, *, write: bool = True):
    settings = Settings(mcp_bearer_token="0123456789abcdef" * 3, garmin_write_enabled=write)  # type: ignore[call-arg]
    return build_mcp(source, MemoryCache(), settings, today=lambda: TODAY)


@pytest.fixture
def source() -> SlowSource:
    return SlowSource(today=TODAY)


@pytest.fixture
def mcp(source):
    return make_mcp(source)


async def call(mcp, tool: str, /, **args: Any) -> dict[str, Any]:
    async with Client(mcp) as client:
        result = await client.call_tool(tool, args)
        return result.structured_content


async def call_error(mcp, tool: str, /, **args: Any) -> str:
    async with Client(mcp) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
        assert result.is_error
        return result.content[0].text


async def create(mcp, name: str = "Tempo", steps: list[Any] = STEPS) -> int:
    return (await call(mcp, "create_running_workout", name=name, steps=steps))["workout_id"]


def state(source: FakeGarminSource) -> tuple[Any, Any]:
    return copy.deepcopy(source._workouts), dict(source._schedules)


def day(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


@pytest.mark.parametrize("write", [False, True])
async def test_write_tools_registered_only_with_flag(source, write: bool) -> None:
    async with Client(make_mcp(source, write=write)) as client:
        tools = {t.name: t for t in await client.list_tools()}
    assert "list_planned_workouts" in tools
    assert WRITE_TOOLS & set(tools) == (WRITE_TOOLS if write else set())
    if write:
        for name in WRITE_TOOLS:
            assert tools[name].annotations.read_only_hint is False
        assert tools["delete_workout"].annotations.destructive_hint is True


async def test_write_flag_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("GARMIN_WRITE_ENABLED", raising=False)
    settings = Settings(mcp_bearer_token="0123456789abcdef" * 3, _env_file=None)  # type: ignore[call-arg]
    assert settings.garmin_write_enabled is False


async def test_round_trip(mcp, source) -> None:
    workout_id = await create(mcp)
    scheduled = await call(mcp, "schedule_workout", workout_id=workout_id, date=day(1))
    assert scheduled["already_scheduled"] is False and scheduled["name"] == "[Claude] Tempo"
    listed = await call(mcp, "list_planned_workouts")
    assert [(w["date"], w["name"], w["created_by_claude"]) for w in listed["workouts"]] == [
        (day(0), "Own Intervals", False),
        (day(1), "[Claude] Tempo", True),
    ]
    assert listed["workouts"][1]["workout_id"] == workout_id
    assert listed["workouts"][1]["schedule_id"] == scheduled["schedule_id"]
    assert (await call(mcp, "delete_workout", workout_id=workout_id))["deleted"] is True
    listed = await call(mcp, "list_planned_workouts")
    assert [w["name"] for w in listed["workouts"]] == ["Own Intervals"]
    assert set(source._workouts) == {OWNER_ID}


async def test_dry_run_changes_nothing(mcp, source) -> None:
    before = state(source)
    out = await call(mcp, "create_running_workout", name="Tempo", steps=STEPS, dry_run=True)
    assert out["dry_run"] is True and out["payload"]["workoutName"] == "[Claude] Tempo"
    assert out["summary"]["estimated_duration"]
    assert state(source) == before
    workout_id = await create(mcp)
    before = state(source)
    out = await call(mcp, "schedule_workout", workout_id=workout_id, date=day(1), dry_run=True)
    assert out["dry_run"] is True and out["payload"] == {"date": day(1)}
    assert state(source) == before
    out = await call(mcp, "delete_workout", workout_id=workout_id, dry_run=True)
    assert out["dry_run"] is True and out["summary"]["name"] == "[Claude] Tempo"
    assert state(source) == before


@pytest.mark.parametrize("dry_run", [False, True])
async def test_foreign_workout_untouchable(mcp, source, dry_run: bool) -> None:
    before = state(source)
    msg = await call_error(
        mcp, "schedule_workout", workout_id=OWNER_ID, date=day(1), dry_run=dry_run
    )
    assert "not created by Claude" in msg
    msg = await call_error(mcp, "delete_workout", workout_id=OWNER_ID, dry_run=dry_run)
    assert "not created by Claude" in msg
    assert state(source) == before
    assert OWNER_ID in source._workouts


async def test_unknown_workout_and_bad_date(mcp, source) -> None:
    await call_error(mcp, "delete_workout", workout_id=4242)
    workout_id = await create(mcp)
    before = state(source)
    for bad in (day(-1), day(15), "tomorrow"):
        await call_error(mcp, "schedule_workout", workout_id=workout_id, date=bad)
    assert state(source) == before


async def test_weekly_limit(mcp, source) -> None:
    # The owner's workouts do not count towards the limit.
    for offset in (1, 2, 3, 4):
        await source.schedule_workout(OWNER_ID, day(offset))
    ids = [await create(mcp, name=f"Run {i}") for i in range(5)]
    for offset, workout_id in enumerate(ids[:4]):
        await call(mcp, "schedule_workout", workout_id=workout_id, date=day(offset))
    before = state(source)
    for dry_run in (False, True):
        msg = await call_error(
            mcp, "schedule_workout", workout_id=ids[4], date=day(6), dry_run=dry_run
        )
        assert "maximum 4" in msg
    assert state(source) == before
    out = await call(mcp, "schedule_workout", workout_id=ids[4], date=day(7))
    assert out["already_scheduled"] is False


async def test_weekly_limit_across_month_and_year_boundary(source) -> None:
    today = date(2026, 12, 28)  # week 28.12. - 3.1.
    src = SlowSource(today=today)
    settings = Settings(mcp_bearer_token="0123456789abcdef" * 3, garmin_write_enabled=True)  # type: ignore[call-arg]
    mcp = build_mcp(src, MemoryCache(), settings, today=lambda: today)
    ids = [await create(mcp, name=f"Run {i}") for i in range(5)]
    for workout_id, when in zip(
        ids, ["2026-12-29", "2026-12-31", "2027-01-01", "2027-01-02"], strict=False
    ):
        await call(mcp, "schedule_workout", workout_id=workout_id, date=when)
    msg = await call_error(mcp, "schedule_workout", workout_id=ids[4], date="2027-01-03")
    assert "maximum 4" in msg


async def test_same_name_same_date_is_not_scheduled_twice(mcp, source) -> None:
    workout_id = await create(mcp)
    first = await call(mcp, "schedule_workout", workout_id=workout_id, date=day(1))
    second = await call(mcp, "schedule_workout", workout_id=workout_id, date=day(1))
    assert second["already_scheduled"] is True
    assert second["schedule_id"] == first["schedule_id"]
    # Also for a different workout with the same name.
    other = await create(mcp, steps=[{"type": "interval", "duration_min": 30}])
    third = await call(mcp, "schedule_workout", workout_id=other, date=day(1))
    assert third["already_scheduled"] is True and third["workout_id"] == workout_id
    assert sum(d == day(1) for _, d in source._schedules.values()) == 1


async def test_create_is_idempotent_for_identical_steps(mcp, source) -> None:
    first = await call(mcp, "create_running_workout", name="Tempo", steps=STEPS)
    again = await call(mcp, "create_running_workout", name="[Claude] Tempo", steps=STEPS)
    assert first["already_existed"] is False and again["already_existed"] is True
    assert again["workout_id"] == first["workout_id"]
    changed = [{**STEPS[0], "duration_min": 14}, *STEPS[1:]]
    other = await call(mcp, "create_running_workout", name="Tempo", steps=changed)
    assert other["already_existed"] is False and other["workout_id"] != first["workout_id"]
    assert len(source._workouts) == 3


async def test_hr_too_high_uploads_nothing(mcp, source) -> None:
    before = state(source)
    steps = [{"type": "interval", "duration_min": 30, "hr": [160, 178]}]
    for dry_run in (False, True):
        msg = await call_error(
            mcp, "create_running_workout", name="Hard", steps=steps, dry_run=dry_run
        )
        assert "outside the allowed range" in msg
    assert state(source) == before


async def test_concurrent_schedules_respect_weekly_limit(mcp, source) -> None:
    ids = [await create(mcp, name=f"Run {i}") for i in range(7)]
    async with Client(mcp) as client:
        results = await asyncio.gather(
            *(
                client.call_tool(
                    "schedule_workout",
                    {"workout_id": workout_id, "date": day(offset)},
                    raise_on_error=False,
                )
                for offset, workout_id in enumerate(ids)
            )
        )
    assert sum(not r.is_error for r in results) == 4
    assert sum(w != OWNER_ID for w, _ in source._schedules.values()) == 4


async def test_concurrent_identical_requests_do_not_duplicate(mcp, source) -> None:
    async with Client(mcp) as client:
        created = await asyncio.gather(
            *(
                client.call_tool("create_running_workout", {"name": "Tempo", "steps": STEPS})
                for _ in range(4)
            )
        )
        ids = {r.structured_content["workout_id"] for r in created}
        assert len(ids) == 1
        await asyncio.gather(
            *(
                client.call_tool("schedule_workout", {"workout_id": min(ids), "date": day(1)})
                for _ in range(4)
            )
        )
    assert len(source._workouts) == 2 and len(source._schedules) == 2


def audit_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.audit"]


def assert_no_hr_values(lines: list[str]) -> None:
    text = "\n".join(lines)
    for secret in ("bpm", "125", "140", "155", "168", "targetValue"):
        assert secret not in text


async def test_audit_log_on_success(mcp, caplog) -> None:
    caplog.set_level(logging.INFO, logger="garmin_mcp.audit")
    workout_id = await create(mcp)
    await call(mcp, "schedule_workout", workout_id=workout_id, date=day(1))
    await call(mcp, "delete_workout", workout_id=workout_id)
    lines = audit_lines(caplog)
    assert [line.split()[1:3] for line in lines] == [
        [f"tool={tool}", "status=ok"]
        for tool in ("create_running_workout", "schedule_workout", "delete_workout")
    ]
    assert_no_hr_values(lines)


async def test_audit_log_on_failure(caplog) -> None:
    class Failing(FakeGarminSource):
        async def upload_workout(self, payload):
            raise GarminWriteError()

    caplog.set_level(logging.INFO, logger="garmin_mcp.audit")
    msg = await call_error(
        make_mcp(Failing(today=TODAY)), "create_running_workout", name="Tempo", steps=STEPS
    )
    assert "did not confirm the write" in msg
    lines = audit_lines(caplog)
    assert len(lines) == 1
    assert "tool=create_running_workout status=error error=GarminWriteError" in lines[0]
    assert_no_hr_values(lines)
