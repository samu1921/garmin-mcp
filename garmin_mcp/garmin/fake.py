"""FakeGarminSource: deterministic GarminSource backed by JSON fixtures (tests/dev).

Fixtures (``<fixtures_dir>/<method_name>.json``) act as templates: the fake answers for
*any* date by replacing the template dates and varying the numbers with a
``random.Random`` seeded from the requested date. Activities are synthesised
deterministically for any range (see ``_plans_for_day``); activity ids are
``int(f"{yyyymmdd}{n:02d}")`` so every per-activity endpoint (details, splits, HR zones,
weather) is derived from the same simulated recording and therefore consistent.

Notes / deliberate simplifications:
- ``get_activity_details`` always delivers 1 s resolution; ``maxchart`` is ignored.
- ``get_hrv_data`` returns ``None`` on days whose ordinal is divisible by 29 (to exercise
  the "no HRV that day" path); every other day has data.
- Activities are never generated for days after ``today``; their ids are unknown.
"""

from __future__ import annotations

import calendar
import copy
import json
import math
import random
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from garmin_mcp.errors import GarminNotFoundError, InvalidRangeError

TEMPLATE_DAY = date(2026, 12, 10)
_TZ = ZoneInfo("Europe/Berlin")
_CACHE_SIZE = 128


def _default_fixtures_dir() -> Path:
    relative = Path("tests/fixtures")
    if relative.is_dir():
        return relative
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures"


def _rng(*parts: object) -> random.Random:
    return random.Random(":".join(str(p) for p in parts))  # noqa: S311 - deterministic fake data


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise InvalidRangeError(f"Invalid date: {value!r}") from None


def _vary(node: Any, rng: random.Random, spread: float, skip: frozenset[str] = frozenset()) -> Any:
    """Scale every number in ``node`` by a random factor in ``1 +- spread`` (type preserving)."""
    if isinstance(node, dict):
        return {
            key: value if key in skip else _vary(value, rng, spread, skip)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_vary(item, rng, spread, skip) for item in node]
    if isinstance(node, bool) or not isinstance(node, int | float):
        return node
    factor = 1 + rng.uniform(-spread, spread)
    if isinstance(node, int):
        return max(0, round(node * factor))
    return round(node * factor, 2)


