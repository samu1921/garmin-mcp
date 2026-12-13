"""Unit tests for the normalisers and date rules."""

from __future__ import annotations

from datetime import date

import pytest

from garmin_mcp import formatting as f
from garmin_mcp.config import Settings
from garmin_mcp.errors import InvalidRangeError

TODAY = date(2026, 12, 11)


@pytest.fixture
def settings() -> Settings:
    return Settings(mcp_bearer_token="0123456789abcdef" * 3, max_range_days=90)  # type: ignore[call-arg]


# -- dates -----------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["2026-1-1", "10.12.2026", "2026-13-01", "2026-02-30", "", "x"])
def test_parse_date_rejects_garbage_naming_the_param(bad):
    with pytest.raises(InvalidRangeError, match="start_date"):
        f.parse_date(bad, "start_date")


def test_parse_date_ok():
    assert f.parse_date("2026-12-10", "d") == date(2026, 12, 10)


def test_resolve_range_rules(settings):
    assert f.resolve_range("2026-12-01", "2026-12-10", settings, TODAY) == (
        date(2026, 12, 1),
        date(2026, 12, 10),
    )
    # future end clamped
    assert f.resolve_range("2026-12-01", "2027-02-01", settings, TODAY)[1] == TODAY
    with pytest.raises(InvalidRangeError):
        f.resolve_range("2026-12-10", "2026-12-01", settings, TODAY)
    with pytest.raises(InvalidRangeError, match="future"):
        f.resolve_range("2026-12-12", "2026-12-20", settings, TODAY)


def test_resolve_range_max_days_is_inclusive(settings):
    # 90 days inclusive is fine, 91 is not
    assert f.resolve_range("2026-09-13", "2026-12-11", settings, TODAY)[0] == date(2026, 9, 13)
    with pytest.raises(InvalidRangeError, match=r"Range of 91 days exceeds the maximum of 90 days"):
        f.resolve_range("2026-09-12", "2026-12-11", settings, TODAY)


def test_optional_date_defaults_to_today(settings):
    assert f.optional_date(None, "date", settings, TODAY) == TODAY
    assert f.optional_date("2026-01-02", "date", settings, TODAY) == date(2026, 1, 2)


# -- activities ------------------------------------------------------------------------------
def test_activity_list_item_and_missing_fields():
    item = f.normalise_activity_list_item(
        {
            "activityId": 5,
            "startTimeLocal": "2026-12-10 07:12:33",
            "activityType": {"typeKey": "running"},
            "distance": 10012.3,
            "duration": 3121.0,
            "movingDuration": 3101.0,
            "averageHR": 146.4,
            "elevationGain": 54.4,
            "aerobicTrainingEffect": 3.14,
            "activityTrainingLoad": 112.6,
        }
    )
    assert item["date"] == "2026-12-10 07:12" and item["distance_km"] == 10.01
    assert item["avg_hr"] == 146 and item["aerobic_te"] == 3.1 and item["training_load"] == 113
    assert item["pace"] == "5:10" and item["duration"] == "52:01"
    assert item["max_hr"] is None and item["anaerobic_te"] is None and item["name"] is None
    empty = f.normalise_activity_list_item({})
    assert set(empty) == set(item) and empty["id"] is None and empty["pace"] is None


def test_activity_list_sorted_and_truncated():
    raws = [{"activityId": i, "startTimeLocal": f"2026-12-0{i} 08:00:00"} for i in (1, 3, 2)]
    out = f.build_activity_list(raws, limit=2)
    assert [a["id"] for a in out["activities"]] == [3, 2]
    assert out["truncated"] is True and out["count"] == 2


def test_weather_fahrenheit_and_mph_conversion():
    w = f.normalise_weather(
        {
            "temp": 41,
            "apparentTemp": 32,
            "relativeHumidity": 81,
            "windSpeed": 10,
            "windDirectionCompassPoint": "sw",
            "weatherTypeDTO": {"desc": "Cloudy"},
        }
    )
    assert w == {
        "temp_c": 5.0,
        "feels_like_c": 0.0,
        "humidity_pct": 81,
        "wind_kmh": 16,
        "wind_dir": "SW",
        "condition": "Cloudy",
    }
    assert f.normalise_weather(None) is None
    assert f.normalise_weather({"temp": None})["temp_c"] is None


def test_activity_detail_with_nothing_else():
    out = f.normalise_activity({"activityId": 1, "summaryDTO": None}, None, None, None)
    assert out["id"] == 1 and out["laps"] == [] and out["hr_zones"] == [] and out["weather"] is None
    assert out["summary"]["distance_km"] is None


