"""Pure unit tests of the workout schema, payload builder and guardrails."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from garmin_mcp import formatting as fmt
from garmin_mcp import workouts as wk
from garmin_mcp.errors import GarminUnavailableError, WorkoutRejectedError

FIXTURES = Path(__file__).parent / "fixtures"
REFERENCE = FIXTURES / "workout_reference.json"
TODAY = date(2026, 12, 14)
STEPS = TypeAdapter(list[wk.Step])

PLAN = [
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


def parse(steps: list[dict[str, Any]]) -> list[Any]:
    return STEPS.validate_python(steps)


def step(**kwargs: Any) -> list[Any]:
    return parse([{"type": "interval", "duration_min": 30, **kwargs}])


def load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def make_profile() -> dict[str, Any]:
    # zone floors 98/117/136/155/174, max 190, lactate threshold 172 -> limit 177
    return fmt.normalise_profile_and_zones(
        load("get_heart_rate_zones"), load("get_user_profile"), load("get_lactate_threshold")
    )


def flat_steps(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def walk(steps: list[dict[str, Any]]) -> None:
        for s in steps:
            out.append(s)
            walk(s.get("workoutSteps") or [])

    for segment in payload["workoutSegments"]:
        walk(segment["workoutSteps"])
    return out


# -- builder ----------------------------------------------------------------------------


def test_plan_example_payload() -> None:
    steps = parse(PLAN)
    floor = wk.check_workout(steps, make_profile())
    assert floor == 98
    payload = wk.build_payload("[Claude] Tempo 3x8", steps, floor)

    assert payload["workoutName"] == "[Claude] Tempo 3x8"
    assert payload["sportType"]["sportTypeId"] == 1
    assert payload["sportType"]["sportTypeKey"] == "running"
    assert payload["estimatedDurationInSecs"] == 55 * 60
    top = payload["workoutSegments"][0]["workoutSteps"]
    assert [s["type"] for s in top] == ["ExecutableStepDTO", "RepeatGroupDTO", "ExecutableStepDTO"]

    all_steps = flat_steps(payload)
    assert [s["stepOrder"] for s in all_steps] == [1, 2, 3, 4, 5]
    assert [(s["stepType"]["stepTypeId"], s["stepType"]["stepTypeKey"]) for s in all_steps] == [
        (1, "warmup"),
        (6, "repeat"),
        (3, "interval"),
        (4, "recovery"),
        (2, "cooldown"),
    ]
    warm, group, work, rest, cool = all_steps
    assert [
        (s["endCondition"]["conditionTypeId"], s["endCondition"]["conditionTypeKey"])
        for s in all_steps
    ] == [(2, "time"), (7, "iterations"), (2, "time"), (2, "time"), (2, "time")]
    assert [s["endConditionValue"] for s in all_steps] == [720, 3, 480, 180, 600]
    assert group["numberOfIterations"] == 3 and group["smartRepeat"] is False
    for s in (warm, work, rest):
        assert s["targetType"]["workoutTargetTypeId"] == 4
        assert s["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
        assert "zoneNumber" not in s
    assert (warm["targetValueOne"], warm["targetValueTwo"]) == (125, 140)
    assert (work["targetValueOne"], work["targetValueTwo"]) == (155, 168)
    assert (rest["targetValueOne"], rest["targetValueTwo"]) == (98, 140)
    assert cool["targetType"]["workoutTargetTypeId"] == 1
    assert cool["targetType"]["workoutTargetTypeKey"] == "no.target"
    assert "targetValueOne" not in cool


@pytest.mark.parametrize("pace", [["5:00", "5:20"], ["5:20", "5:00"]])
def test_distance_and_pace(pace: list[str]) -> None:
    payload = wk.build_payload("x", parse([{"type": "interval", "distance_km": 5, "pace": pace}]))
    s = flat_steps(payload)[0]
    assert (s["endCondition"]["conditionTypeId"], s["endCondition"]["conditionTypeKey"]) == (
        3,
        "distance",
    )
    assert s["endConditionValue"] == 5000
    assert s["targetType"]["workoutTargetTypeId"] == 6
    assert s["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert s["targetValueOne"] == pytest.approx(1000 / 300)  # faster first
    assert s["targetValueTwo"] == pytest.approx(1000 / 320)
    assert payload["estimatedDurationInSecs"] == 5 * 310


def test_hr_zone_and_no_target() -> None:
    payload = wk.build_payload("x", parse([{"type": "interval", "duration_min": 20, "hr_zone": 2}]))
    s = flat_steps(payload)[0]
    assert s["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert s["zoneNumber"] == 2 and "targetValueOne" not in s
    s = flat_steps(wk.build_payload("x", step()))[0]
    assert s["targetType"]["workoutTargetTypeKey"] == "no.target"


# -- schema -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "interval", "duration_min": 10, "distance_km": 2},
        {"type": "interval"},
        {"type": "interval", "duration_min": 10, "hr": [130, 140], "hr_zone": 2},
        {"type": "interval", "duration_min": 10, "hr_max": 140, "pace": ["5:00", "5:20"]},
        {
            "type": "repeat",
            "times": 2,
            "steps": [
                {"type": "repeat", "times": 2, "steps": [{"type": "rest", "duration_min": 1}]}
            ],
        },
        {"type": "interval", "duration_min": 10, "cadence": 170},
        {"type": "interval", "duration_min": 10, "hr": [140, 140]},
        {"type": "interval", "duration_min": 10, "hr": [150, 140]},
        {"type": "interval", "duration_min": 10, "pace": ["5:00", "5:00"]},
        {"type": "sprint", "duration_min": 10},
    ],
)
def test_schema_rejects(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        parse([bad])


# -- names ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["Tempo", "[Claude] Tempo", "[Claude]Tempo", "[Claude] [Claude] Tempo", "  Tempo  "],
)
def test_prefix_exactly_once(raw: str) -> None:
    assert wk.claude_name(raw) == "[Claude] Tempo"
    assert wk.is_claude_name(wk.claude_name(raw))


@pytest.mark.parametrize("raw", ["", "   ", "[Claude]", "[Claude] ", "x" * 61, "a\x00b"])
def test_bad_names(raw: str) -> None:
    with pytest.raises(WorkoutRejectedError):
        wk.claude_name(raw)


def test_name_length_boundary_and_foreign_names() -> None:
    assert wk.claude_name("x" * 60) == f"[Claude] {'x' * 60}"
    for name in (None, 1, "Own Intervals", "[Claude]x", "My [Claude] run"):
        assert not wk.is_claude_name(name)


# -- guardrails -------------------------------------------------------------------------


@pytest.mark.parametrize("minutes", [[15], [60, 60]])
def test_duration_at_boundary(minutes: list[float]) -> None:
    steps = parse([{"type": "interval", "duration_min": m} for m in minutes])
    assert wk.check_workout(steps, make_profile()) == 0
    assert wk.estimate_seconds(steps) == sum(minutes) * 60


@pytest.mark.parametrize("minutes", [[899 / 60], [60, 7201 / 60 - 60]])
def test_duration_beyond_boundary(minutes: list[float]) -> None:
    steps = parse([{"type": "interval", "duration_min": m} for m in minutes])
    with pytest.raises(WorkoutRejectedError, match="Total duration"):
        wk.check_workout(steps, make_profile())


def test_repeats_count_towards_duration_and_step_limit() -> None:
    group = {"type": "repeat", "times": 30, "steps": [{"type": "interval", "duration_min": 5}]}
    with pytest.raises(WorkoutRejectedError, match="Total duration"):
        wk.check_workout(parse([group]), make_profile())
    with pytest.raises(WorkoutRejectedError, match="at most 50 steps"):
        wk.check_workout(parse([{"type": "interval", "duration_min": 1}] * 51), make_profile())


@pytest.mark.parametrize(
    "target",
    [
        {"hr": [98, 177]},  # zone 1 floor up to LT + 5
        {"hr_max": 177},
        {"hr_max": 99},
        {"hr_zone": 1},
        {"hr_zone": 4},
    ],
)
def test_hr_targets_allowed(target: dict[str, Any]) -> None:
    assert wk.check_workout(step(**target), make_profile()) == 98


@pytest.mark.parametrize(
    "target",
    [
        {"hr": [98, 178]},  # LT + 6
        {"hr": [97, 140]},  # below zone 1 floor
        {"hr_max": 178},
        {"hr_max": 98},
        {"hr_max": 97},
        {"hr_zone": 5},  # 174-190, top above the limit
    ],
)
def test_hr_targets_refused(target: dict[str, Any]) -> None:
    with pytest.raises(WorkoutRejectedError):
        wk.check_workout(step(**target), make_profile())


def test_hr_target_inside_repeat_is_checked() -> None:
    steps = parse(
        [
            {
                "type": "repeat",
                "times": 3,
                "steps": [{"type": "interval", "duration_min": 8, "hr": [160, 185]}],
            }
        ]
    )
    with pytest.raises(WorkoutRejectedError):
        wk.check_workout(steps, make_profile())


def test_max_hr_below_threshold_margin_is_the_limit() -> None:
    profile = make_profile() | {"max_hr": 175}
    wk.check_workout(step(hr=[150, 175]), profile)
    with pytest.raises(WorkoutRejectedError):
        wk.check_workout(step(hr=[150, 176]), profile)


@pytest.mark.parametrize("missing", ["zones", "threshold"])
def test_missing_profile_data(missing: str) -> None:
    profile = make_profile()
    if missing == "zones":
        profile["hr_zones"]["zones"] = []
    else:
        profile["lactate_threshold"]["hr"] = None
    for target in ({"hr": [130, 140]}, {"hr_max": 140}, {"hr_zone": 2}):
        with pytest.raises(WorkoutRejectedError, match="cannot be checked"):
            wk.check_workout(step(**target), profile)
    assert wk.check_workout(step(), profile) == 0
    assert wk.check_workout(step(pace=["5:00", "5:20"]), profile) == 0


@pytest.mark.parametrize("offset", [0, 14])
def test_schedule_date_allowed(offset: int) -> None:
    wk.check_schedule_date(TODAY + timedelta(days=offset), TODAY)


@pytest.mark.parametrize("offset", [-1, 15])
def test_schedule_date_refused(offset: int) -> None:
    with pytest.raises(WorkoutRejectedError):
        wk.check_schedule_date(TODAY + timedelta(days=offset), TODAY)


# -- calendar ---------------------------------------------------------------------------


def test_months_between_across_year() -> None:
    assert wk.months_between(date(2026, 11, 30), date(2027, 2, 1)) == [
        (2026, 11),
        (2026, 12),
        (2027, 1),
        (2027, 2),
    ]
    assert wk.months_between(date(2026, 12, 1), date(2026, 12, 31)) == [(2026, 12)]
    assert wk.week_bounds(date(2027, 1, 1)) == (date(2026, 12, 28), date(2027, 1, 3))


def item(item_id: int, day: str, title: str, kind: str = "workout") -> dict[str, Any]:
    return {
        "id": item_id,
        "itemType": kind,
        "workoutId": item_id + 100,
        "title": title,
        "date": day,
    }


def test_planned_workouts_dedupes_sorts_filters() -> None:
    december = {
        "calendarItems": [
            item(3, "2026-12-20", "[Claude] B"),
            item(2, "2026-12-15", "Own"),
            item(1, "2026-12-20", "[Claude] A"),
            item(4, "2026-12-13", "before range"),
            item(5, "2026-12-21", "after range"),
            item(6, "2026-12-16", "a run", kind="activity"),
        ]
    }
    again = {"calendarItems": [item(1, "2026-12-20", "[Claude] A")]}
    out = wk.planned_workouts([december, again], date(2026, 12, 14), date(2026, 12, 20))
    assert [(w["date"], w["name"], w["created_by_claude"]) for w in out] == [
        ("2026-12-15", "Own", False),
        ("2026-12-20", "[Claude] A", True),
        ("2026-12-20", "[Claude] B", True),
    ]
    assert out[1]["schedule_id"] == 1 and out[1]["workout_id"] == 101


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        {},
        {"calendarItems": None},
        {"calendarItems": [{"itemType": "workout", "id": 1, "date": "2026-12-15"}]},
        {"calendarItems": [{"itemType": "workout", "id": 1, "title": "x"}]},
        {"calendarItems": [{"itemType": "workout", "title": "x", "date": "2026-12-15"}]},
    ],
)
def test_planned_workouts_unknown_format_raises(raw: Any) -> None:
    with pytest.raises(GarminUnavailableError):
        wk.planned_workouts([raw], date(2026, 12, 14), date(2026, 12, 20))


# -- structure --------------------------------------------------------------------------


def test_structure_ignores_garmin_extras() -> None:
    steps = parse(
        [
            *PLAN,
            {"type": "interval", "distance_km": 1, "pace": ["4:30", "4:50"]},
            {"type": "interval", "duration_min": 5, "hr_zone": 2},
        ]
    )
    own = wk.build_payload("[Claude] x", steps, 98)
    garmin = json.loads(json.dumps(own))
    garmin.update(workoutId=1, ownerId=2)
    for s in flat_steps(garmin):
        s.update(stepId=99, childStepId=None, description=None)
        s.setdefault("zoneNumber", None)
        for key in ("targetValueOne", "targetValueTwo"):
            if s.get(key) is not None:
                s[key] += 0.000001
        target = s.get("targetType", {}).get("workoutTargetTypeKey")
        if target == "no.target":
            s.update(targetValueOne=None, targetValueTwo=None)
        if s.get("zoneNumber"):
            s.update(targetValueOne=0.0, targetValueTwo=0.0)
    assert wk.structure(garmin) == wk.structure(own)


@pytest.mark.parametrize(
    "change",
    [{"hr": [126, 140]}, {"duration_min": 13}, {"hr": None}, {"type": "interval"}],
)
def test_structure_detects_differences(change: dict[str, Any]) -> None:
    changed = [{**PLAN[0], **change}, *PLAN[1:]]
    assert wk.structure(wk.build_payload("x", parse(changed), 98)) != wk.structure(
        wk.build_payload("x", parse(PLAN), 98)
    )


# -- contract with a real Garmin workout ------------------------------------------------


def to_schema(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert the steps of a Garmin workout back into our input schema."""

    def pace(speed: float) -> str:
        minutes, seconds = divmod(round(1000 / speed), 60)
        return f"{minutes}:{seconds:02d}"

    def one(s: dict[str, Any]) -> dict[str, Any]:
        kind = s["stepType"]["stepTypeKey"]
        if kind == "repeat":
            return {
                "type": kind,
                "times": int(s["numberOfIterations"]),
                "steps": [one(c) for c in s["workoutSteps"]],
            }
        out: dict[str, Any] = {"type": kind}
        end = s["endCondition"]["conditionTypeKey"]
        if end == "time":
            out["duration_min"] = s["endConditionValue"] / 60
        elif end == "distance":
            out["distance_km"] = s["endConditionValue"] / 1000
        else:
            raise AssertionError(f"end condition {end!r} is not supported by the input schema")
        target = (s.get("targetType") or {}).get("workoutTargetTypeKey", "no.target")
        if target == "heart.rate.zone":
            if s.get("zoneNumber"):
                out["hr_zone"] = s["zoneNumber"]
            else:
                out["hr"] = sorted(round(s[k]) for k in ("targetValueOne", "targetValueTwo"))
        elif target == "pace.zone":
            out["pace"] = [pace(s["targetValueOne"]), pace(s["targetValueTwo"])]
        else:
            assert target == "no.target", f"target {target!r} is not supported"
        return out

    return [one(s) for seg in payload["workoutSegments"] for s in seg["workoutSteps"]]


