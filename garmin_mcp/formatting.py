"""Normalisers: raw Garmin JSON (CONTRACTS section 3.4) -> compact tool output (section 6.3).

Every function is pure and defensive: any field may be missing or ``None`` and then becomes
``None`` in the output - no ``KeyError``/``TypeError`` for absent data. Units: km, min/km
paces as ``"m:ss"``, durations ``"h:mm:ss"``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from garmin_mcp import analytics
from garmin_mcp.config import Settings
from garmin_mcp.errors import InvalidRangeError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------


def num(value: Any) -> float | None:
    """Return ``value`` as a finite float, else ``None`` (bools and NaN are rejected)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def rnd(value: Any, digits: int = 1) -> float | None:
    out = num(value)
    return None if out is None else round(out, digits)


def to_int(value: Any) -> int | None:
    out = num(value)
    return None if out is None else round(out)


def km(meters: Any, digits: int = 2) -> float | None:
    out = num(meters)
    return None if out is None else round(out / 1000.0, digits)


def minutes(seconds: Any, digits: int | None = None) -> float | int | None:
    out = num(seconds)
    if out is None:
        return None
    return round(out / 60.0) if digits is None else round(out / 60.0, digits)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def hm(seconds: Any) -> str | None:
    """``3725 -> "1:02"`` (hours:minutes, used for sleep durations)."""
    out = num(seconds)
    if out is None:
        return None
    total_min = round(out / 60.0)
    return f"{total_min // 60}:{total_min % 60:02d}"


