"""Tool tests over an in-memory FastMCP client with a self-contained stub source."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date
from typing import Any

import pytest
from fastmcp import Client

from garmin_mcp.cache import MemoryCache
from garmin_mcp.config import Settings
from garmin_mcp.errors import GarminAuthError
from garmin_mcp.tools import build_mcp

TODAY = date(2026, 12, 11)

EXPECTED_TOOLS = {
    "list_activities",
    "get_activity",
    "get_activity_timeseries",
    "get_daily_summary",
    "get_sleep",
    "get_hrv",
    "get_body_battery_and_stress",
    "get_resting_hr",
    "get_training_status",
    "get_race_predictions",
    "get_personal_records",
    "get_weekly_summary",
    "get_profile_and_zones",
    "list_planned_workouts",
}
EXPECTED_PROMPTS = {"weekly_analysis", "recovery_check", "form_curve"}

ACTIVITY = {
    "activityId": 2026121001,
    "activityName": "Easy Run",
    "startTimeLocal": "2026-12-10 07:12:33",
    "startTimeGMT": "2026-12-10 06:12:33",
    "activityType": {"typeKey": "running", "parentTypeId": 17},
    "distance": 10012.3,
    "duration": 3120.5,
    "movingDuration": 3101.0,
    "averageSpeed": 3.21,
    "averageHR": 146.0,
    "maxHR": 171.0,
    "elevationGain": 54.0,
    "aerobicTrainingEffect": 3.1,
    "anaerobicTrainingEffect": 0.8,
    "activityTrainingLoad": 112.4,
}


def make_details(n: int = 1200) -> dict[str, Any]:
    keys = [
        "sumElapsedDuration",
        "directHeartRate",
        "directSpeed",
        "directDoubleCadence",
        "directElevation",
        "sumDistance",
    ]
    return {
        "metricDescriptors": [{"metricsIndex": i, "key": k} for i, k in enumerate(keys)],
        "activityDetailMetrics": [
            {"metrics": [float(i), 140.0 + i % 10, 3.2, 172.0, 45.0 + i / 100, i * 3.2]}
            for i in range(n)
        ],
    }


class StubSource:
    """Implements the GarminSource protocol with small CONTRACTS 3.4 shaped payloads."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.fail_with: Exception | None = None

    def _hit(self, name: str) -> None:
        self.calls[name] += 1
        if self.fail_with is not None:
            raise self.fail_with

    async def get_activities_by_date(self, startdate, enddate, activitytype=None):
        self._hit("get_activities_by_date")
        return [ACTIVITY]

    async def get_activity(self, activity_id):
        self._hit("get_activity")
        return {
            "activityId": activity_id,
            "activityName": "Easy Run",
            "activityTypeDTO": {"typeKey": "running"},
            "summaryDTO": {
                "startTimeLocal": "2026-12-10T07:12:33.0",
                "distance": 10012.3,
                "duration": 3120.5,
                "movingDuration": 3101.0,
                "averageSpeed": 3.21,
                "averageHR": 146.0,
                "maxHR": 171.0,
                "averageRunCadence": 172.4,
                "elevationGain": 54.0,
                "trainingEffect": 3.1,
                "activityTrainingLoad": 112.4,
            },
        }

    async def get_activity_splits(self, activity_id):
        self._hit("get_activity_splits")
        return {
            "lapDTOs": [
                {
                    "lapIndex": 1,
                    "distance": 1000.0,
                    "duration": 311.2,
                    "averageSpeed": 3.21,
                    "averageHR": 140.0,
                    "averageRunCadence": 171.0,
                    "elevationGain": 5.0,
                }
            ]
        }

    async def get_activity_hr_in_timezones(self, activity_id):
        self._hit("get_activity_hr_in_timezones")
        return [{"zoneNumber": 1, "secsInZone": 312.0, "zoneLowBoundary": 98}]

    async def get_activity_weather(self, activity_id):
        self._hit("get_activity_weather")
        return {
            "temp": 41,
            "apparentTemp": 36,
            "relativeHumidity": 81,
            "windSpeed": 9,
            "windDirectionCompassPoint": "sw",
            "weatherTypeDTO": {"desc": "Cloudy"},
        }

    async def get_activity_details(self, activity_id, maxchart=2000):
        self._hit("get_activity_details")
        return make_details()

    async def get_user_summary(self, cdate):
        self._hit("get_user_summary")
        return {
            "calendarDate": cdate,
            "totalSteps": 11234,
            "dailyStepGoal": 10000,
            "totalDistanceMeters": 9120,
            "restingHeartRate": 48,
            "averageStressLevel": 28,
            "maxStressLevel": 89,
            "restStressDuration": 24120,
            "highStressDuration": 1200,
            "bodyBatteryHighestValue": 88,
            "bodyBatteryLowestValue": 22,
            "bodyBatteryChargedValue": 61,
            "bodyBatteryDrainedValue": 66,
            "bodyBatteryMostRecentValue": 35,
            "moderateIntensityMinutes": 22,
            "vigorousIntensityMinutes": 41,
            "floorsAscended": 7.0,
        }

    async def get_sleep_data(self, cdate):
        self._hit("get_sleep_data")
        return {
            "dailySleepDTO": {
                "calendarDate": cdate,
                "sleepTimeSeconds": 26400,
                "deepSleepSeconds": 5400,
                "lightSleepSeconds": 14400,
                "remSleepSeconds": 6000,
                "awakeSleepSeconds": 900,
                "sleepStartTimestampLocal": 1765320000000,
                "sleepEndTimestampLocal": 1765347300000,
                "sleepScores": {"overall": {"value": 82, "qualifierKey": "GOOD"}},
            },
            "avgOvernightHrv": 61.0,
            "restingHeartRate": 47,
        }

    async def get_hrv_data(self, cdate):
        self._hit("get_hrv_data")
        return {
            "hrvSummary": {
                "calendarDate": cdate,
                "weeklyAvg": 60,
                "lastNightAvg": 63,
                "lastNight5MinHigh": 88,
                "status": "BALANCED",
                "feedbackPhrase": "HRV_BALANCED_2",
                "baseline": {"balancedLow": 55, "balancedUpper": 68},
            }
        }

    async def get_training_status(self, cdate):
        self._hit("get_training_status")
        return {
            "mostRecentVO2Max": {
                "generic": {"calendarDate": "2026-12-09", "vo2MaxPreciseValue": 52.4}
            },
            "mostRecentTrainingStatus": {
                "latestTrainingStatusData": {
                    "1": {
                        "calendarDate": cdate,
                        "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
                        "primaryTrainingDevice": True,
                        "acuteTrainingLoadDTO": {
                            "dailyTrainingLoadAcute": 612,
                            "dailyTrainingLoadChronic": 540,
                            "acwrStatus": "OPTIMAL",
                            "dailyAcuteChronicWorkloadRatio": 1.1,
                        },
                    }
                }
            },
            "mostRecentTrainingLoadBalance": {
                "metricsTrainingLoadBalanceDTOMap": {
                    "1": {
                        "monthlyLoadAerobicLow": 620.0,
                        "monthlyLoadAerobicHigh": 710.0,
                        "monthlyLoadAnaerobic": 140.0,
                        "trainingBalanceFeedbackPhrase": "BALANCED",
                    }
                }
            },
        }

    async def get_training_readiness(self, cdate):
        self._hit("get_training_readiness")
        return [
            {
                "calendarDate": cdate,
                "timestamp": f"{cdate}T06:02:00.0",
                "score": 74,
                "level": "HIGH",
                "feedbackShort": "WELL_RECOVERED",
                "recoveryTime": 360,
            }
        ]

    async def get_race_predictions(self):
        self._hit("get_race_predictions")
        return {
            "calendarDate": "2026-12-10",
            "time5K": 1305,
            "time10K": 2730,
            "timeHalfMarathon": 6080,
            "timeMarathon": 12950,
        }

    async def get_personal_record(self):
        self._hit("get_personal_record")
        return [
            {
                "typeId": 3,
                "activityId": 2026091401,
                "value": 1290.0,
                "prStartTimeGmtFormatted": "2026-09-14T07:30:00.0",
            }
        ]

    async def get_heart_rate_zones(self):
        self._hit("get_heart_rate_zones")
        return [
            {
                "trainingMethod": "HR_MAX",
                "sport": "DEFAULT",
                "restingHeartRateUsed": 48,
                "lactateThresholdHeartRateUsed": 172,
                "maxHeartRateUsed": 190,
                "zone1Floor": 98,
                "zone2Floor": 117,
                "zone3Floor": 136,
                "zone4Floor": 155,
                "zone5Floor": 174,
            }
        ]

    async def get_user_profile(self):
        self._hit("get_user_profile")
        return {"userData": {"weight": 72500.0, "vo2MaxRunning": 52.0}}

    async def get_lactate_threshold(self):
        self._hit("get_lactate_threshold")
        return {"speed_and_heart_rate": {"speed": 0.3333, "heartRate": 172}}


