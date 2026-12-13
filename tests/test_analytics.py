from __future__ import annotations

from datetime import date

import pytest

from garmin_mcp.analytics import (
    bucket_timeseries,
    format_duration,
    format_pace,
    hr_zone_distribution,
    iso_week_key,
    pace_s_per_km,
    speed_to_pace_s_per_km,
    week_start,
    weekly_summary,
)


def test_speed_to_pace():
    assert speed_to_pace_s_per_km(None) is None
    assert speed_to_pace_s_per_km(0.5) is None
    assert speed_to_pace_s_per_km(0) is None
    assert speed_to_pace_s_per_km(-1) is None
    assert speed_to_pace_s_per_km(4.0) == 250.0


def test_pace():
    assert pace_s_per_km(1000, 300) == 300
    assert pace_s_per_km(10000, 3000) == 300
    assert pace_s_per_km(None, 300) is None
    assert pace_s_per_km(0, 300) is None
    assert pace_s_per_km(1000, None) is None
    assert pace_s_per_km(1000, 0) is None


def test_format_pace():
    assert format_pace(312.4) == "5:12"
    assert format_pace(359.6) == "6:00"
    assert format_pace(59.6) == "1:00"
    assert format_pace(305) == "5:05"
    assert format_pace(None) is None


def test_format_duration():
    assert format_duration(3725) == "1:02:05"
    assert format_duration(725) == "12:05"
    assert format_duration(0) == "0:00"
    assert format_duration(59.6) == "1:00"
    assert format_duration(3599.6) == "1:00:00"
    assert format_duration(None) is None


def test_weeks():
    assert iso_week_key(date(2026, 12, 13)) == "2026-W50"
    assert iso_week_key(date(2027, 1, 1)) == "2026-W53"
    assert week_start(date(2026, 12, 13)) == date(2026, 12, 7)
    assert week_start(date(2026, 12, 7)) == date(2026, 12, 7)


def act(day, dist, dur, hr=None, load=None, moving=None, time="07:00:00"):
    a = {"startTimeLocal": f"{day} {time}", "distance": dist, "duration": dur}
    if hr is not None:
        a["averageHR"] = hr
    if load is not None:
        a["activityTrainingLoad"] = load
    if moving is not None:
        a["movingDuration"] = moving
    return a


def test_weekly_summary_basic():
    acts = [
        act("2026-12-07", 10000, 3000, hr=140, load=100.4, moving=2900),
        act("2026-12-09", 20000, 6000, hr=150, load=200.4),
        act("2026-12-01", 5000, 1500),  # outside range
        act("2026-12-14", 5000, 1500),  # outside range
    ]
    res = weekly_summary(acts, date(2026, 12, 7), date(2026, 12, 13))
    assert len(res) == 1
    w = res[0]
    assert list(w) == [
        "week", "week_start", "count", "distance_km", "duration", "avg_pace",
        "avg_hr", "training_load", "longest_km",
    ]  # fmt: skip
    assert w["week"] == "2026-W50"
    assert w["week_start"] == "2026-12-07"
    assert w["count"] == 2
    assert w["distance_km"] == 30.0
    assert w["duration"] == "2:30:00"
    assert w["avg_pace"] == format_pace((2900 + 6000) / 30)
    assert w["avg_hr"] == round((140 * 3000 + 150 * 6000) / 9000)
    assert w["training_load"] == 301
    assert w["longest_km"] == 20.0


def test_weekly_summary_empty_weeks_and_partial_range():
    acts = [act("2026-12-10", 8000, 2400)]
    res = weekly_summary(acts, date(2026, 11, 30), date(2026, 12, 13))
    assert [w["week"] for w in res] == ["2026-W49", "2026-W50"]
    empty = res[0]
    assert empty == {
        "week": "2026-W49", "week_start": "2026-11-30", "count": 0, "distance_km": 0.0,
        "duration": "0:00", "avg_pace": None, "avg_hr": None, "training_load": 0,
        "longest_km": 0.0,
    }  # fmt: skip
    assert res[1]["count"] == 1
    assert res[1]["avg_hr"] is None