def _mean(values: Iterable[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _pace_from(distance_m: Any, duration_s: Any, speed_mps: Any = None) -> str | None:
    pace = analytics.pace_s_per_km(num(distance_m), num(duration_s))
    if pace is None:
        pace = analytics.speed_to_pace_s_per_km(num(speed_mps))
    return analytics.format_pace(pace)


def _local_minute(value: Any) -> str | None:
    """``"2026-12-10 07:12:33"`` / ``"2026-12-10T07:12:33.0"`` -> ``"2026-12-10 07:12"``."""
    if not isinstance(value, str) or len(value) < 16:
        return None
    return value[:16].replace("T", " ")


def _local_day(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    return value[:10]


# ---------------------------------------------------------------------------
# date rules (section 6.2)
# ---------------------------------------------------------------------------


def parse_date(value: str, name: str) -> date:
    """Strict ``YYYY-MM-DD`` parser; raises ``InvalidRangeError`` naming the parameter."""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise InvalidRangeError(f"Invalid {name}: expected a date in the format YYYY-MM-DD.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise InvalidRangeError(
            f"Invalid {name}: expected a real calendar date in the format YYYY-MM-DD."
        ) from None


def optional_date(
    value: str | None, name: str, settings: Settings, today: date | None = None
) -> date:
    """Single optional date parameter; ``None``/empty defaults to today."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return today or settings.today()
    return parse_date(value, name)


def resolve_range(
    start: str,
    end: str,
    settings: Settings,
    today: date | None = None,
    *,
    start_name: str = "start_date",
    end_name: str = "end_date",
) -> tuple[date, date]:
    """Validate and normalise an inclusive date range (future ``end`` is clamped to today)."""
    today = today or settings.today()
    start_d = parse_date(start, start_name)
    end_d = parse_date(end, end_name)
    if start_d > end_d:
        raise InvalidRangeError(f"{start_name} must not be after {end_name}.")
    if start_d > today:
        raise InvalidRangeError(f"{start_name} lies in the future (today is {today.isoformat()}).")
    end_d = min(end_d, today)
    days = (end_d - start_d).days + 1
    if days > settings.max_range_days:
        raise InvalidRangeError(
            f"Range of {days} days exceeds the maximum of {settings.max_range_days} days "
            "- split the request."
        )
    return start_d, end_d


def iter_days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


# ---------------------------------------------------------------------------
# activities
# ---------------------------------------------------------------------------


def activity_type_key(raw: dict[str, Any]) -> str | None:
    key = _dict(raw.get("activityType")).get("typeKey") or _dict(raw.get("activityTypeDTO")).get(
        "typeKey"
    )
    return key if isinstance(key, str) else None


def normalise_activity_list_item(raw: dict[str, Any]) -> dict[str, Any]:
    raw = _dict(raw)
    distance = raw.get("distance")
    timing = raw.get("movingDuration") or raw.get("duration")
    return {
        "id": raw.get("activityId"),
        "date": _local_minute(raw.get("startTimeLocal")),
        "type": activity_type_key(raw),
        "name": raw.get("activityName"),
        "distance_km": km(distance),
        "duration": analytics.format_duration(num(raw.get("duration"))),
        "pace": _pace_from(distance, timing, raw.get("averageSpeed")),
        "avg_hr": to_int(raw.get("averageHR")),
        "max_hr": to_int(raw.get("maxHR")),
        "aerobic_te": rnd(raw.get("aerobicTrainingEffect"), 1),
        "anaerobic_te": rnd(raw.get("anaerobicTrainingEffect"), 1),
        "training_load": to_int(raw.get("activityTrainingLoad")),
        "elevation_gain_m": to_int(raw.get("elevationGain")),
    }


def build_activity_list(raws: Sequence[Any], limit: int) -> dict[str, Any]:
    items = [r for r in raws if isinstance(r, dict)]
    items.sort(key=lambda r: str(r.get("startTimeLocal") or ""), reverse=True)
    truncated = len(items) > limit
    shown = [normalise_activity_list_item(r) for r in items[:limit]]
    return {"count": len(shown), "truncated": truncated, "activities": shown}


def normalise_weather(raw: Any) -> dict[str, Any] | None:
    raw = _dict(raw)
    if not raw:
        return None

    def f_to_c(value: Any) -> float | None:
        f = num(value)
        return None if f is None else round((f - 32.0) * 5.0 / 9.0, 1)

    wind = num(raw.get("windSpeed"))
    direction = raw.get("windDirectionCompassPoint")
    return {
        "temp_c": f_to_c(raw.get("temp")),
        "feels_like_c": f_to_c(raw.get("apparentTemp")),
        "humidity_pct": to_int(raw.get("relativeHumidity")),
        "wind_kmh": None if wind is None else round(wind * 1.609344),
        "wind_dir": direction.upper() if isinstance(direction, str) else None,
        "condition": _dict(raw.get("weatherTypeDTO")).get("desc"),
    }


def normalise_lap(raw: dict[str, Any], index: int) -> dict[str, Any]:
    raw = _dict(raw)
    return {
        "lap": raw.get("lapIndex") if raw.get("lapIndex") is not None else index,
        "distance_km": km(raw.get("distance")),
        "duration": analytics.format_duration(num(raw.get("duration"))),
        "pace": _pace_from(
            raw.get("distance"),
            raw.get("movingDuration") or raw.get("duration"),
            raw.get("averageSpeed"),
        ),
        "avg_hr": to_int(raw.get("averageHR")),
        "max_hr": to_int(raw.get("maxHR")),
        "cadence_spm": to_int(raw.get("averageRunCadence")),
        "elevation_gain_m": to_int(raw.get("elevationGain")),
    }


MAX_LAPS = 100


def normalise_activity(
    detail: Any,
    splits: Any = None,
    hr_zones: Any = None,
    weather: Any = None,
) -> dict[str, Any]:
    detail = _dict(detail)
    s = _dict(detail.get("summaryDTO"))
    timing = s.get("movingDuration") or s.get("duration")
    laps_raw = [lap for lap in _list(_dict(splits).get("lapDTOs"))]
    laps = [normalise_lap(lap, i + 1) for i, lap in enumerate(laps_raw[:MAX_LAPS])]
    out: dict[str, Any] = {
        "id": detail.get("activityId"),
        "name": detail.get("activityName"),
        "type": activity_type_key(detail),
        "start": _local_minute(s.get("startTimeLocal")),
        "summary": {
            "distance_km": km(s.get("distance")),
            "duration": analytics.format_duration(num(s.get("duration"))),
            "moving_duration": analytics.format_duration(num(s.get("movingDuration"))),
            "pace": _pace_from(s.get("distance"), timing, s.get("averageSpeed")),
            "avg_hr": to_int(s.get("averageHR")),
            "max_hr": to_int(s.get("maxHR")),
            "avg_cadence_spm": to_int(s.get("averageRunCadence")),
            "max_cadence_spm": to_int(s.get("maxRunCadence")),
            "elevation_gain_m": to_int(s.get("elevationGain")),
            "elevation_loss_m": to_int(s.get("elevationLoss")),
            "calories": to_int(s.get("calories")),
            "aerobic_te": rnd(s.get("trainingEffect"), 1),
            "anaerobic_te": rnd(s.get("anaerobicTrainingEffect"), 1),
            "training_load": to_int(s.get("activityTrainingLoad")),
        },
        "laps": laps,
        "laps_truncated": len(laps_raw) > MAX_LAPS,
        "hr_zones": analytics.hr_zone_distribution(
            [z for z in _list(hr_zones) if isinstance(z, dict)]
        ),
        "weather": normalise_weather(weather),
    }
    return out


# ---------------------------------------------------------------------------
# timeseries
# ---------------------------------------------------------------------------

ALLOWED_METRICS = ("hr", "pace", "cadence", "elevation", "distance", "power")
DEFAULT_METRICS = ["hr", "pace", "cadence", "elevation"]

_SERIES_KEYS = {
    "hr": "hr",
    "pace": "pace_s_per_km",
    "cadence": "cadence_spm",
    "elevation": "elevation_m",
    "distance": "distance_km",
    "power": "power_w",
}
_UNITS = {
    "t_s": "s",
    "hr": "bpm",
    "pace_s_per_km": "s/km",
    "cadence_spm": "steps/min",
    "elevation_m": "m",
    "distance_km": "km",
    "power_w": "W",
}


def validate_metrics(metrics: Sequence[str] | None) -> list[str]:
    chosen = list(DEFAULT_METRICS if metrics is None else metrics)
    if not chosen:
        raise InvalidRangeError(
            "metrics must contain at least one of: " + ", ".join(ALLOWED_METRICS)
        )
    bad = [m for m in chosen if m not in ALLOWED_METRICS]
    if bad:
        raise InvalidRangeError(
            "Unknown metric(s): "
            + ", ".join(repr(str(m))[:30] for m in bad)
            + ". Allowed: "
            + ", ".join(ALLOWED_METRICS)
        )
    return list(dict.fromkeys(chosen))


def extract_samples(details: Any) -> list[dict[str, float | None]]:
    """Positional ``get_activity_details`` payload -> per-sample dicts (SI-ish units)."""
    from garminconnect.activity_details import parse_activity_detail_metrics

    parsed = parse_activity_detail_metrics(_dict(details))
    samples: list[dict[str, float | None]] = []
    for row in parsed:
        t = None
        for key in ("sumElapsedDuration", "sumDuration", "sumMovingDuration"):
            t = num(row.get(key))
            if t is not None:
                break
        cadence = num(row.get("directDoubleCadence"))
        if cadence is None:
            run = num(row.get("directRunCadence"))
            cadence = None if run is None else run * 2.0
        if cadence is None:
            cadence = num(row.get("directBikeCadence"))
        samples.append(
            {
                "t": t,
                "hr": num(row.get("directHeartRate")),
                "speed": num(row.get("directSpeed")),
                "cadence": cadence,
                "elevation": num(row.get("directElevation")),
                "distance": num(row.get("sumDistance")),
                "power": num(row.get("directPower")),
            }
        )
    return samples


def build_timeseries(
    activity_id: int, details: Any, metrics: Sequence[str], resolution_s: int
) -> dict[str, Any]:
    samples = extract_samples(details)
    effective, points = analytics.bucket_timeseries(samples, resolution_s, max_points=500)

    def col(key: str, fn: Any) -> list[Any]:
        return [fn(p.get(key)) for p in points]

    series: dict[str, list[Any]] = {"t_s": [to_int(p.get("t")) for p in points]}
    for metric in metrics:
        name = _SERIES_KEYS[metric]
        if metric == "hr":
            series[name] = col("hr", to_int)
        elif metric == "pace":
            series[name] = [
                None
                if (v := analytics.speed_to_pace_s_per_km(num(p.get("speed")))) is None
                else round(v)
                for p in points
            ]
        elif metric == "cadence":
            series[name] = col("cadence", to_int)
        elif metric == "elevation":
            series[name] = col("elevation", lambda v: rnd(v, 1))
        elif metric == "distance":
            series[name] = col("distance", lambda v: km(v, 3))
        elif metric == "power":
            series[name] = col("power", to_int)
    return {
        "activity_id": activity_id,
        "resolution_s": effective,
        "points": len(points),
        "units": {k: _UNITS[k] for k in series},
        "series": series,
    }


# ---------------------------------------------------------------------------
# daily / health
# ---------------------------------------------------------------------------


def normalise_daily_summary(raw: Any, day: date) -> dict[str, Any]:
    raw = _dict(raw)
    mod = to_int(raw.get("moderateIntensityMinutes"))
    vig = to_int(raw.get("vigorousIntensityMinutes"))
    weighted = None if mod is None and vig is None else (mod or 0) + 2 * (vig or 0)
    return {
        "date": raw.get("calendarDate") or day.isoformat(),
        "steps": to_int(raw.get("totalSteps")),
        "step_goal": to_int(raw.get("dailyStepGoal")),
        "distance_km": km(raw.get("totalDistanceMeters")),
        "calories_total": to_int(raw.get("totalKilocalories")),
        "calories_active": to_int(raw.get("activeKilocalories")),
        "resting_hr": to_int(raw.get("restingHeartRate")),
        "min_hr": to_int(raw.get("minHeartRate")),
        "max_hr": to_int(raw.get("maxHeartRate")),
        "avg_stress": to_int(raw.get("averageStressLevel")),
        "max_stress": to_int(raw.get("maxStressLevel")),
        "body_battery": {
            "high": to_int(raw.get("bodyBatteryHighestValue")),
            "low": to_int(raw.get("bodyBatteryLowestValue")),
            "charged": to_int(raw.get("bodyBatteryChargedValue")),
            "drained": to_int(raw.get("bodyBatteryDrainedValue")),
            "latest": to_int(raw.get("bodyBatteryMostRecentValue")),
        },
        "intensity_minutes": {"moderate": mod, "vigorous": vig, "weighted": weighted},
        "floors": to_int(raw.get("floorsAscended")),
    }


def _clock(ms: Any) -> str | None:
    """Epoch ms of local wall-clock time -> ``"HH:MM"`` (rendered in UTC on purpose)."""
    value = num(ms)
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=UTC).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return None


def normalise_sleep_night(raw: Any, day: date) -> dict[str, Any] | None:
    """Return one night, or ``None`` when there is no sleep data for the day."""
    raw = _dict(raw)
    dto = _dict(raw.get("dailySleepDTO"))
    total = num(dto.get("sleepTimeSeconds"))
    if not dto or total is None or total <= 0:
        return None
    overall = _dict(_dict(dto.get("sleepScores")).get("overall"))
    return {
        "date": dto.get("calendarDate") or day.isoformat(),
        "sleep_start": _clock(dto.get("sleepStartTimestampLocal")),
        "sleep_end": _clock(dto.get("sleepEndTimestampLocal")),
        "duration": hm(total),
        "deep_min": minutes(dto.get("deepSleepSeconds")),
        "light_min": minutes(dto.get("lightSleepSeconds")),
        "rem_min": minutes(dto.get("remSleepSeconds")),
        "awake_min": minutes(dto.get("awakeSleepSeconds")),
        "score": to_int(overall.get("value")),
        "quality": overall.get("qualifierKey"),
        "avg_hrv_ms": rnd(raw.get("avgOvernightHrv"), 1),
        "avg_respiration": rnd(dto.get("averageRespirationValue"), 1),
        "resting_hr": to_int(raw.get("restingHeartRate")),
        "avg_sleep_stress": rnd(dto.get("avgSleepStress"), 1),
    }


def build_sleep(days: Sequence[tuple[date, Any]]) -> dict[str, Any]:
    nights: list[dict[str, Any]] = []
    seconds: list[float | None] = []
    for day, raw in days:
        night = normalise_sleep_night(raw, day)
        if night is not None:
            nights.append(night)
            seconds.append(num(_dict(_dict(raw).get("dailySleepDTO")).get("sleepTimeSeconds")))
    avg_dur = _mean(seconds)
    avg_score = _mean(n["score"] for n in nights)
    avg_hrv = _mean(n["avg_hrv_ms"] for n in nights)
    return {
        "nights": nights,
        "averages": {
            "duration": hm(avg_dur),
            "score": None if avg_score is None else round(avg_score),
            "avg_hrv_ms": None if avg_hrv is None else round(avg_hrv, 1),
        },
    }


def normalise_hrv_day(raw: Any, day: date) -> dict[str, Any] | None:
    summary = _dict(_dict(raw).get("hrvSummary"))
    if not summary:
        return None
    baseline = _dict(summary.get("baseline"))
    return {
        "date": summary.get("calendarDate") or day.isoformat(),
        "last_night_avg_ms": to_int(summary.get("lastNightAvg")),
        "last_night_5min_high_ms": to_int(summary.get("lastNight5MinHigh")),
        "weekly_avg_ms": to_int(summary.get("weeklyAvg")),
        "baseline_low_ms": to_int(baseline.get("balancedLow")),
        "baseline_high_ms": to_int(baseline.get("balancedUpper")),
        "status": summary.get("status"),
        "feedback": summary.get("feedbackPhrase"),
    }


def build_hrv(days: Sequence[tuple[date, Any]]) -> dict[str, Any]:
    out = [d for day, raw in days if (d := normalise_hrv_day(raw, day)) is not None]
    return {"days": out}


def normalise_stress_day(raw: Any, day: date) -> dict[str, Any] | None:
    raw = _dict(raw)
    if not raw:
        return None
    return {
        "date": raw.get("calendarDate") or day.isoformat(),
        "bb_high": to_int(raw.get("bodyBatteryHighestValue")),
        "bb_low": to_int(raw.get("bodyBatteryLowestValue")),
        "bb_charged": to_int(raw.get("bodyBatteryChargedValue")),
        "bb_drained": to_int(raw.get("bodyBatteryDrainedValue")),
        "avg_stress": to_int(raw.get("averageStressLevel")),
        "max_stress": to_int(raw.get("maxStressLevel")),
        "high_stress_min": minutes(raw.get("highStressDuration")),
        "rest_stress_min": minutes(raw.get("restStressDuration")),
    }


def build_stress(days: Sequence[tuple[date, Any]]) -> dict[str, Any]:
    out = [d for day, raw in days if (d := normalise_stress_day(raw, day)) is not None]
    return {"days": out}


def build_resting_hr(days: Sequence[tuple[date, Any]]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for day, raw in days:
        raw = _dict(raw)
        rhr = to_int(raw.get("restingHeartRate"))
        if rhr is not None:
            rows.append({"date": raw.get("calendarDate") or day.isoformat(), "resting_hr": rhr})
    values = [r["resting_hr"] for r in rows]
    avg = _mean(values)
    return {
        "days": rows,
        "avg": None if avg is None else round(avg, 1),
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }


# ---------------------------------------------------------------------------
# training status
# ---------------------------------------------------------------------------


def _pick_device(mapping: Any) -> dict[str, Any]:
    entries = [v for v in _dict(mapping).values() if isinstance(v, dict)]
    for entry in entries:
        if entry.get("primaryTrainingDevice") is True:
            return entry
    return entries[0] if entries else {}


def pick_readiness(entries: Any, day: date) -> dict[str, Any]:
    """Entry for ``day`` with the latest timestamp (empty dict when none)."""
    wanted = day.isoformat()
    candidates = [
        e for e in _list(entries) if isinstance(e, dict) and e.get("calendarDate") == wanted
    ]
    if not candidates:
        return {}
    return max(candidates, key=lambda e: str(e.get("timestamp") or ""))


def normalise_training_status(status: Any, readiness: Any, day: date) -> dict[str, Any]:
    status = _dict(status)
    latest = _pick_device(
        _dict(_dict(status.get("mostRecentTrainingStatus")).get("latestTrainingStatusData"))
    )
    load = _dict(latest.get("acuteTrainingLoadDTO"))
    balance = _pick_device(
        _dict(status.get("mostRecentTrainingLoadBalance")).get("metricsTrainingLoadBalanceDTOMap")
    )
    vo2 = _dict(_dict(status.get("mostRecentVO2Max")).get("generic"))
    ready = pick_readiness(readiness, day)
    phrase = latest.get("trainingStatusFeedbackPhrase")
    label = re.sub(r"_\d+$", "", phrase) if isinstance(phrase, str) else None
    recovery = num(ready.get("recoveryTime"))
    return {
        "date": latest.get("calendarDate") or day.isoformat(),
        "training_status": label,
        "status_feedback": phrase,
        "readiness": {
            "score": to_int(ready.get("score")),
            "level": ready.get("level"),
            "feedback": ready.get("feedbackShort"),
            "recovery_time_h": None if recovery is None else round(recovery / 60.0, 1),
        },
        "load": {
            "acute": to_int(load.get("dailyTrainingLoadAcute")),
            "chronic": to_int(load.get("dailyTrainingLoadChronic")),
            "acwr": rnd(load.get("dailyAcuteChronicWorkloadRatio"), 2),
            "acwr_status": load.get("acwrStatus"),
        },
        "load_focus": {
            "aerobic_low": to_int(balance.get("monthlyLoadAerobicLow")),
            "aerobic_high": to_int(balance.get("monthlyLoadAerobicHigh")),
            "anaerobic": to_int(balance.get("monthlyLoadAnaerobic")),
            "feedback": balance.get("trainingBalanceFeedbackPhrase"),
        },
        "vo2max": {
            "running": rnd(
                vo2.get("vo2MaxPreciseValue")
                if num(vo2.get("vo2MaxPreciseValue")) is not None
                else vo2.get("vo2MaxValue"),
                1,
            ),
            "date": vo2.get("calendarDate"),
        },
    }


# ---------------------------------------------------------------------------
# race predictions, personal records
# ---------------------------------------------------------------------------

_RACES = (
    ("5k", "time5K", 5.0),
    ("10k", "time10K", 10.0),
    ("half_marathon", "timeHalfMarathon", 21.0975),
    ("marathon", "timeMarathon", 42.195),
)


def normalise_race_predictions(raw: Any) -> dict[str, Any]:
    raw = _dict(raw)
    predictions: dict[str, Any] = {}
    for label, key, dist_km in _RACES:
        seconds = num(raw.get(key))
        if seconds is None or seconds <= 0:
            predictions[label] = {"time": None, "pace": None}
        else:
            predictions[label] = {
                "time": analytics.format_duration(seconds),
                "pace": analytics.format_pace(seconds / dist_km),
            }
    return {"date": raw.get("calendarDate"), "predictions": predictions}


PR_LABELS: dict[int, str] = {
    1: "1 km",
    2: "1 mile",
    3: "5 km",
    4: "10 km",
    5: "Half marathon",
    6: "Marathon",
    7: "Longest run",
    8: "Longest ride",
    9: "Max total ascent (ride)",
    12: "Most steps in a day",
    13: "Most steps in a week",
    14: "Most steps in a month",
}
_PR_TIME = {1, 2, 3, 4, 5, 6}
_PR_DISTANCE = {7, 8}
_PR_ASCENT = {9}
_PR_STEPS = {12, 13, 14}


def normalise_personal_records(raw: Any) -> dict[str, Any]:
    records: list[tuple[int, dict[str, Any]]] = []
    for item in _list(raw):
        if not isinstance(item, dict):
            continue
        type_id = to_int(item.get("typeId"))
        value = num(item.get("value"))
        shown: Any
        if type_id in _PR_TIME:
            shown = analytics.format_duration(value)
        elif type_id in _PR_DISTANCE:
            shown = None if value is None else f"{value / 1000.0:.2f} km"
        elif type_id in _PR_ASCENT:
            shown = None if value is None else f"{round(value)} m"
        elif type_id in _PR_STEPS:
            shown = to_int(value)
        else:
            shown = rnd(value, 2)
        label = PR_LABELS.get(type_id) if type_id is not None else None
        records.append(
            (
                type_id if type_id is not None else 10**6,
                {
                    "record": label or f"type_{type_id}",
                    "value": shown,
                    "date": _local_day(item.get("prStartTimeGmtFormatted")),
                    "activity_id": item.get("activityId"),
                },
            )
        )
    records.sort(key=lambda r: r[0])
    return {"records": [r for _, r in records]}


# ---------------------------------------------------------------------------
# weekly summary, profile
# ---------------------------------------------------------------------------


def build_weekly_summary(
    activity_type: str, raws: Sequence[Any], start: date, end: date
) -> dict[str, Any]:
    items = [r for r in raws if isinstance(r, dict)]
    weeks = analytics.weekly_summary(items, start, end)
    dist = sum(num(a.get("distance")) or 0.0 for a in items)
    dur = sum(num(a.get("duration")) or 0.0 for a in items)
    return {
        "activity_type": activity_type,
        "weeks": weeks,
        "totals": {
            "count": len(items),
            "distance_km": round(dist / 1000.0, 1),
            "duration": analytics.format_duration(dur) if items else None,
        },
    }


def _pick_zone_set(zones_raw: Any) -> dict[str, Any]:
    sets = [z for z in _list(zones_raw) if isinstance(z, dict)]
    for sport in ("RUNNING", "DEFAULT"):
        for z in sets:
            if str(z.get("sport", "")).upper() == sport:
                return z
    return sets[0] if sets else {}


def normalise_profile_and_zones(
    zones_raw: Any, profile_raw: Any, lactate_raw: Any
) -> dict[str, Any]:
    zset = _pick_zone_set(zones_raw)
    user = _dict(_dict(profile_raw).get("userData"))
    lact = _dict(_dict(lactate_raw).get("speed_and_heart_rate"))

    max_hr = to_int(zset.get("maxHeartRateUsed"))
    floors = [to_int(zset.get(f"zone{i}Floor")) for i in range(1, 6)]
    zones: list[dict[str, Any]] = []
    if any(f is not None for f in floors):
        for i, floor in enumerate(floors):
            nxt = floors[i + 1] if i < 4 else None
            to_bpm = max_hr if i == 4 else (None if nxt is None else nxt - 1)
            zones.append({"zone": i + 1, "from_bpm": floor, "to_bpm": to_bpm})

    # Garmin stores the lactate threshold speed as m/s divided by 10.
    raw_speed = num(lact.get("speed"))
    if raw_speed is None:
        raw_speed = num(user.get("lactateThresholdSpeed"))
    lt_pace = (
        None
        if raw_speed is None
        else analytics.format_pace(analytics.speed_to_pace_s_per_km(raw_speed * 10.0))
    )
    lt_hr = to_int(lact.get("heartRate"))
    if lt_hr is None:
        lt_hr = to_int(zset.get("lactateThresholdHeartRateUsed"))
    if lt_hr is None:
        lt_hr = to_int(user.get("lactateThresholdHeartRate"))

    weight = num(user.get("weight"))
    return {
        "max_hr": max_hr,
        "resting_hr": to_int(zset.get("restingHeartRateUsed")),
        "lactate_threshold": {"hr": lt_hr, "pace": lt_pace},
        "hr_zones": {
            "sport": zset.get("sport"),
            "method": zset.get("trainingMethod"),
            "zones": zones,
        },
        "weight_kg": None if weight is None else round(weight / 1000.0, 1),
        "vo2max_running": rnd(user.get("vo2MaxRunning"), 1),
    }