@pytest.fixture
def settings() -> Settings:
    return Settings(mcp_bearer_token="0123456789abcdef" * 3, garmin_fake=False, max_range_days=30)  # type: ignore[call-arg]


@pytest.fixture
def source() -> StubSource:
    return StubSource()


@pytest.fixture
def mcp(source, settings):
    return build_mcp(source, MemoryCache(), settings, today=lambda: TODAY)


async def call(mcp, name: str, **args: Any) -> dict[str, Any]:
    async with Client(mcp) as client:
        result = await client.call_tool(name, args)
        return result.structured_content or result.data


async def call_error(mcp, name: str, **args: Any) -> str:
    async with Client(mcp) as client:
        result = await client.call_tool(name, args, raise_on_error=False)
        assert result.is_error
        return result.content[0].text


async def test_lists_exactly_the_documented_tools_and_prompts(mcp):
    async with Client(mcp) as client:
        tools = await client.list_tools()
        prompts = await client.list_prompts()
        assert {t.name for t in tools} == EXPECTED_TOOLS
        assert {p.name for p in prompts} == EXPECTED_PROMPTS
        for tool in tools:
            ann = tool.annotations
            assert ann is not None and ann.read_only_hint is True and ann.idempotent_hint is True
            assert ann.open_world_hint is True
            assert tool.description and len(tool.description) > 60
    assert "read-only" in (mcp.instructions or "").lower()


