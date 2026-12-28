from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from garminconnect import parse_activity_detail_metrics

from garmin_mcp.errors import GarminNotFoundError, InvalidRangeError
from garmin_mcp.garmin.fake import FakeGarminSource
from garmin_mcp.garmin.source import READ_ONLY_METHODS, GarminSource, LiveGarminSource

TODAY = date(2026, 12, 13)  # a Sunday
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def fake() -> FakeGarminSource:
    return FakeGarminSource(FIXTURES, today=TODAY)


def test_protocol_conformance(fake: FakeGarminSource, tmp_path: Path) -> None:
    assert isinstance(fake, GarminSource)
    assert isinstance(LiveGarminSource(tmp_path), GarminSource)


# The fake keeps the workout library and calendar in memory, so these have no fixture.
IN_MEMORY_METHODS = {"get_workouts", "get_workout_by_id", "get_scheduled_workouts"}


def test_fixture_per_method() -> None:
    assert IN_MEMORY_METHODS <= READ_ONLY_METHODS
    for name in READ_ONLY_METHODS - IN_MEMORY_METHODS:
        assert (FIXTURES / f"{name}.json").is_file(), name


def test_default_fixture_dir_works() -> None:
    assert FakeGarminSource()._dir.is_dir()


async def _first_run(fake: FakeGarminSource) -> dict:
    acts = await fake.get_activities_by_date("2026-12-01", "2026-12-13", "running")
    return acts[0]


async def test_activity_list_shape_and_order(fake: FakeGarminSource) -> None:
    acts = await fake.get_activities_by_date("2026-11-01", "2026-12-13")
    assert len(acts) > 15
    starts = [a["startTimeLocal"] for a in acts]
    assert starts == sorted(starts, reverse=True)
    datetime.strptime(starts[0], "%Y-%m-%d %H:%M:%S")
    required = {
        "activityId", "activityName", "startTimeLocal", "startTimeGMT", "activityType", "distance",
        "duration", "movingDuration", "elapsedDuration", "averageSpeed", "maxSpeed", "averageHR",
        "maxHR", "averageRunningCadenceInStepsPerMinute", "maxRunningCadenceInStepsPerMinute",
        "elevationGain", "elevationLoss", "calories", "aerobicTrainingEffect",
        "anaerobicTrainingEffect", "activityTrainingLoad", "trainingEffectLabel", "vO2MaxValue",
    }  # fmt: skip
    for a in acts:
        assert required <= a.keys()
        assert str(a["activityId"]).startswith(a["startTimeLocal"][:10].replace("-", ""))
    # Sundays are long runs of 16-24 km; easy runs 6-12 km
    for a in acts:
        if a["activityType"]["typeKey"].endswith("running"):
            km = a["distance"] / 1000
            if datetime.strptime(a["startTimeLocal"], "%Y-%m-%d %H:%M:%S").weekday() == 6:
                assert 16 <= km <= 24
            else:
                assert 6 <= km <= 12
            pace = a["duration"] / km
            assert 295 <= pace <= 385
    assert any(a["activityType"]["typeKey"] == "cycling" for a in await _wide(fake))


async def _wide(fake: FakeGarminSource) -> list[dict]:
    return await fake.get_activities_by_date("2026-01-01", "2026-12-13")


async def test_activitytype_filter(fake: FakeGarminSource) -> None:
    allacts = await _wide(fake)
    running = await fake.get_activities_by_date("2026-01-01", "2026-12-13", "running")
    keys = {a["activityType"]["typeKey"] for a in allacts}
    assert {"running", "trail_running", "cycling"} <= keys
    assert {a["activityType"]["typeKey"] for a in running} == {"running", "trail_running"}
    cycling = await fake.get_activities_by_date("2026-01-01", "2026-12-13", "cycling")
    assert cycling and all(a["activityType"]["typeKey"] == "cycling" for a in cycling)
    assert await fake.get_activities_by_date("2026-01-01", "2026-12-13", "swimming") == []


async def test_range_edges(fake: FakeGarminSource) -> None:
    assert await fake.get_activities_by_date("2026-12-14", "2026-12-20") == []  # future
    assert await fake.get_activities_by_date("2026-12-10", "2026-12-01") == []
    with pytest.raises(InvalidRangeError):
        await fake.get_activities_by_date("nope", "2026-12-01")