def test_activity_laps_truncated_to_100():
    laps = {"lapDTOs": [{"lapIndex": i, "distance": 1000.0, "duration": 300.0} for i in range(120)]}
    out = f.normalise_activity({"activityId": 1, "summaryDTO": {}}, laps)
    assert len(out["laps"]) == 100 and out["laps_truncated"] is True
    assert out["laps"][0]["pace"] == "5:00"


# -- timeseries ------------------------------------------------------------------------------
def _details(keys, rows):
    return {
        "metricDescriptors": [{"metricsIndex": i, "key": k} for i, k in enumerate(keys)],
        "activityDetailMetrics": [{"metrics": r} for r in rows],
    }


def test_samples_time_fallback_and_cadence_doubling():
    d = _details(
        ["sumDuration", "directRunCadence", "directHeartRate"],
        [[0.0, 86.0, 120.0], [1.0, None, None]],
    )
    s = f.extract_samples(d)
    assert s[0]["t"] == 0.0 and s[0]["cadence"] == 172.0 and s[0]["hr"] == 120.0
    assert s[1]["cadence"] is None and s[1]["hr"] is None

    d = _details(
        ["sumMovingDuration", "directDoubleCadence", "directRunCadence"], [[5.0, 170.0, 80.0]]
    )
    s = f.extract_samples(d)
    assert s[0]["t"] == 5.0 and s[0]["cadence"] == 170.0  # double cadence wins

    d = _details(["sumElapsedDuration", "sumDuration", "directHeartRate"], [[None, 7.0, 100.0]])
    assert f.extract_samples(d)[0]["t"] == 7.0


def test_build_timeseries_pace_from_mean_speed_and_nulls():
    keys = ["sumElapsedDuration", "directHeartRate", "directSpeed", "sumDistance"]
    rows = [[float(i), 140.0 + i, 3.0 if i < 60 else 0.1, i * 3.0] for i in range(120)]
    out = f.build_timeseries(9, _details(keys, rows), ["hr", "pace", "distance"], 60)
    assert out["activity_id"] == 9 and out["points"] == 2 and out["resolution_s"] == 60
    s = out["series"]
    assert s["t_s"] == [0, 60]
    assert s["pace_s_per_km"] == [333, None]  # 3.0 m/s -> 333 s/km; 0.1 m/s -> null
    assert s["hr"][0] == 170 and s["distance_km"][0] == 0.088
    assert set(out["units"]) == set(s)


def test_build_timeseries_empty_details():
    out = f.build_timeseries(1, {}, ["hr"], 30)
    assert out["points"] == 0 and out["series"] == {"t_s": [], "hr": []}


def test_validate_metrics():
    assert f.validate_metrics(None) == ["hr", "pace", "cadence", "elevation"]
    assert f.validate_metrics(["hr", "hr", "power"]) == ["hr", "power"]
    for bad in (["nope"], []):
        with pytest.raises(InvalidRangeError):
            f.validate_metrics(bad)


# -- health ----------------------------------------------------------------------------------
def test_daily_summary_weighted_intensity_and_missing():
    d = date(2026, 12, 10)
    out = f.normalise_daily_summary(
        {"moderateIntensityMinutes": 22, "vigorousIntensityMinutes": 41}, d
    )
    assert out["intensity_minutes"] == {"moderate": 22, "vigorous": 41, "weighted": 104}
    assert out["date"] == "2026-12-10" and out["steps"] is None
    assert f.normalise_daily_summary(None, d)["intensity_minutes"]["weighted"] is None
    assert f.normalise_daily_summary({"totalDistanceMeters": 9126}, d)["distance_km"] == 9.13


def test_sleep_night_timestamps_are_wall_clock_utc():
    raw = {
        "dailySleepDTO": {
            "calendarDate": "2026-12-10",
            "sleepTimeSeconds": 26400,
            "deepSleepSeconds": 5400,
            "sleepStartTimestampLocal": 1765320000000,  # 2025-12-09 22:40 UTC wall clock
            "sleepEndTimestampLocal": 1765347300000,
            "sleepScores": {"overall": {"value": 82, "qualifierKey": "GOOD"}},
        },
        "avgOvernightHrv": 61.04,
        "restingHeartRate": 47,
    }
    n = f.normalise_sleep_night(raw, date(2026, 12, 10))
    assert n["sleep_start"] == "22:40" and n["sleep_end"] == "06:15"
    assert n["duration"] == "7:20" and n["deep_min"] == 90 and n["light_min"] is None
    assert n["score"] == 82 and n["quality"] == "GOOD" and n["avg_hrv_ms"] == 61.0