async def test_prompts_render(mcp):
    async with Client(mcp) as client:
        for name, args in [
            ("weekly_analysis", {}),
            ("recovery_check", {}),
            ("form_curve", {"weeks": "8"}),
        ]:
            res = await client.get_prompt(name, args)
            assert res.messages


async def test_list_activities(mcp):
    out = await call(mcp, "list_activities", start_date="2026-12-01", end_date="2026-12-10")
    assert out["count"] == 1 and out["truncated"] is False
    a = out["activities"][0]
    assert a["id"] == 2026121001 and a["date"] == "2026-12-10 07:12"
    assert a["distance_km"] == 10.01 and a["pace"] == "5:10" and a["avg_hr"] == 146
    assert a["training_load"] == 112 and a["type"] == "running"


async def test_get_activity(mcp):
    out = await call(mcp, "get_activity", activity_id=2026121001)
    assert out["summary"]["distance_km"] == 10.01
    assert out["laps"][0]["lap"] == 1 and out["hr_zones"][0]["zone"] == 1
    assert out["weather"]["temp_c"] == 5.0 and out["weather"]["wind_dir"] == "SW"
    assert out["laps_truncated"] is False


async def test_timeseries(mcp):
    out = await call(mcp, "get_activity_timeseries", activity_id=1, resolution_s=1)
    assert out["points"] <= 500 and out["resolution_s"] >= 3
    s = out["series"]
    assert set(s) == {"t_s", "hr", "pace_s_per_km", "cadence_spm", "elevation_m"}
    assert len({len(v) for v in s.values()}) == 1
    assert s["cadence_spm"][0] == 172 and s["pace_s_per_km"][0] == 312


async def test_daily_summary_and_defaults_to_today(mcp):
    out = await call(mcp, "get_daily_summary")
    assert out["date"] == TODAY.isoformat()
    assert out["body_battery"]["high"] == 88
    assert out["intensity_minutes"] == {"moderate": 22, "vigorous": 41, "weighted": 104}


async def test_range_tools(mcp):
    sleep = await call(mcp, "get_sleep", start_date="2026-12-08", end_date="2026-12-10")
    assert len(sleep["nights"]) == 3 and sleep["averages"]["score"] == 82
    assert sleep["nights"][0]["duration"] == "7:20"
    hrv = await call(mcp, "get_hrv", start_date="2026-12-08", end_date="2026-12-10")
    assert hrv["days"][0]["baseline_high_ms"] == 68
    bb = await call(
        mcp, "get_body_battery_and_stress", start_date="2026-12-08", end_date="2026-12-09"
    )
    assert bb["days"][0]["bb_drained"] == 66 and bb["days"][0]["high_stress_min"] == 20
    rhr = await call(mcp, "get_resting_hr", start_date="2026-12-08", end_date="2026-12-09")
    assert rhr["avg"] == 48.0 and len(rhr["days"]) == 2