async def test_activity_consistency(fake: FakeGarminSource) -> None:
    entry = await _first_run(fake)
    aid = entry["activityId"]
    act = await fake.get_activity(aid)
    s = act["summaryDTO"]
    assert act["activityId"] == aid and act["activityTypeDTO"]["typeKey"] == "running"
    datetime.strptime(s["startTimeLocal"], "%Y-%m-%dT%H:%M:%S.0")
    assert s["startTimeLocal"].replace("T", " ")[:19] == entry["startTimeLocal"]
    assert s["distance"] == entry["distance"] and s["averageHR"] == entry["averageHR"]
    for key in ("averageRunCadence", "maxRunCadence", "trainingEffect", "activityTrainingLoad"):
        assert key in s

    splits = await fake.get_activity_splits(aid)
    laps = splits["lapDTOs"]
    assert sum(lap["distance"] for lap in laps) == pytest.approx(entry["distance"], abs=0.5)
    assert sum(lap["duration"] for lap in laps) == pytest.approx(entry["duration"], abs=1.0)
    assert [lap["lapIndex"] for lap in laps] == list(range(1, len(laps) + 1))
    assert laps[0]["distance"] == 1000.0
    for key in ("averageHR", "maxHR", "averageRunCadence", "elevationGain", "movingDuration"):
        assert key in laps[0]

    zones = await fake.get_activity_hr_in_timezones(aid)
    assert isinstance(zones, list) and [z["zoneNumber"] for z in zones] == [1, 2, 3, 4, 5]
    assert sum(z["secsInZone"] for z in zones) == pytest.approx(entry["duration"], abs=2)
    assert all("zoneLowBoundary" in z for z in zones)

    weather = await fake.get_activity_weather(aid)
    assert weather is not None
    assert {"temp", "apparentTemp", "relativeHumidity", "windSpeed"} <= weather.keys()
    assert weather["weatherTypeDTO"]["desc"]
    assert -10 < weather["temp"] < 110  # degrees F


async def test_details_timeseries(fake: FakeGarminSource) -> None:
    acts = await fake.get_activities_by_date("2026-11-01", "2026-12-13", "running")
    entry = next(a for a in acts if 2400 <= a["duration"] <= 3300)
    d = await fake.get_activity_details(entry["activityId"])
    assert d["metricsCount"] == len(d["activityDetailMetrics"]) >= 1500
    keys = {m["key"] for m in d["metricDescriptors"]}
    assert {
        "sumElapsedDuration", "directHeartRate", "directSpeed", "directDoubleCadence",
        "directElevation", "sumDistance",
    } <= keys  # fmt: skip
    parsed = parse_activity_detail_metrics(d)
    assert len(parsed) == d["metricsCount"]
    assert [p["sumElapsedDuration"] for p in parsed[:3]] == [0.0, 1.0, 2.0]  # 1 s resolution
    assert any(p["directHeartRate"] is None for p in parsed)  # some nulls
    assert parsed[-1]["sumDistance"] == pytest.approx(entry["distance"], abs=1)
    hrs = [p["directHeartRate"] for p in parsed if p["directHeartRate"] is not None]
    assert sum(hrs) / len(hrs) == pytest.approx(entry["averageHR"], abs=1.0)


async def test_unknown_activity_ids(fake: FakeGarminSource) -> None:
    for bad in (1, 123, 2026121099, 2026121301 + 100, 2027010101, 9999999999, 2026023001):
        for method in (
            fake.get_activity, fake.get_activity_splits, fake.get_activity_hr_in_timezones,
            fake.get_activity_weather, fake.get_activity_details,
        ):  # fmt: skip
            with pytest.raises(GarminNotFoundError):
                await method(bad)