def test_sleep_without_data_is_omitted_and_averaged():
    assert f.normalise_sleep_night({"dailySleepDTO": None}, TODAY) is None
    assert f.normalise_sleep_night({"dailySleepDTO": {"sleepTimeSeconds": None}}, TODAY) is None
    assert f.normalise_sleep_night(None, TODAY) is None
    ok = {"dailySleepDTO": {"sleepTimeSeconds": 28800, "sleepScores": {"overall": {"value": 80}}}}
    ok2 = {"dailySleepDTO": {"sleepTimeSeconds": 25200, "sleepScores": {"overall": {"value": 71}}}}
    out = f.build_sleep(
        [(date(2026, 12, 8), ok), (date(2026, 12, 9), None), (date(2026, 12, 10), ok2)]
    )
    assert len(out["nights"]) == 2
    assert out["averages"]["duration"] == "7:30" and out["averages"]["score"] == 76


def test_hrv_day():
    raw = {
        "hrvSummary": {
            "calendarDate": "2026-12-10",
            "lastNightAvg": 63,
            "status": "BALANCED",
            "baseline": {"balancedLow": 55, "balancedUpper": 68},
        }
    }
    d = f.normalise_hrv_day(raw, TODAY)
    assert d["baseline_low_ms"] == 55 and d["baseline_high_ms"] == 68 and d["weekly_avg_ms"] is None
    assert f.normalise_hrv_day(None, TODAY) is None
    assert f.build_hrv([(TODAY, None)]) == {"days": []}


def test_stress_and_resting_hr():
    raw = {"highStressDuration": 1200, "restStressDuration": 24120, "restingHeartRate": 48}
    d = f.normalise_stress_day(raw, TODAY)
    assert d["high_stress_min"] == 20 and d["rest_stress_min"] == 402
    assert f.normalise_stress_day({}, TODAY) is None
    out = f.build_resting_hr(
        [(date(2026, 12, 9), raw), (date(2026, 12, 10), {"restingHeartRate": 51}), (TODAY, {})]
    )
    assert out["min"] == 48 and out["max"] == 51 and out["avg"] == 49.5 and len(out["days"]) == 2
    assert f.build_resting_hr([]) == {"days": [], "avg": None, "min": None, "max": None}


# -- training status -------------------------------------------------------------------------
def test_training_status_picks_primary_device_and_latest_readiness():
    status = {
        "mostRecentTrainingStatus": {
            "latestTrainingStatusData": {
                "1": {"trainingStatusFeedbackPhrase": "STRAINED_2", "primaryTrainingDevice": False},
                "2": {
                    "calendarDate": "2026-12-10",
                    "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
                    "primaryTrainingDevice": True,
                    "acuteTrainingLoadDTO": {
                        "dailyTrainingLoadAcute": 612.4,
                        "acwrStatus": "OPTIMAL",
                    },
                },
            }
        },
        "mostRecentVO2Max": {"generic": {"vo2MaxValue": 52.0}},
    }
    readiness = [
        {"calendarDate": "2026-12-10", "timestamp": "2026-12-10T06:02:00.0", "score": 74,
         "recoveryTime": 360},
        {"calendarDate": "2026-12-10", "timestamp": "2026-12-10T15:30:00.0", "score": 58,
         "level": "MODERATE", "recoveryTime": 900},
        {"calendarDate": "2026-12-09", "timestamp": "2026-12-09T23:00:00.0", "score": 99},
    ]  # fmt: skip
    out = f.normalise_training_status(status, readiness, date(2026, 12, 10))
    assert out["training_status"] == "PRODUCTIVE" and out["status_feedback"] == "PRODUCTIVE_1"
    assert out["readiness"] == {
        "score": 58, "level": "MODERATE", "feedback": None, "recovery_time_h": 15.0,
    }  # fmt: skip
    assert out["load"]["acute"] == 612 and out["load"]["chronic"] is None
    assert out["vo2max"]["running"] == 52.0
    assert out["load_focus"]["feedback"] is None


def test_training_status_empty_input():
    out = f.normalise_training_status(None, None, TODAY)
    assert out["date"] == TODAY.isoformat() and out["training_status"] is None
    assert out["readiness"]["score"] is None