def _replace_strings(node: Any, mapping: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {key: _replace_strings(value, mapping) for key, value in node.items()}
    if isinstance(node, list):
        return [_replace_strings(item, mapping) for item in node]
    if isinstance(node, str):
        for old, new in mapping.items():
            node = node.replace(old, new)
    return node


def _epoch_ms(naive: datetime) -> int:
    """Epoch ms of a *local wall-clock* time (Garmin's ``*TimestampLocal`` convention)."""
    return calendar.timegm(naive.timetuple()) * 1000


# --------------------------------------------------------------------------------------
# Activity simulation
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    activity_id: int
    day: date
    n: int
    kind: str  # easy | trail | long | ride
    name: str
    type_key: str
    type_id: int
    parent_type_id: int
    start_local: datetime
    distance_m: float
    duration_s: float
    hr_avg_target: float
    aerobic_te: float
    anaerobic_te: float
    vo2max: float | None

    @property
    def is_run(self) -> bool:
        return self.kind != "ride"


@dataclass
class _Recording:
    plan: _Plan
    speeds: list[float]
    hr: list[float]
    cadence: list[float | None]
    elevation: list[float]
    cum_distance: list[float]
    avg_hr: float = 0.0
    max_hr: float = 0.0
    avg_cadence: float | None = None
    max_cadence: float | None = None
    max_speed: float = 0.0
    elev_gain: float = 0.0
    elev_loss: float = 0.0
    calories: float = 0.0
    load: float = 0.0
    laps: list[dict[str, float]] = field(default_factory=list)


def _plans_for_day(day: date) -> list[_Plan]:
    rng = _rng("plans", day.isoformat())
    stamp = day.strftime("%Y%m%d")
    plans: list[_Plan] = []
    run_kind: str | None = None
    if day.weekday() == 6:
        run_kind = "long"
    elif day.toordinal() % 2 == 0:
        run_kind = "trail" if rng.random() < 0.12 else "easy"
    if run_kind is not None:
        if run_kind == "long":
            distance = rng.uniform(16000, 24000)
            pace = rng.uniform(310, 345)
            hr_target = rng.uniform(142, 152)
            te = rng.uniform(3.5, 4.3)
            name = "Long Run"
        else:
            distance = rng.uniform(6000, 12000)
            pace = rng.uniform(300, 360) + (20 if run_kind == "trail" else 0)
            hr_target = rng.uniform(138, 150)
            te = rng.uniform(2.5, 3.5)
            name = "Trail Run" if run_kind == "trail" else "Easy Run"
        hour = rng.choice([6, 7, 7, 8, 17, 18])
        start = datetime(day.year, day.month, day.day, hour, rng.randint(0, 59), rng.randint(0, 59))
        distance = round(distance, 1)
        duration = float(int(distance / 1000 * pace))
        plans.append(
            _Plan(
                activity_id=int(f"{stamp}01"),
                day=day,
                n=1,
                kind=run_kind,
                name=name,
                type_key="trail_running" if run_kind == "trail" else "running",
                type_id=1 if run_kind != "trail" else 6,
                parent_type_id=17,
                start_local=start,
                distance_m=distance,
                duration_s=duration,
                hr_avg_target=hr_target,
                aerobic_te=round(te, 1),
                anaerobic_te=round(rng.uniform(0.0, 1.2), 1),
                vo2max=round(52 + rng.uniform(-1, 1)),
            )
        )
    if rng.random() < 0.15:
        distance = round(rng.uniform(25000, 60000), 1)
        speed = rng.uniform(7.0, 9.5)
        hour = rng.choice([9, 10, 16, 17])
        morning = hour < 12
        start = datetime(day.year, day.month, day.day, hour, rng.randint(0, 59), rng.randint(0, 59))
        plans.append(
            _Plan(
                activity_id=int(f"{stamp}02"),
                day=day,
                n=2,
                kind="ride",
                name="Morning Ride" if morning else "Evening Ride",
                type_key="cycling",
                type_id=2,
                parent_type_id=2,
                start_local=start,
                distance_m=distance,
                duration_s=float(int(distance / speed)),
                hr_avg_target=rng.uniform(128, 140),
                aerobic_te=round(rng.uniform(2.2, 3.2), 1),
                anaerobic_te=round(rng.uniform(0.0, 0.5), 1),
                vo2max=None,
            )
        )
    return plans


def _simulate(plan: _Plan) -> _Recording:
    rng = _rng("series", plan.activity_id)
    n = int(plan.duration_s)
    avg = plan.distance_m / n
    ph1, ph2, ph3 = (rng.uniform(0, 2 * math.pi) for _ in range(3))
    raw = []
    for t in range(n):
        ramp = min(1.0, 0.65 + 0.35 * t / 90)
        wobble = (
            1
            + 0.05 * math.sin(2 * math.pi * t / 420 + ph1)
            + 0.03 * math.sin(2 * math.pi * t / 95 + ph2)
        )
        raw.append(max(0.3, avg * ramp * wobble * (1 + rng.gauss(0, 0.012))))
    scale = plan.distance_m / sum(raw)
    speeds = [round(v * scale, 3) for v in raw]
    cum: list[float] = []
    total = 0.0
    for v in speeds:
        total += v
        cum.append(total)
    # Rounding drift: pin the last cumulative value to the planned distance.
    shift = plan.distance_m - cum[-1]
    cum = [c + shift * (i + 1) / n for i, c in enumerate(cum)]

    hr_series: list[float] = []
    hr = rng.uniform(92, 100)
    cadence: list[float | None] = []
    elevation: list[float] = []
    base = rng.uniform(30, 120)
    amp = rng.uniform(8, 25) * (2 if not plan.is_run else 1)
    k1, k2 = rng.uniform(1.0, 2.5), rng.uniform(4.0, 7.0)
    for t, v in enumerate(speeds):
        rel = v / avg
        target = plan.hr_avg_target + 30 * (rel - 1) + 8 * (t / n - 0.5)
        hr += (target - hr) / 25
        hr_series.append(float(round(min(188.0, hr + rng.gauss(0, 0.8)))))
        cadence.append(
            float(round(172 + 40 * (rel - 1) + rng.gauss(0, 1.2))) if plan.is_run else None
        )
        phase = 2 * math.pi * t / n
        elevation.append(
            round(base + amp * math.sin(k1 * phase + ph3) + 0.3 * amp * math.sin(k2 * phase), 1)
        )

    rec = _Recording(plan, speeds, hr_series, cadence, elevation, cum)
    rec.avg_hr = round(sum(hr_series) / n, 1)
    rec.max_hr = float(max(hr_series))
    cads = [c for c in cadence if c is not None]
    if cads:
        rec.avg_cadence = round(sum(cads) / len(cads), 1)
        rec.max_cadence = float(max(cads))
    rec.max_speed = round(max(speeds), 2)
    for a, b in pairwise(elevation):
        if b > a:
            rec.elev_gain += b - a
        else:
            rec.elev_loss += a - b
    rec.elev_gain = round(rec.elev_gain, 1)
    rec.elev_loss = round(rec.elev_loss, 1)
    minutes = plan.duration_s / 60
    rec.calories = round(minutes * (13.0 if plan.is_run else 11.0) * rng.uniform(0.95, 1.05), 1)
    rec.load = round(minutes * max(rec.avg_hr - 100, 5) * 0.045, 1)
    rec.laps = _laps(rec)
    return rec


def _laps(rec: _Recording) -> list[dict[str, float]]:
    """Cut the recording into 1 km laps (last lap = remainder)."""
    n = len(rec.speeds)
    total = rec.plan.distance_m
    boundaries = [0.0]  # lap start times in seconds
    target = 1000.0
    for i, c in enumerate(rec.cum_distance):
        while c >= target and target < total - 1e-6:
            before = rec.cum_distance[i - 1] if i else 0.0
            boundaries.append(i + (target - before) / rec.speeds[i])
            target += 1000.0
    boundaries.append(float(n))
    laps = []
    for index, (t0, t1) in enumerate(pairwise(boundaries)):
        lo, hi = int(t0), min(n, int(t1) + 1)
        window = slice(lo, hi)
        hrs = rec.hr[window]
        cads = [c for c in rec.cadence[window] if c is not None]
        elev = rec.elevation[lo : max(hi, lo + 1)]
        gain = sum(max(0.0, b - a) for a, b in pairwise(elev))
        loss = sum(max(0.0, a - b) for a, b in pairwise(elev))
        dist = 1000.0 if index < len(boundaries) - 2 else round(total - 1000.0 * index, 1)
        duration = round(t1 - t0, 1)
        laps.append(
            {
                "index": index + 1,
                "start_s": t0,
                "distance": dist,
                "duration": duration,
                "speed": round(dist / duration, 3) if duration else 0.0,
                "avg_hr": round(sum(hrs) / len(hrs), 1),
                "max_hr": float(max(hrs)),
                "cadence": round(sum(cads) / len(cads), 1) if cads else 0.0,
                "gain": round(gain, 1),
                "loss": round(loss, 1),
            }
        )
    return laps


# --------------------------------------------------------------------------------------
# The source
# --------------------------------------------------------------------------------------


class FakeGarminSource:
    """Deterministic, network-free ``GarminSource`` (see module docstring)."""

    def __init__(self, fixtures_dir: Path | None = None, *, today: date | None = None) -> None:
        self._dir = Path(fixtures_dir) if fixtures_dir is not None else _default_fixtures_dir()
        self._today = today or date.today()
        self._fixtures: dict[str, Any] = {}
        self._recordings: OrderedDict[int, _Recording] = OrderedDict()
        self._summaries: dict[int, _Recording] = {}  # statistics only, no per-second series
        # Workout library and calendar, kept in memory. One workout belongs to the owner.
        self._workouts: dict[int, dict[str, Any]] = {
            1001: {"workoutId": 1001, "workoutName": "Own Intervals", "workoutSegments": []}
        }
        self._schedules: dict[int, tuple[int, str]] = {5001: (1001, self._today.isoformat())}

    # -- helpers ---------------------------------------------------------------------

    def _fixture(self, name: str) -> Any:
        if name not in self._fixtures:
            path = self._dir / f"{name}.json"
            with path.open(encoding="utf-8") as handle:
                self._fixtures[name] = json.load(handle)
        return copy.deepcopy(self._fixtures[name])

    def _plan(self, activity_id: int) -> _Plan:
        text = str(activity_id)
        if len(text) != 10 or not text.isdigit():
            raise GarminNotFoundError()
        try:
            day = datetime.strptime(text[:8], "%Y%m%d").date()
        except ValueError:
            raise GarminNotFoundError() from None
        if day > self._today:
            raise GarminNotFoundError()
        for plan in _plans_for_day(day):
            if plan.activity_id == int(text):
                return plan
        raise GarminNotFoundError()

    def _recording(self, activity_id: int) -> _Recording:
        """Full recording incl. per-second series (small LRU cache)."""
        plan = self._plan(int(activity_id))
        cached = self._recordings.get(plan.activity_id)
        if cached is None:
            cached = _simulate(plan)
            self._recordings[plan.activity_id] = cached
            self._summaries[plan.activity_id] = replace(
                cached, speeds=[], hr=[], cadence=[], elevation=[], cum_distance=[]
            )
            while len(self._recordings) > _CACHE_SIZE:
                self._recordings.popitem(last=False)
        else:
            self._recordings.move_to_end(plan.activity_id)
        return cached

    def _summary(self, activity_id: int) -> _Recording:
        """Recording statistics and laps only (cheap once an activity was simulated)."""
        plan = self._plan(int(activity_id))
        if plan.activity_id not in self._summaries:
            self._recording(plan.activity_id)
        return self._summaries[plan.activity_id]

    @staticmethod
    def _gmt(plan: _Plan) -> datetime:
        aware = plan.start_local.replace(tzinfo=_TZ)
        return aware.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    def _list_entry(self, template: dict[str, Any], rec: _Recording) -> dict[str, Any]:
        plan = rec.plan
        entry = copy.deepcopy(template)
        rng = _rng("entry", plan.activity_id)
        duration = plan.duration_s
        entry.update(
            {
                "activityId": plan.activity_id,
                "activityName": plan.name,
                "startTimeLocal": plan.start_local.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": self._gmt(plan).strftime("%Y-%m-%d %H:%M:%S"),
                "activityType": {
                    "typeId": plan.type_id,
                    "typeKey": plan.type_key,
                    "parentTypeId": plan.parent_type_id,
                },
                "distance": plan.distance_m,
                "duration": duration,
                "movingDuration": round(duration - rng.uniform(5, 40), 1),
                "elapsedDuration": round(duration + rng.uniform(5, 60), 1),
                "averageSpeed": round(plan.distance_m / duration, 3),
                "maxSpeed": rec.max_speed,
                "averageHR": rec.avg_hr,
                "maxHR": rec.max_hr,
                "averageRunningCadenceInStepsPerMinute": rec.avg_cadence,
                "maxRunningCadenceInStepsPerMinute": rec.max_cadence,
                "elevationGain": rec.elev_gain,
                "elevationLoss": rec.elev_loss,
                "calories": rec.calories,
                "aerobicTrainingEffect": plan.aerobic_te,
                "anaerobicTrainingEffect": plan.anaerobic_te,
                "activityTrainingLoad": rec.load,
                "trainingEffectLabel": "AEROBIC_BASE",
                "vO2MaxValue": float(plan.vo2max) if plan.vo2max is not None else None,
            }
        )
        return entry

    @staticmethod
    def _matches(entry: dict[str, Any], activitytype: str | None) -> bool:
        if not activitytype:
            return True
        key = entry["activityType"]["typeKey"]
        return key == activitytype or key.endswith("_" + activitytype)

    # -- activities --------------------------------------------------------------------

    async def get_activities_by_date(
        self, startdate: str, enddate: str, activitytype: str | None = None
    ) -> list[dict[str, Any]]:
        start, end = _parse_day(startdate), _parse_day(enddate)
        end = min(end, self._today)
        templates = {
            a["activityType"]["typeKey"]: a for a in self._fixture("get_activities_by_date")
        }
        run_template = templates.get("running") or next(iter(templates.values()))
        ride_template = templates.get("cycling") or run_template
        result: list[dict[str, Any]] = []
        day = start
        while day <= end:
            for plan in _plans_for_day(day):
                template = run_template if plan.is_run else ride_template
                entry = self._list_entry(template, self._summary(plan.activity_id))
                if self._matches(entry, activitytype):
                    result.append(entry)
            day += timedelta(days=1)
        result.sort(key=lambda a: a["startTimeLocal"], reverse=True)
        return result

    async def get_activity(self, activity_id: int) -> dict[str, Any]:
        rec = self._summary(activity_id)
        plan = rec.plan
        data = self._fixture("get_activity")
        listing = self._list_entry(self._fixture("get_activities_by_date")[0], rec)
        summary = data["summaryDTO"]
        summary.update(
            {
                "startTimeLocal": plan.start_local.strftime("%Y-%m-%dT%H:%M:%S.0"),
                "startTimeGMT": self._gmt(plan).strftime("%Y-%m-%dT%H:%M:%S.0"),
                "distance": listing["distance"],
                "duration": listing["duration"],
                "movingDuration": listing["movingDuration"],
                "elapsedDuration": listing["elapsedDuration"],
                "averageSpeed": listing["averageSpeed"],
                "maxSpeed": rec.max_speed,
                "averageHR": rec.avg_hr,
                "maxHR": rec.max_hr,
                "averageRunCadence": rec.avg_cadence,
                "maxRunCadence": rec.max_cadence,
                "elevationGain": rec.elev_gain,
                "elevationLoss": rec.elev_loss,
                "calories": rec.calories,
                "trainingEffect": plan.aerobic_te,
                "anaerobicTrainingEffect": plan.anaerobic_te,
                "activityTrainingLoad": rec.load,
            }
        )
        data.update(
            {
                "activityId": plan.activity_id,
                "activityName": plan.name,
                "activityTypeDTO": {
                    "typeId": plan.type_id,
                    "typeKey": plan.type_key,
                    "parentTypeId": plan.parent_type_id,
                },
            }
        )
        return data

    async def get_activity_splits(self, activity_id: int) -> dict[str, Any]:
        rec = self._summary(activity_id)
        data = self._fixture("get_activity_splits")
        template = data["lapDTOs"][0]
        start_gmt = self._gmt(rec.plan)
        laps = []
        for lap in rec.laps:
            item = copy.deepcopy(template)
            started = start_gmt + timedelta(seconds=lap["start_s"])
            item.update(
                {
                    "lapIndex": lap["index"],
                    "startTimeGMT": started.strftime("%Y-%m-%dT%H:%M:%S.0"),
                    "distance": lap["distance"],
                    "duration": lap["duration"],
                    "movingDuration": round(lap["duration"] - 0.5, 1),
                    "averageSpeed": lap["speed"],
                    "averageHR": lap["avg_hr"],
                    "maxHR": lap["max_hr"],
                    "averageRunCadence": lap["cadence"],
                    "elevationGain": lap["gain"],
                    "elevationLoss": lap["loss"],
                }
            )
            laps.append(item)
        data["activityId"] = rec.plan.activity_id
        data["lapDTOs"] = laps
        return data

    async def get_activity_hr_in_timezones(self, activity_id: int) -> list[dict[str, Any]]:
        rec = self._recording(activity_id)
        template = self._fixture("get_activity_hr_in_timezones")
        zones = await self.get_heart_rate_zones()
        by_sport = {z["sport"]: z for z in zones}
        zone_def = by_sport.get("RUNNING" if rec.plan.is_run else "CYCLING") or zones[0]
        floors = [zone_def[f"zone{i}Floor"] for i in range(1, 6)]
        seconds = [0.0] * 5
        for value in rec.hr:
            index = sum(1 for floor in floors[1:] if value >= floor)
            seconds[index] += 1.0
        result = []
        for index in range(5):
            item = copy.deepcopy(template[min(index, len(template) - 1)])
            item.update(
                {
                    "zoneNumber": index + 1,
                    "secsInZone": seconds[index],
                    "zoneLowBoundary": floors[index],
                }
            )
            result.append(item)
        return result

    async def get_activity_weather(self, activity_id: int) -> dict[str, Any] | None:
        plan = self._summary(activity_id).plan
        rng = _rng("weather", plan.activity_id)
        data = self._fixture("get_activity_weather")
        doy = plan.day.timetuple().tm_yday
        temp_c = 10 - 10 * math.cos(2 * math.pi * (doy - 20) / 365) + rng.uniform(-4, 4)
        temp_f = round(temp_c * 9 / 5 + 32)
        wind = rng.randint(2, 15)
        compass = rng.choice(["n", "ne", "e", "se", "s", "sw", "w", "nw"])
        degrees = ["n", "ne", "e", "se", "s", "sw", "w", "nw"].index(compass) * 45
        pk, desc = rng.choice(
            [(1, "Clear"), (2, "Partly Cloudy"), (3, "Cloudy"), (4, "Light Rain"), (5, "Overcast")]
        )
        data.update(
            {
                "issueDate": plan.start_local.strftime("%Y-%m-%dT%H:00:00"),
                "temp": temp_f,
                "apparentTemp": temp_f - rng.randint(0, 6),
                "dewPoint": temp_f - rng.randint(2, 10),
                "relativeHumidity": rng.randint(55, 95),
                "windDirection": degrees,
                "windDirectionCompassPoint": compass,
                "windSpeed": wind,
                "windGust": wind + rng.randint(2, 8),
                "weatherTypeDTO": {"weatherTypePk": pk, "desc": desc},
            }
        )
        return data

    async def get_activity_details(self, activity_id: int, maxchart: int = 2000) -> dict[str, Any]:
        rec = self._recording(activity_id)
        data = self._fixture("get_activity_details")
        index_to_key = {d["metricsIndex"]: d["key"] for d in data["metricDescriptors"]}
        width = max(index_to_key) + 1
        rng = _rng("nulls", rec.plan.activity_id)
        samples = []
        for t in range(len(rec.speeds)):
            values: dict[str, float | None] = {
                "sumElapsedDuration": float(t),
                "directHeartRate": rec.hr[t] if rng.random() > 0.01 else None,
                "directSpeed": rec.speeds[t] if rng.random() > 0.005 else None,
                "directDoubleCadence": rec.cadence[t] if rng.random() > 0.01 else None,
                "directElevation": rec.elevation[t] if rng.random() > 0.005 else None,
                "sumDistance": round(rec.cum_distance[t], 2),
            }
            row: list[float | None] = [None] * width
            for index, key in index_to_key.items():
                row[index] = values.get(key)
            samples.append({"metrics": row})
        data["activityId"] = rec.plan.activity_id
        data["measurementCount"] = len(index_to_key)
        data["metricsCount"] = len(samples)
        data["activityDetailMetrics"] = samples
        return data

    # -- daily health ------------------------------------------------------------------

    async def get_user_summary(self, cdate: str) -> dict[str, Any]:
        day = _parse_day(cdate)
        rng = _rng("user_summary", day.isoformat())
        data = _vary(self._fixture("get_user_summary"), rng, 0.15, frozenset({"dailyStepGoal"}))
        data["calendarDate"] = day.isoformat()
        high = min(100, data["bodyBatteryHighestValue"])
        data["bodyBatteryHighestValue"] = high
        data["bodyBatteryLowestValue"] = min(data["bodyBatteryLowestValue"], high - 20)
        data["bodyBatteryMostRecentValue"] = min(
            max(data["bodyBatteryMostRecentValue"], data["bodyBatteryLowestValue"]), high
        )
        data["minHeartRate"] = min(data["minHeartRate"], data["restingHeartRate"] - 1)
        data["maxStressLevel"] = min(100, data["maxStressLevel"])
        return data

    async def get_sleep_data(self, cdate: str) -> dict[str, Any]:
        day = _parse_day(cdate)
        rng = _rng("sleep", day.isoformat())
        data = self._fixture("get_sleep_data")
        dto = data["dailySleepDTO"]
        deep = round(dto["deepSleepSeconds"] * rng.uniform(0.8, 1.2))
        light = round(dto["lightSleepSeconds"] * rng.uniform(0.85, 1.15))
        rem = round(dto["remSleepSeconds"] * rng.uniform(0.8, 1.2))
        awake = round(dto["awakeSleepSeconds"] * rng.uniform(0.5, 1.6))
        bed = datetime(day.year, day.month, day.day) - timedelta(minutes=60 - rng.randint(0, 90))
        sleep_total = deep + light + rem
        score = min(
            100, max(40, round(dto["sleepScores"]["overall"]["value"] + rng.randint(-14, 12)))
        )
        dto.update(
            {
                "calendarDate": day.isoformat(),
                "sleepTimeSeconds": sleep_total,
                "deepSleepSeconds": deep,
                "lightSleepSeconds": light,
                "remSleepSeconds": rem,
                "awakeSleepSeconds": awake,
                "sleepStartTimestampLocal": _epoch_ms(bed),
                "sleepEndTimestampLocal": _epoch_ms(bed + timedelta(seconds=sleep_total + awake)),
                "averageRespirationValue": round(
                    dto["averageRespirationValue"] + rng.uniform(-1, 1), 1
                ),
                "avgSleepStress": round(dto["avgSleepStress"] * rng.uniform(0.7, 1.4), 1),
            }
        )
        dto["sleepScores"]["overall"]["value"] = score
        dto["sleepScores"]["overall"]["qualifierKey"] = (
            "EXCELLENT"
            if score >= 90
            else "GOOD"
            if score >= 80
            else "FAIR"
            if score >= 60
            else "POOR"
        )
        data["avgOvernightHrv"] = round(data["avgOvernightHrv"] * rng.uniform(0.85, 1.15), 1)
        data["restingHeartRate"] = round(data["restingHeartRate"] + rng.randint(-3, 3))
        return data

    async def get_hrv_data(self, cdate: str) -> dict[str, Any] | None:
        day = _parse_day(cdate)
        if day.toordinal() % 29 == 0:
            return None
        rng = _rng("hrv", day.isoformat())
        data = self._fixture("get_hrv_data")
        summary = data["hrvSummary"]
        for key in ("weeklyAvg", "lastNightAvg", "lastNight5MinHigh"):
            summary[key] = round(summary[key] * rng.uniform(0.88, 1.12))
        summary["calendarDate"] = day.isoformat()
        low, high = summary["baseline"]["balancedLow"], summary["baseline"]["balancedUpper"]
        last = summary["lastNightAvg"]
        summary["status"] = (
            "BALANCED" if low <= last <= high else ("LOW" if last < low else "UNBALANCED")
        )
        return data

    async def get_training_status(self, cdate: str) -> dict[str, Any]:
        day = _parse_day(cdate)
        rng = _rng("training_status", day.isoformat())
        data = self._fixture("get_training_status")
        data = _replace_strings(
            data,
            {
                "2026-12-10": day.isoformat(),
                "2026-12-09": (day - timedelta(days=1)).isoformat(),
            },
        )
        generic = data["mostRecentVO2Max"]["generic"]
        generic["vo2MaxPreciseValue"] = round(
            generic["vo2MaxPreciseValue"] + rng.uniform(-0.8, 0.8), 1
        )
        generic["vo2MaxValue"] = float(round(generic["vo2MaxPreciseValue"]))
        for device in data["mostRecentTrainingStatus"]["latestTrainingStatusData"].values():
            load = device["acuteTrainingLoadDTO"]
            load["dailyTrainingLoadAcute"] = round(
                load["dailyTrainingLoadAcute"] * rng.uniform(0.7, 1.3)
            )
            load["dailyTrainingLoadChronic"] = round(
                load["dailyTrainingLoadChronic"] * rng.uniform(0.9, 1.1)
            )
            ratio = load["dailyTrainingLoadAcute"] / load["dailyTrainingLoadChronic"]
            load["dailyAcuteChronicWorkloadRatio"] = round(ratio, 1)
            load["acwrPercent"] = min(100, round(ratio * 55))
            load["acwrStatus"] = (
                "OPTIMAL" if 0.8 <= ratio <= 1.3 else "HIGH" if ratio > 1.3 else "LOW"
            )
        for device in data["mostRecentTrainingLoadBalance"][
            "metricsTrainingLoadBalanceDTOMap"
        ].values():
            for key in ("monthlyLoadAerobicLow", "monthlyLoadAerobicHigh", "monthlyLoadAnaerobic"):
                device[key] = round(device[key] * rng.uniform(0.85, 1.15), 1)
        return data

    async def get_training_readiness(self, cdate: str) -> list[dict[str, Any]]:
        day = _parse_day(cdate)
        rng = _rng("training_readiness", day.isoformat())
        data = _replace_strings(
            self._fixture("get_training_readiness"), {"2026-12-10": day.isoformat()}
        )
        for item in data:
            score = min(100, max(5, round(item["score"] + rng.randint(-30, 20))))
            item["score"] = score
            item["level"] = (
                "PRIME"
                if score >= 95
                else "HIGH"
                if score >= 75
                else "MODERATE"
                if score >= 50
                else "LOW"
                if score >= 25
                else "POOR"
            )
            item["recoveryTime"] = round(item["recoveryTime"] * rng.uniform(0.3, 1.8))
            item["sleepScore"] = min(100, max(30, item["sleepScore"] + rng.randint(-12, 10)))
            item["hrvWeeklyAverage"] = round(item["hrvWeeklyAverage"] * rng.uniform(0.9, 1.1))
            item["acuteLoad"] = round(item["acuteLoad"] * rng.uniform(0.7, 1.3))
        return data

    # -- profile-like ------------------------------------------------------------------

    async def get_race_predictions(self) -> dict[str, Any]:
        data = self._fixture("get_race_predictions")
        data["calendarDate"] = self._today.isoformat()
        return data

    async def get_personal_record(self) -> list[dict[str, Any]]:
        return self._fixture("get_personal_record")

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]:
        return self._fixture("get_heart_rate_zones")

    async def get_user_profile(self) -> dict[str, Any]:
        return self._fixture("get_user_profile")

    async def get_lactate_threshold(self) -> dict[str, Any]:
        return self._fixture("get_lactate_threshold")

    # -- workouts --------------------------------------------------------------------

    def _workout(self, workout_id: int) -> dict[str, Any]:
        if workout_id not in self._workouts:
            raise GarminNotFoundError()
        return self._workouts[workout_id]

    async def get_workouts(self) -> list[dict[str, Any]]:
        return [
            {"workoutId": i, "workoutName": w["workoutName"]}
            for i, w in sorted(self._workouts.items(), reverse=True)
        ]

    async def get_workout_by_id(self, workout_id: int) -> dict[str, Any]:
        return copy.deepcopy(self._workout(workout_id))

    async def get_scheduled_workouts(self, year: int, month: int) -> dict[str, Any]:
        return {
            "calendarItems": [
                {
                    "id": schedule_id,
                    "itemType": "workout",
                    "workoutId": workout_id,
                    "title": self._workouts[workout_id]["workoutName"],
                    "date": day,
                }
                for schedule_id, (workout_id, day) in self._schedules.items()
                if day.startswith(f"{year:04d}-{month:02d}-")
            ]
        }

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]:
        workout_id = max(self._workouts, default=1000) + 1
        self._workouts[workout_id] = {**copy.deepcopy(payload), "workoutId": workout_id}
        return copy.deepcopy(self._workouts[workout_id])

    async def schedule_workout(self, workout_id: int, cdate: str) -> dict[str, Any]:
        self._workout(workout_id)
        schedule_id = max(self._schedules, default=5000) + 1
        self._schedules[schedule_id] = (workout_id, _parse_day(cdate).isoformat())
        return {"workoutScheduleId": schedule_id, "calendarDate": cdate}

    async def delete_workout(self, workout_id: int) -> None:
        self._workout(workout_id)
        del self._workouts[workout_id]
        self._schedules = {k: v for k, v in self._schedules.items() if v[0] != workout_id}