async def test_any_date_and_shapes(fake: FakeGarminSource) -> None:
    for day in ("2019-03-04", "2026-12-10", "2031-07-01"):
        s = await fake.get_user_summary(day)
        assert s["calendarDate"] == day
        for key in (
            "totalSteps", "dailyStepGoal", "totalDistanceMeters", "totalKilocalories",
            "activeKilocalories", "restingHeartRate", "minHeartRate", "maxHeartRate",
            "averageStressLevel", "maxStressLevel", "restStressDuration", "lowStressDuration",
            "mediumStressDuration", "highStressDuration", "bodyBatteryHighestValue",
            "bodyBatteryLowestValue", "bodyBatteryChargedValue", "bodyBatteryDrainedValue",
            "bodyBatteryMostRecentValue", "moderateIntensityMinutes", "vigorousIntensityMinutes",
            "floorsAscended",
        ):  # fmt: skip
            assert key in s
        assert 0 <= s["bodyBatteryLowestValue"] < s["bodyBatteryHighestValue"] <= 100
        assert s["minHeartRate"] < s["restingHeartRate"] < s["maxHeartRate"]

        sleep = await fake.get_sleep_data(day)
        dto = sleep["dailySleepDTO"]
        assert dto["calendarDate"] == day
        assert dto["sleepTimeSeconds"] == (
            dto["deepSleepSeconds"] + dto["lightSleepSeconds"] + dto["remSleepSeconds"]
        )
        start = datetime.fromtimestamp(dto["sleepStartTimestampLocal"] / 1000, tz=None)
        assert 1_000_000_000_000 < dto["sleepEndTimestampLocal"] < 3_000_000_000_000
        assert dto["sleepEndTimestampLocal"] > dto["sleepStartTimestampLocal"]
        assert 0 < dto["sleepScores"]["overall"]["value"] <= 100
        assert "avgOvernightHrv" in sleep and "restingHeartRate" in sleep and start

        ready = await fake.get_training_readiness(day)
        assert isinstance(ready, list) and ready[0]["calendarDate"] == day
        for key in ("score", "level", "feedbackShort", "recoveryTime", "sleepScore", "acuteLoad"):
            assert key in ready[0]

        ts = await fake.get_training_status(day)
        device = next(iter(ts["mostRecentTrainingStatus"]["latestTrainingStatusData"].values()))
        assert device["calendarDate"] == day and device["primaryTrainingDevice"] is True
        assert "dailyTrainingLoadAcute" in device["acuteTrainingLoadDTO"]
        assert ts["mostRecentVO2Max"]["generic"]["vo2MaxValue"]
        balance = next(
            iter(ts["mostRecentTrainingLoadBalance"]["metricsTrainingLoadBalanceDTOMap"].values())
        )
        assert "monthlyLoadAerobicLow" in balance


async def test_hrv(fake: FakeGarminSource) -> None:
    results = [
        await fake.get_hrv_data((date(2026, 1, 1) + timedelta(days=i)).isoformat())
        for i in range(60)
    ]
    assert any(r is None for r in results) and sum(r is not None for r in results) > 50
    r = next(r for r in results if r)
    summary = r["hrvSummary"]
    for key in (
        "weeklyAvg",
        "lastNightAvg",
        "lastNight5MinHigh",
        "status",
        "feedbackPhrase",
        "baseline",
    ):
        assert key in summary
    assert {"balancedLow", "balancedUpper"} <= summary["baseline"].keys()


async def test_profile_like_methods(fake: FakeGarminSource) -> None:
    pred = await fake.get_race_predictions()
    assert {"time5K", "time10K", "timeHalfMarathon", "timeMarathon", "calendarDate"} <= pred.keys()
    prs = await fake.get_personal_record()
    assert sorted(p["typeId"] for p in prs) == [1, 2, 3, 4, 5, 6, 7, 12]
    assert all(
        {"activityId", "value", "activityType", "prStartTimeGmtFormatted"} <= p.keys() for p in prs
    )
    zones = await fake.get_heart_rate_zones()
    assert {z["sport"] for z in zones} == {"DEFAULT", "RUNNING", "CYCLING"}
    assert all(f"zone{i}Floor" in zones[0] for i in range(1, 6))
    profile = await fake.get_user_profile()
    assert profile["userData"]["weight"] > 1000  # grams
    assert "lactateThresholdHeartRate" in profile["userData"]
    lt = await fake.get_lactate_threshold()
    assert lt["speed_and_heart_rate"]["speed"] < 1  # m/s / 10
    assert "functionalThresholdPower" in lt["power"]


async def test_determinism_and_deep_copies(fake: FakeGarminSource) -> None:
    other = FakeGarminSource(FIXTURES, today=TODAY)
    for name, args in [
        ("get_activities_by_date", ("2026-11-01", "2026-12-13")),
        ("get_user_summary", ("2026-05-05",)),
        ("get_sleep_data", ("2026-05-05",)),
        ("get_hrv_data", ("2026-05-05",)),
        ("get_training_status", ("2026-05-05",)),
        ("get_training_readiness", ("2026-05-05",)),
        ("get_race_predictions", ()),
        ("get_personal_record", ()),
    ]:
        a = await getattr(fake, name)(*args)
        assert a == await getattr(fake, name)(*args) == await getattr(other, name)(*args), name
    first = await fake.get_user_profile()
    first["userData"]["weight"] = 1
    assert (await fake.get_user_profile())["userData"]["weight"] != 1
    acts = await fake.get_activities_by_date("2026-12-10", "2026-12-13")
    acts[0]["distance"] = -1
    assert (await fake.get_activities_by_date("2026-12-10", "2026-12-13"))[0]["distance"] > 0
    aid = acts[0]["activityId"]
    d1 = await fake.get_activity_details(aid)
    d1["activityDetailMetrics"].clear()
    assert (await fake.get_activity_details(aid))["activityDetailMetrics"]
    assert await fake.get_activity_splits(aid) == await other.get_activity_splits(aid)
