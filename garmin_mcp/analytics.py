"""Pure analytics helpers (no I/O)."""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

_MIN_SPEED_MPS = 0.5


def speed_to_pace_s_per_km(speed_mps: float | None) -> float | None:
    if speed_mps is None or speed_mps <= _MIN_SPEED_MPS:
        return None
    return 1000.0 / speed_mps


def pace_s_per_km(distance_m: float | None, duration_s: float | None) -> float | None:
    if not distance_m or distance_m <= 0 or duration_s is None or duration_s <= 0:
        return None
    return duration_s / (distance_m / 1000.0)


def format_pace(s_per_km: float | None) -> str | None:
    if s_per_km is None:
        return None
    total = round(s_per_km)
    return f"{total // 60}:{total % 60:02d}"


def format_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total = round(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def iso_week_key(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    return float(value)


def _activity_date(act: dict) -> date | None:
    start = act.get("startTimeLocal")
    if not isinstance(start, str):
        return None
    try:
        return date.fromisoformat(start[:10])
    except ValueError:
        return None


def weekly_summary(activities: list[dict], start: date, end: date) -> list[dict]:
    if start > end:
        return []
    by_week: dict[date, list[dict]] = {}
    for act in activities or []:
        if not isinstance(act, dict):
            continue
        d = _activity_date(act)
        if d is None or d < start or d > end:
            continue
        by_week.setdefault(week_start(d), []).append(act)

    result: list[dict] = []
    monday = week_start(start)
    while monday <= end:
        acts = by_week.get(monday, [])
        dist_m = dur_s = pace_dur = 0.0
        hr_weighted = hr_weight = load = longest_m = 0.0
        for a in acts:
            dist = _num(a.get("distance")) or 0.0
            dur = _num(a.get("duration")) or 0.0
            moving = _num(a.get("movingDuration")) or dur
            dist_m += dist
            dur_s += dur
            pace_dur += moving
            longest_m = max(longest_m, dist)
            load += _num(a.get("activityTrainingLoad")) or 0.0
            hr = _num(a.get("averageHR"))
            if hr is not None:
                w = dur if dur > 0 else 1.0
                hr_weighted += hr * w
                hr_weight += w
        result.append(
            {
                "week": iso_week_key(monday),
                "week_start": monday.isoformat(),
                "count": len(acts),
                "distance_km": round(dist_m / 1000.0, 1),
                "duration": format_duration(dur_s),
                "avg_pace": format_pace(pace_s_per_km(dist_m, pace_dur)),
                "avg_hr": round(hr_weighted / hr_weight) if hr_weight else None,
                "training_load": round(load),
                "longest_km": round(longest_m / 1000.0, 1),
            }
        )
        monday += timedelta(days=7)
    return result


def bucket_timeseries(
    samples: list[dict[str, float | None]],
    resolution_s: int,
    max_points: int = 500,
    time_key: str = "t",
) -> tuple[int, list[dict]]:
    """Downsample samples into fixed-width time buckets.

    Buckets are anchored at the earliest sample time (floored to an int):
    bucket index = floor((t - t_first) / resolution). The output time value is
    ``t_first + index * resolution`` (int). Each other key is the mean of its
    non-None values in the bucket (None if none). If the span would produce more
    than ``max_points`` buckets, resolution is enlarged to ceil(span / max_points)
    (and bumped further if needed so that at most ``max_points`` points result).
    """
    if resolution_s < 1:
        raise ValueError("resolution_s must be >= 1")
    if max_points < 1:
        raise ValueError("max_points must be >= 1")
    valid = [s for s in samples if _num(s.get(time_key)) is not None]
    if not valid:
        return resolution_s, []
    times = [_num(s[time_key]) for s in valid]
    t0 = math.floor(min(times))  # type: ignore[type-var]
    span = max(times) - t0  # type: ignore[type-var]

    res = resolution_s
    if math.floor(span / res) + 1 > max_points:
        res = max(res, math.ceil(span / max_points))
        while math.floor(span / res) + 1 > max_points:
            res += 1

    sums: dict[int, dict[str, list[float]]] = {}
    keys: list[str] = []
    for s in valid:
        for k in s:
            if k != time_key and k not in keys:
                keys.append(k)
    for s, t in zip(valid, times, strict=True):
        idx = math.floor((t - t0) / res)  # type: ignore[operator]
        bucket = sums.setdefault(idx, {})
        for k in keys:
            v = _num(s.get(k))
            if v is not None:
                bucket.setdefault(k, []).append(v)

    points: list[dict] = []
    for idx in sorted(sums):
        point: dict[str, Any] = {time_key: int(t0 + idx * res)}
        for k in keys:
            vals = sums[idx].get(k)
            point[k] = sum(vals) / len(vals) if vals else None
        points.append(point)
    return res, points


def hr_zone_distribution(zones_raw: list[dict]) -> list[dict]:
    zones = [z for z in (zones_raw or []) if isinstance(z, dict)]
    total = sum(_num(z.get("secsInZone")) or 0.0 for z in zones)
    out: list[dict] = []
    for z in sorted(zones, key=lambda z: _num(z.get("zoneNumber")) or 0):
        secs = _num(z.get("secsInZone")) or 0.0
        low = _num(z.get("zoneLowBoundary"))
        zn = _num(z.get("zoneNumber"))
        out.append(
            {
                "zone": int(zn) if zn is not None else None,
                "from_bpm": int(low) if low is not None else None,
                "minutes": round(secs / 60.0, 1),
                "percent": round(secs / total * 100.0, 1) if total > 0 else 0.0,
            }
        )
    return out
