"""Running workouts: input schema, Garmin payload builder and guardrail checks (no I/O).

The caller-facing schema is deliberately small; ``build_payload`` translates it into the JSON of
Garmin's workout-service. Type ids come from ``garminconnect.workout``. See docs/workouts.md.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from garminconnect.workout import ConditionType, SportType, StepType, TargetType
from pydantic import BaseModel, ConfigDict, Field, model_validator

from garmin_mcp.analytics import format_duration, format_pace, week_start
from garmin_mcp.errors import GarminUnavailableError, WorkoutRejectedError

PREFIX = "[Claude]"
MAX_NAME_LENGTH = 60
MIN_TOTAL_S = 15 * 60
MAX_TOTAL_S = 120 * 60
MAX_DAYS_AHEAD = 14
MAX_PER_WEEK = 4
MAX_STEPS = 50
LT_MARGIN_BPM = 5
# Used to estimate the duration of distance steps that have no pace target.
DEFAULT_PACE_S_PER_KM = 390.0
FASTEST_PACE_S = 150
SLOWEST_PACE_S = 900

# ---------------------------------------------------------------------------
# input schema
# ---------------------------------------------------------------------------

Pace = Annotated[str, Field(pattern=r"^\d{1,2}:[0-5]\d$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class WorkoutStep(_Strict):
    """One step: exactly one of duration_min/distance_km and at most one target."""

    type: Literal["warmup", "interval", "recovery", "rest", "cooldown"] = Field(
        description="Use 'interval' for every main running block, including steady easy runs."
    )
    duration_min: float | None = Field(default=None, ge=0.25, le=120, description="Minutes.")
    distance_km: float | None = Field(default=None, ge=0.05, le=30, description="Kilometres.")
    hr: list[int] | None = Field(
        default=None, min_length=2, max_length=2, description="Heart-rate range [low, high] in bpm."
    )
    hr_max: int | None = Field(
        default=None, description="Upper heart-rate limit in bpm (lower limit: zone 1 floor)."
    )
    hr_zone: int | None = Field(default=None, ge=1, le=5, description="Garmin heart-rate zone.")
    pace: list[Pace] | None = Field(
        default=None, min_length=2, max_length=2, description="Pace range in min/km, 'm:ss'."
    )

    @model_validator(mode="after")
    def _check(self) -> WorkoutStep:
        if (self.duration_min is None) == (self.distance_km is None):
            raise ValueError("give exactly one of duration_min or distance_km")
        targets = (self.hr, self.hr_max, self.hr_zone, self.pace)
        if sum(t is not None for t in targets) > 1:
            raise ValueError("give at most one of hr, hr_max, hr_zone or pace")
        if self.hr is not None and self.hr[0] >= self.hr[1]:
            raise ValueError("hr must be [low, high] with low < high")
        if self.pace is not None:
            fast, slow = self.pace_s()
            if fast == slow or fast < FASTEST_PACE_S or slow > SLOWEST_PACE_S:
                raise ValueError("pace must be a range of two different paces, 2:30 to 15:00")
        return self

    def pace_s(self) -> tuple[int, int]:
        """(faster, slower) in seconds per km."""
        assert self.pace is not None
        values = sorted(int(p.split(":")[0]) * 60 + int(p.split(":")[1]) for p in self.pace)
        return values[0], values[1]


class RepeatStep(_Strict):
    """Repeat group; groups cannot be nested."""

    type: Literal["repeat"]
    times: int = Field(ge=2, le=30)
    steps: list[WorkoutStep] = Field(min_length=1, max_length=10)


Step = Annotated[WorkoutStep | RepeatStep, Field(discriminator="type")]


def _flat(steps: Iterable[WorkoutStep | RepeatStep]) -> list[WorkoutStep]:
    out: list[WorkoutStep] = []
    for step in steps:
        out.extend(step.steps if isinstance(step, RepeatStep) else [step])
    return out


# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------


def is_claude_name(name: Any) -> bool:
    return isinstance(name, str) and name.startswith(f"{PREFIX} ")


def claude_name(name: str) -> str:
    """Validate ``name`` and put the ``[Claude]`` prefix in front (exactly once)."""
    clean = " ".join(name.split())
    while clean.startswith(PREFIX):
        clean = clean[len(PREFIX) :].strip()
    if not clean or not clean.isprintable() or len(clean) > MAX_NAME_LENGTH:
        raise WorkoutRejectedError(
            f"name must be 1 to {MAX_NAME_LENGTH} printable characters (without the prefix)."
        )
    return f"{PREFIX} {clean}"


# ---------------------------------------------------------------------------
# guardrails
# ---------------------------------------------------------------------------


def _step_seconds(step: WorkoutStep) -> float:
    if step.duration_min is not None:
        return step.duration_min * 60
    assert step.distance_km is not None
    pace = sum(step.pace_s()) / 2 if step.pace is not None else DEFAULT_PACE_S_PER_KM
    return step.distance_km * pace


def estimate_seconds(steps: Iterable[WorkoutStep | RepeatStep]) -> int:
    total = 0.0
    for step in steps:
        if isinstance(step, RepeatStep):
            total += step.times * sum(_step_seconds(s) for s in step.steps)
        else:
            total += _step_seconds(step)
    return round(total)


def check_workout(steps: Sequence[WorkoutStep | RepeatStep], profile: dict[str, Any]) -> int:
    """Check duration, size and heart-rate targets; return the lowest allowed heart rate.

    ``profile`` is the output of ``formatting.normalise_profile_and_zones``. Heart-rate targets
    are refused when zones or lactate threshold are unknown. The return value is 0 if the
    workout has no heart-rate target.
    """
    flat = _flat(steps)
    if len(flat) + sum(isinstance(s, RepeatStep) for s in steps) > MAX_STEPS:
        raise WorkoutRejectedError(f"A workout may have at most {MAX_STEPS} steps.")
    total = estimate_seconds(steps)
    if not MIN_TOTAL_S <= total <= MAX_TOTAL_S:
        raise WorkoutRejectedError(
            f"Total duration must be between {MIN_TOTAL_S // 60} and {MAX_TOTAL_S // 60} minutes "
            f"(this workout: about {total / 60:.1f} min)."
        )
    if all(s.hr is None and s.hr_max is None and s.hr_zone is None for s in flat):
        return 0

    zones = {z["zone"]: z for z in profile["hr_zones"]["zones"]}
    floor = (zones.get(1) or {}).get("from_bpm")
    threshold = profile["lactate_threshold"]["hr"]
    if floor is None or threshold is None:
        raise WorkoutRejectedError(
            "Heart-rate targets cannot be checked: Garmin returned no heart-rate zones or no "
            "lactate threshold. Use pace targets or no target."
        )
    limit = threshold + LT_MARGIN_BPM
    if profile["max_hr"] is not None:
        limit = min(limit, profile["max_hr"])
    for step in flat:
        if step.hr_zone is not None:
            zone = zones.get(step.hr_zone) or {}
            low, high = zone.get("from_bpm"), zone.get("to_bpm")
            what = f"Zone {step.hr_zone} ({low}-{high} bpm)"
        elif step.hr is not None:
            low, high = step.hr
            what = f"Heart-rate target {low}-{high} bpm"
        elif step.hr_max is not None:
            low, high = floor, step.hr_max
            what = f"hr_max {high} bpm"
            if high <= floor:
                raise WorkoutRejectedError(f"{what} must be above {floor} bpm (zone 1 floor).")
        else:
            continue
        if low is None or high is None or low < floor or high > limit:
            raise WorkoutRejectedError(
                f"{what} is outside the allowed range {floor}-{limit} bpm "
                f"(zone 1 floor to lactate threshold + {LT_MARGIN_BPM})."
            )
    return floor


def check_schedule_date(day: date, today: date) -> None:
    last = today + timedelta(days=MAX_DAYS_AHEAD)
    if not today <= day <= last:
        raise WorkoutRejectedError(
            f"date must be between {today.isoformat()} (today) and {last.isoformat()}."
        )


# ---------------------------------------------------------------------------
# Garmin payload
# ---------------------------------------------------------------------------

_SPORT = {"sportTypeId": SportType.RUNNING, "sportTypeKey": "running", "displayOrder": 1}
_STEP_TYPES = {
    "warmup": (StepType.WARMUP, 1),
    "cooldown": (StepType.COOLDOWN, 2),
    "interval": (StepType.INTERVAL, 3),
    "recovery": (StepType.RECOVERY, 4),
    "rest": (StepType.REST, 5),
    "repeat": (StepType.REPEAT, 6),
}


def _step_type(key: str) -> dict[str, Any]:
    type_id, order = _STEP_TYPES[key]
    return {"stepTypeId": type_id, "stepTypeKey": key, "displayOrder": order}


def _condition(type_id: int, key: str, order: int, displayable: bool = True) -> dict[str, Any]:
    return {
        "conditionTypeId": type_id,
        "conditionTypeKey": key,
        "displayOrder": order,
        "displayable": displayable,
    }


def _target(type_id: int, key: str, order: int) -> dict[str, Any]:
    return {"workoutTargetTypeId": type_id, "workoutTargetTypeKey": key, "displayOrder": order}


def _build_step(step: WorkoutStep, order: int, hr_floor: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "ExecutableStepDTO",
        "stepOrder": order,
        "stepType": _step_type(step.type),
    }
    if step.duration_min is not None:
        out["endCondition"] = _condition(ConditionType.TIME, "time", 2)
        out["endConditionValue"] = float(round(step.duration_min * 60))
    else:
        assert step.distance_km is not None
        out["endCondition"] = _condition(ConditionType.DISTANCE, "distance", 3)
        out["endConditionValue"] = float(round(step.distance_km * 1000))

    if step.pace is not None:
        fast, slow = step.pace_s()
        out["targetType"] = _target(TargetType.PACE_ZONE, "pace.zone", 6)
        out["targetValueOne"] = round(1000 / fast, 7)  # m/s, faster pace first
        out["targetValueTwo"] = round(1000 / slow, 7)
    elif step.hr is not None or step.hr_max is not None or step.hr_zone is not None:
        out["targetType"] = _target(TargetType.HEART_RATE_ZONE, "heart.rate.zone", 4)
        if step.hr_zone is not None:
            out["zoneNumber"] = step.hr_zone
        else:
            low, high = step.hr if step.hr is not None else (hr_floor, step.hr_max)
            out["targetValueOne"] = float(low)
            out["targetValueTwo"] = float(high)  # type: ignore[arg-type]
    else:
        out["targetType"] = _target(TargetType.NO_TARGET, "no.target", 1)
    return out


def build_payload(
    name: str, steps: Sequence[WorkoutStep | RepeatStep], hr_floor: int = 0
) -> dict[str, Any]:
    """Garmin workout JSON. ``name`` is used as is; ``hr_floor`` is the lower limit for hr_max."""
    order = 0
    built: list[dict[str, Any]] = []
    for step in steps:
        order += 1
        if isinstance(step, WorkoutStep):
            built.append(_build_step(step, order, hr_floor))
            continue
        group = {
            "type": "RepeatGroupDTO",
            "stepOrder": order,
            "stepType": _step_type("repeat"),
            "numberOfIterations": step.times,
            "smartRepeat": False,
            "endCondition": _condition(ConditionType.ITERATIONS, "iterations", 7, False),
            "endConditionValue": float(step.times),
            "workoutSteps": [],
        }
        for child in step.steps:
            order += 1
            group["workoutSteps"].append(_build_step(child, order, hr_floor))
        built.append(group)
    return {
        "workoutName": name,
        "sportType": dict(_SPORT),
        "estimatedDurationInSecs": estimate_seconds(steps),
        "workoutSegments": [{"segmentOrder": 1, "sportType": dict(_SPORT), "workoutSteps": built}],
    }


def structure(payload: Any) -> list[Any]:
    """Comparable essence of a workout payload (ours or one returned by Garmin)."""

    def value(raw: Any) -> float | None:
        return None if raw is None else round(float(raw), 2)

    def walk(steps: Any) -> list[Any]:
        out: list[Any] = []
        for s in steps or []:
            kind = (s.get("stepType") or {}).get("stepTypeKey")
            if kind == "repeat":
                out.append([kind, s.get("numberOfIterations"), walk(s.get("workoutSteps"))])
                continue
            target = (s.get("targetType") or {}).get("workoutTargetTypeKey") or "no.target"
            end = (s.get("endCondition") or {}).get("conditionTypeKey")
            values = [None, None, None]
            if target != "no.target":
                zone = s.get("zoneNumber")
                # A zone target is defined by its number alone.
                values = (
                    [zone, None, None]
                    if zone
                    else [None, value(s.get("targetValueOne")), value(s.get("targetValueTwo"))]
                )
            out.append([kind, end, value(s.get("endConditionValue")), target, *values])
        return out

    segments = payload.get("workoutSegments") if isinstance(payload, dict) else None
    return [walk(seg.get("workoutSteps")) for seg in segments or []]


def describe(steps: Sequence[WorkoutStep | RepeatStep]) -> list[str]:
    """Short human-readable lines, e.g. ``3x (interval 8 min @ 155-168 bpm; ...)``."""

    def one(s: WorkoutStep) -> str:
        size = f"{s.duration_min:g} min" if s.duration_min is not None else f"{s.distance_km:g} km"
        if s.hr is not None:
            target = f" @ {s.hr[0]}-{s.hr[1]} bpm"
        elif s.hr_max is not None:
            target = f" @ max {s.hr_max} bpm"
        elif s.hr_zone is not None:
            target = f" @ zone {s.hr_zone}"
        elif s.pace is not None:
            target = " @ " + "-".join(str(format_pace(p)) for p in s.pace_s()) + " min/km"
        else:
            target = ""
        return f"{s.type} {size}{target}"

    return [
        f"{s.times}x ({'; '.join(map(one, s.steps))})" if isinstance(s, RepeatStep) else one(s)
        for s in steps
    ]


def summary(name: str, steps: Sequence[WorkoutStep | RepeatStep]) -> dict[str, Any]:
    return {
        "name": name,
        "estimated_duration": format_duration(estimate_seconds(steps)),
        "steps": describe(steps),
    }


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------


def week_bounds(day: date) -> tuple[date, date]:
    monday = week_start(day)
    return monday, monday + timedelta(days=6)


def months_between(start: date, end: date) -> list[tuple[int, int]]:
    out, year, month = [], start.year, start.month
    while (year, month) <= (end.year, end.month):
        out.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def planned_workouts(months: Iterable[Any], start: date, end: date) -> list[dict[str, Any]]:
    """Scheduled workouts from raw calendar months, sorted by date and without duplicates.

    An unknown calendar format raises instead of returning an empty list: the weekly limit and
    the duplicate check depend on this data.
    """
    found: dict[Any, dict[str, Any]] = {}
    for raw in months:
        items = raw.get("calendarItems") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            raise GarminUnavailableError("Garmin returned the calendar in an unknown format.")
        for item in items:
            if item.get("itemType") != "workout":
                continue
            day, title = item.get("date"), item.get("title")
            if not isinstance(day, str) or not isinstance(title, str) or item.get("id") is None:
                raise GarminUnavailableError("Garmin returned the calendar in an unknown format.")
            if start.isoformat() <= day[:10] <= end.isoformat():
                found[item["id"]] = {
                    "schedule_id": item["id"],
                    "workout_id": item.get("workoutId"),
                    "date": day[:10],
                    "name": title,
                    "created_by_claude": is_claude_name(title),
                }
    return sorted(found.values(), key=lambda w: (w["date"], w["name"]))