def test_weekly_summary_range_mid_week_and_missing_fields():
    acts = [
        {"startTimeLocal": "2026-12-08 10:00:00"},
        {"foo": 1},
        {"startTimeLocal": "bad"},
        act("2026-12-06", 1000, 300),  # Sunday of previous week, before start
    ]
    res = weekly_summary(acts, date(2026, 12, 8), date(2026, 12, 8))
    assert len(res) == 1
    assert res[0]["count"] == 1
    assert res[0]["distance_km"] == 0.0
    assert res[0]["avg_pace"] is None
    assert weekly_summary([], date(2026, 12, 8), date(2026, 12, 7)) == []


def test_weekly_summary_year_boundary():
    res = weekly_summary([], date(2026, 12, 28), date(2027, 1, 4))
    assert [w["week"] for w in res] == ["2026-W53", "2027-W01"]


def test_bucket_basic():
    samples = [{"t": i, "hr": 100 + i, "p": None if i % 2 else 1.0} for i in range(10)]
    res, pts = bucket_timeseries(samples, 5)
    assert res == 5
    assert [p["t"] for p in pts] == [0, 5]
    assert pts[0]["hr"] == pytest.approx(102.0)
    assert pts[0]["p"] == 1.0
    assert all(isinstance(p["t"], int) for p in pts)


def test_bucket_all_none_and_missing_time():
    samples = [{"t": 0, "a": None}, {"t": 1, "a": None}, {"a": 5}, {"t": None, "a": 3}]
    _, pts = bucket_timeseries(samples, 10)
    assert pts == [{"t": 0, "a": None}]


def test_bucket_empty_and_validation():
    assert bucket_timeseries([], 30) == (30, [])
    assert bucket_timeseries([{"x": 1}], 30) == (30, [])
    with pytest.raises(ValueError):
        bucket_timeseries([], 0)


def test_bucket_anchored_at_first_sample_and_custom_key():
    samples = [{"ts": 1000, "v": 1.0}, {"ts": 1004, "v": 3.0}, {"ts": 1010, "v": 5.0}]
    res, pts = bucket_timeseries(samples, 10, time_key="ts")
    assert res == 10
    assert pts == [{"ts": 1000, "v": 2.0}, {"ts": 1010, "v": 5.0}]


def test_bucket_max_points_enlarges_resolution():
    samples = [{"t": i, "v": float(i)} for i in range(10000)]
    res, pts = bucket_timeseries(samples, 1)
    assert res == 20
    assert len(pts) <= 500
    assert pts[0]["t"] == 0


@pytest.mark.parametrize(
    "n,max_points", [(1000, 500), (1001, 500), (501, 500), (2500, 100), (10, 3)]
)
def test_bucket_never_exceeds_max(n, max_points):
    samples = [{"t": i, "v": 1.0} for i in range(n)]
    res, pts = bucket_timeseries(samples, 1, max_points=max_points)
    assert len(pts) <= max_points
    assert res >= 1


def test_bucket_unsorted_input():
    samples = [{"t": 10, "v": 2.0}, {"t": 0, "v": 1.0}]
    _, pts = bucket_timeseries(samples, 5)
    assert [p["t"] for p in pts] == [0, 10]


def test_hr_zones():
    raw = [
        {"zoneNumber": 2, "secsInZone": 600.0, "zoneLowBoundary": 110},
        {"zoneNumber": 1, "secsInZone": 300.0, "zoneLowBoundary": 98},
        {"zoneNumber": 3, "secsInZone": None, "zoneLowBoundary": None},
    ]
    out = hr_zone_distribution(raw)
    assert [z["zone"] for z in out] == [1, 2, 3]
    assert out[0] == {"zone": 1, "from_bpm": 98, "minutes": 5.0, "percent": 33.3}
    assert out[1]["percent"] == 66.7
    assert out[2] == {"zone": 3, "from_bpm": None, "minutes": 0.0, "percent": 0.0}


def test_hr_zones_zero_total_and_empty():
    out = hr_zone_distribution([{"zoneNumber": 1, "secsInZone": 0, "zoneLowBoundary": 90}])
    assert out == [{"zone": 1, "from_bpm": 90, "minutes": 0.0, "percent": 0.0}]
    assert hr_zone_distribution([]) == []
    assert hr_zone_distribution(None) == []  # type: ignore[arg-type]