# -- predictions / records -------------------------------------------------------------------
def test_race_predictions():
    out = f.normalise_race_predictions({"calendarDate": "2026-12-10", "time5K": 1305,
                                        "timeHalfMarathon": 6080})  # fmt: skip
    assert out["predictions"]["5k"] == {"time": "21:45", "pace": "4:21"}
    assert out["predictions"]["half_marathon"]["time"] == "1:41:20"
    assert out["predictions"]["marathon"] == {"time": None, "pace": None}


def test_personal_records_types():
    raw = [
        {"typeId": 13, "value": 70211.0, "prStartTimeGmtFormatted": "2026-10-05T00:00:00.0"},
        {"typeId": 7, "activityId": 2, "value": 24100.0},
        {"typeId": 3, "activityId": 1, "value": 1290.0,
         "prStartTimeGmtFormatted": "2026-09-14T07:30:00.0"},
        {"typeId": 99, "value": 5.0},
        {"typeId": 9, "value": 1234.4},
    ]  # fmt: skip
    recs = f.normalise_personal_records(raw)["records"]
    assert [r["record"] for r in recs] == [
        "5 km", "Longest run", "Max total ascent (ride)", "Most steps in a week", "type_99",
    ]  # fmt: skip
    assert recs[0] == {"record": "5 km", "value": "21:30", "date": "2026-09-14", "activity_id": 1}
    assert recs[1]["value"] == "24.10 km" and recs[2]["value"] == "1234 m"
    assert recs[3]["value"] == 70211 and recs[4]["value"] == 5.0
    assert f.normalise_personal_records(None) == {"records": []}


# -- weekly / profile ------------------------------------------------------------------------
def test_weekly_summary_totals():
    acts = [
        {"startTimeLocal": "2026-12-08 07:00:00", "distance": 10000.0, "duration": 3000.0,
         "averageHR": 150.0},
        {"startTimeLocal": "2026-12-10 07:00:00", "distance": 5000.0, "duration": 1500.0,
         "averageHR": 140.0},
    ]  # fmt: skip
    out = f.build_weekly_summary("running", acts, date(2026, 12, 7), date(2026, 12, 11))
    assert out["totals"] == {"count": 2, "distance_km": 15.0, "duration": "1:15:00"}
    assert out["weeks"][0]["count"] == 2
    empty = f.build_weekly_summary("running", [], date(2026, 12, 7), date(2026, 12, 11))
    assert empty["totals"]["count"] == 0 and empty["totals"]["duration"] is None


def test_profile_and_zones_conversions_and_sport_choice():
    zones = [
        {"sport": "DEFAULT", "maxHeartRateUsed": 185, "zone1Floor": 90},
        {"sport": "RUNNING", "trainingMethod": "HR_MAX", "restingHeartRateUsed": 48,
         "lactateThresholdHeartRateUsed": 170, "maxHeartRateUsed": 190, "zone1Floor": 98,
         "zone2Floor": 117, "zone3Floor": 136, "zone4Floor": 155, "zone5Floor": 174},
    ]  # fmt: skip
    profile = {"userData": {"weight": 72450.0, "vo2MaxRunning": 52.04}}
    lact = {"speed_and_heart_rate": {"speed": 0.3333, "heartRate": 172}}
    out = f.normalise_profile_and_zones(zones, profile, lact)
    assert out["hr_zones"]["sport"] == "RUNNING" and out["max_hr"] == 190
    assert out["hr_zones"]["zones"][0] == {"zone": 1, "from_bpm": 98, "to_bpm": 116}
    assert out["hr_zones"]["zones"][4] == {"zone": 5, "from_bpm": 174, "to_bpm": 190}
    assert out["lactate_threshold"] == {"hr": 172, "pace": "5:00"}  # 0.3333 * 10 = 3.333 m/s
    assert out["weight_kg"] == 72.5 and out["vo2max_running"] == 52.0 and out["resting_hr"] == 48


def test_profile_fallbacks_and_empty():
    zones = [
        {
            "sport": "DEFAULT",
            "maxHeartRateUsed": 185,
            "zone1Floor": 90,
            "lactateThresholdHeartRateUsed": 165,
        }
    ]
    out = f.normalise_profile_and_zones(zones, {"userData": {"lactateThresholdSpeed": 0.3}}, None)
    assert out["hr_zones"]["sport"] == "DEFAULT"
    assert out["lactate_threshold"] == {"hr": 165, "pace": "5:33"}
    empty = f.normalise_profile_and_zones(None, None, None)
    assert empty["max_hr"] is None and empty["hr_zones"]["zones"] == []
    assert empty["weight_kg"] is None and empty["lactate_threshold"] == {"hr": None, "pace": None}