def type_pairs(payload: dict[str, Any]) -> list[tuple[Any, ...]]:
    out = []
    for s in flat_steps(payload):
        pairs: list[Any] = [
            (s["stepType"]["stepTypeId"], s["stepType"]["stepTypeKey"]),
            (s["endCondition"]["conditionTypeId"], s["endCondition"]["conditionTypeKey"]),
        ]
        if s["stepType"]["stepTypeKey"] != "repeat":
            target = s.get("targetType") or {
                "workoutTargetTypeId": 1,
                "workoutTargetTypeKey": "no.target",
            }
            pairs.append((target["workoutTargetTypeId"], target["workoutTargetTypeKey"]))
        out.append(tuple(pairs))
    return out


def assert_matches_reference(reference: dict[str, Any]) -> None:
    steps = parse(to_schema(reference))
    own = wk.build_payload(
        "[Claude] Reference", steps, make_profile()["hr_zones"]["zones"][0]["from_bpm"]
    )
    assert wk.structure(own) == wk.structure(reference)
    assert type_pairs(own) == type_pairs(reference)


def test_reference_helper_round_trip(tmp_path: Path) -> None:
    """Checks the helper only, with our own payload (not real Garmin data)."""
    steps = parse(
        [
            *PLAN,
            {"type": "interval", "distance_km": 1, "pace": ["4:30", "4:50"]},
            {"type": "rest", "duration_min": 2, "hr_zone": 2},
        ]
    )
    path = tmp_path / "own_payload.json"
    path.write_text(json.dumps(wk.build_payload("x", steps, 98)), encoding="utf-8")
    assert_matches_reference(json.loads(path.read_text(encoding="utf-8")))