async def test_status_and_profile_tools(mcp):
    ts = await call(mcp, "get_training_status", date="2026-12-10")
    assert ts["training_status"] == "PRODUCTIVE" and ts["readiness"]["recovery_time_h"] == 6.0
    assert ts["load"]["acwr"] == 1.1 and ts["vo2max"]["running"] == 52.4
    rp = await call(mcp, "get_race_predictions")
    assert rp["predictions"]["5k"] == {"time": "21:45", "pace": "4:21"}
    pr = await call(mcp, "get_personal_records")
    assert pr["records"][0]["record"] == "5 km" and pr["records"][0]["value"] == "21:30"
    prof = await call(mcp, "get_profile_and_zones")
    assert prof["weight_kg"] == 72.5 and prof["lactate_threshold"]["pace"] == "5:00"
    assert prof["hr_zones"]["zones"][4] == {"zone": 5, "from_bpm": 174, "to_bpm": 190}


async def test_weekly_summary(mcp):
    out = await call(mcp, "get_weekly_summary", start_date="2026-12-07", end_date="2026-12-11")
    assert out["activity_type"] == "running"
    assert out["weeks"][0]["week"] == "2026-W50" and out["weeks"][0]["count"] == 1
    assert out["totals"]["count"] == 1


async def test_range_too_long_gives_clear_error(mcp):
    msg = await call_error(mcp, "get_sleep", start_date="2026-10-01", end_date="2026-12-10")
    assert "exceeds the maximum of 30 days" in msg


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_activities", {"start_date": "2026-12-01", "end_date": "2026-12-10", "limit": 0}),
        ("list_activities", {"start_date": "2026-12-01", "end_date": "2026-12-10", "limit": 201}),
        ("list_activities", {"start_date": "12/01/2026", "end_date": "2026-12-10"}),
        ("get_activity_timeseries", {"activity_id": 1, "resolution_s": 601}),
        ("get_activity_timeseries", {"activity_id": 1, "resolution_s": 0}),
        ("get_activity_timeseries", {"activity_id": 1, "metrics": ["hr", "bogus"]}),
        ("get_sleep", {"start_date": "2026-12-10", "end_date": "2026-12-01"}),
        ("get_sleep", {"start_date": "2027-01-01", "end_date": "2027-01-05"}),
    ],
)
async def test_parameter_validation(mcp, source, tool, args):
    await call_error(mcp, tool, **args)
    assert not source.calls


async def test_future_end_is_clamped(mcp, source):
    out = await call(mcp, "get_sleep", start_date="2026-12-10", end_date="2027-01-01")
    assert len(out["nights"]) == 2  # 12-10 and 12-11
    assert source.calls["get_sleep_data"] == 2


async def test_second_call_hits_cache(mcp, source):
    await call(mcp, "get_sleep", start_date="2026-12-01", end_date="2026-12-03")
    await call(mcp, "get_sleep", start_date="2026-12-01", end_date="2026-12-03")
    assert source.calls["get_sleep_data"] == 3
    await call(mcp, "get_activity", activity_id=7)
    await call(mcp, "get_activity", activity_id=7)
    assert source.calls["get_activity"] == 1 and source.calls["get_activity_weather"] == 1
    await call(mcp, "get_race_predictions")
    await call(mcp, "get_race_predictions")
    assert source.calls["get_race_predictions"] == 1


async def test_auth_error_mentions_relogin(mcp, source):
    source.fail_with = GarminAuthError()
    msg = await call_error(mcp, "get_daily_summary", date="2026-12-01")
    assert "re-login" in msg.lower()


async def test_unexpected_error_is_generic(mcp, source, caplog):
    source.fail_with = RuntimeError("secret-token-123 Traceback boom")
    with caplog.at_level(logging.INFO, logger="garmin_mcp.tools"):
        msg = await call_error(mcp, "get_daily_summary", date="2026-12-01")
    assert "secret" not in msg and "Traceback" not in msg and "boom" not in msg
    assert "Internal error" in msg
    lines = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.tools"]
    assert (
        lines and "tool=get_daily_summary status=error error=RuntimeError duration_ms=" in lines[-1]
    )
    assert "2026-12-01" not in lines[-1] and "secret" not in lines[-1]


async def test_ok_log_line_has_no_arguments_or_results(mcp, caplog):
    with caplog.at_level(logging.INFO, logger="garmin_mcp.tools"):
        await call(mcp, "get_daily_summary", date="2026-12-01")
    line = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.tools"][-1]
    assert line.startswith("tool=get_daily_summary status=ok error=- duration_ms=")
    assert "2026" not in line and "11234" not in line