def test_payload_matches_real_garmin_reference() -> None:
    if not REFERENCE.is_file():
        pytest.skip(
            "tests/fixtures/workout_reference.json is missing: it must be captured from a real "
            "workout with scripts/capture_workout.py"
        )
    assert_matches_reference(json.loads(REFERENCE.read_text(encoding="utf-8")))


def test_matches_real_pace_workout() -> None:
    """Workout created in Garmin Connect: 1 km without target, then 1 km at 5:30-6:00."""
    real = load("workout_reference_pace")["workoutSegments"][0]["workoutSteps"]
    own = flat_steps(
        wk.build_payload(
            "x",
            parse(
                [
                    {"type": "warmup", "distance_km": 1},
                    {"type": "interval", "distance_km": 1},
                    {"type": "interval", "distance_km": 1, "pace": ["5:30", "6:00"]},
                    {"type": "cooldown", "distance_km": 1},
                ]
            ),
        )
    )
    for mine, theirs in zip(own, real, strict=True):
        assert mine["stepType"] == theirs["stepType"]
        assert mine["targetType"] == theirs["targetType"]
    for i in (1, 2):
        theirs = {k: v for k, v in real[i].items() if v is not None}
        assert own[i].keys() == theirs.keys()
        for key, value in theirs.items():
            # Garmin rounds speeds to single precision.
            assert own[i][key] == (pytest.approx(value) if isinstance(value, float) else value)
