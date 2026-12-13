"""MCP tools and prompts (CONTRACTS section 6). ``build_mcp`` wires source + cache + settings.

Every tool is a thin async method on ``_Tools``: validate parameters, fetch raw data through
the cache, normalise it with ``garmin_mcp.formatting``. The ``_guard`` wrapper maps errors
(``GarminMCPError`` -> its message, anything else -> a generic message) and logs one line per
call (tool name, status, error class, duration - never arguments or results).

Note: no ``from __future__ import annotations`` here - FastMCP resolves the (locally defined)
``Annotated`` aliases of the tool signatures at registration time.
"""

import asyncio
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from garmin_mcp import cache as cache_mod
from garmin_mcp import formatting as fmt
from garmin_mcp.cache import Cache, make_key
from garmin_mcp.config import Settings
from garmin_mcp.errors import (
    GarminMCPError,
    GarminNotFoundError,
    GarminUnavailableError,
    InvalidRangeError,
)
from garmin_mcp.garmin.source import GarminSource

logger = logging.getLogger("garmin_mcp.tools")

GENERIC_ERROR = "Internal error while fetching Garmin data."

INSTRUCTIONS = (
    "Read-only access to the owner's Garmin Connect data: running/cycling activities (laps, "
    "heart-rate zones, weather, time series), daily summaries, sleep, HRV, body battery, "
    "stress, resting heart rate, training status/readiness, race predictions, personal "
    "records and heart-rate zones. Nothing can be written or changed. Dates are YYYY-MM-DD "
    "in the owner's local timezone; distances are km, paces min/km, durations h:mm:ss. "
    "Start with get_daily_summary / get_training_status for a quick state check, "
    "list_activities to find activity ids, then get_activity for details."
)

_READ_ONLY = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}
_TYPE_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")

ToolFn = Callable[..., Awaitable[dict[str, Any]]]


def _guard(name: str) -> Callable[[ToolFn], ToolFn]:
    """Error mapping + one sanitised log line per call."""

    def decorator(fn: ToolFn) -> ToolFn:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            started = time.perf_counter()
            status, error = "ok", "-"
            try:
                return await fn(*args, **kwargs)
            except ToolError as exc:
                status, error = "error", type(exc).__name__
                raise
            except GarminMCPError as exc:
                status, error = "error", type(exc).__name__
                raise ToolError(exc.message) from None
            except Exception as exc:
                status, error = "error", type(exc).__name__
                raise ToolError(GENERIC_ERROR) from None
            finally:
                logger.info(
                    "tool=%s status=%s error=%s duration_ms=%d",
                    name,
                    status,
                    error,
                    int((time.perf_counter() - started) * 1000),
                )

        return wrapper

    return decorator


class _Tools:
    def __init__(
        self,
        source: GarminSource,
        cache: Cache,
        settings: Settings,
        today: Callable[[], date] | None = None,
    ) -> None:
        self.source = source
        self.cache = cache
        self.settings = settings
        self._today = today or settings.today

    # -- helpers ---------------------------------------------------------------------------
    def today(self) -> date:
        return self._today()

    async def _fetch(self, method: str, ttl: Any, /, **params: Any) -> Any:
        """Cached source call: key = make_key(method, **params)."""
        fn = getattr(self.source, method)
        return await self.cache.get_or_fetch(make_key(method, **params), ttl, lambda: fn(**params))

    def _day_ttl(self, day: date) -> Any:
        return cache_mod.ttl_for_date(day, self.today())

    def _status_ttl(self, day: date) -> Any:
        ttl = cache_mod.ttl_for_date(day, self.today())
        return ttl if ttl is None else cache_mod.TTL_STATUS

    async def _per_day(self, method: str, start: date, end: date) -> list[tuple[date, Any]]:
        days = fmt.iter_days(start, end)
        raws = await asyncio.gather(
            *(self._fetch(method, self._day_ttl(d), cdate=d.isoformat()) for d in days)
        )
        return list(zip(days, raws, strict=True))

    async def _activity(self, activity_id: int) -> tuple[Any, Any]:
        """Fetch the activity (cached) and return ``(raw, ttl)`` for its sub-resources."""
        today = self.today()
        raw = await self._fetch(
            "get_activity", lambda v: cache_mod.ttl_for_activity(v, today), activity_id=activity_id
        )
        return raw, cache_mod.ttl_for_activity(raw, today)

    # -- tools -----------------------------------------------------------------------------
    async def list_activities(
        self,
        start_date: str,
        end_date: str,
        activity_type: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 200:
            raise InvalidRangeError("limit must be between 1 and 200.")
        if activity_type is not None and not _TYPE_RE.match(activity_type):
            raise InvalidRangeError(
                "activity_type must be a Garmin type key such as running, cycling or walking."
            )
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        raws = await self._fetch(
            "get_activities_by_date",
            self._day_ttl(end),
            startdate=start.isoformat(),
            enddate=end.isoformat(),
            activitytype=activity_type,
        )
        return fmt.build_activity_list(raws or [], limit)

    async def get_activity(self, activity_id: int) -> dict[str, Any]:
        detail, ttl = await self._activity(activity_id)

        async def optional(method: str) -> Any:
            try:
                return await self._fetch(method, ttl, activity_id=activity_id)
            except GarminNotFoundError:
                return None

        splits, zones, weather = await asyncio.gather(
            optional("get_activity_splits"),
            optional("get_activity_hr_in_timezones"),
            optional("get_activity_weather"),
        )
        return fmt.normalise_activity(detail, splits, zones, weather)

    async def get_activity_timeseries(
        self,
        activity_id: int,
        metrics: list[str] = fmt.DEFAULT_METRICS,
        resolution_s: int = 30,
    ) -> dict[str, Any]:
        chosen = fmt.validate_metrics(metrics)
        if not 1 <= resolution_s <= 600:
            raise InvalidRangeError("resolution_s must be between 1 and 600 seconds.")
        _, ttl = await self._activity(activity_id)
        details = await self._fetch(
            "get_activity_details", ttl, activity_id=activity_id, maxchart=2000
        )
        return fmt.build_timeseries(activity_id, details, chosen, resolution_s)

    async def get_daily_summary(self, date: str | None = None) -> dict[str, Any]:
        day = fmt.optional_date(date, "date", self.settings, self.today())
        raw = await self._fetch("get_user_summary", self._day_ttl(day), cdate=day.isoformat())
        return fmt.normalise_daily_summary(raw, day)

    async def get_sleep(self, start_date: str, end_date: str) -> dict[str, Any]:
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        return fmt.build_sleep(await self._per_day("get_sleep_data", start, end))

    async def get_hrv(self, start_date: str, end_date: str) -> dict[str, Any]:
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        return fmt.build_hrv(await self._per_day("get_hrv_data", start, end))

    async def get_body_battery_and_stress(self, start_date: str, end_date: str) -> dict[str, Any]:
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        return fmt.build_stress(await self._per_day("get_user_summary", start, end))

    async def get_resting_hr(self, start_date: str, end_date: str) -> dict[str, Any]:
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        return fmt.build_resting_hr(await self._per_day("get_user_summary", start, end))

    async def get_training_status(self, date: str | None = None) -> dict[str, Any]:
        day = fmt.optional_date(date, "date", self.settings, self.today())
        ttl = self._status_ttl(day)
        status, readiness = await asyncio.gather(
            self._fetch("get_training_status", ttl, cdate=day.isoformat()),
            self._fetch("get_training_readiness", ttl, cdate=day.isoformat()),
        )
        return fmt.normalise_training_status(status, readiness, day)

    async def get_race_predictions(self) -> dict[str, Any]:
        raw = await self._fetch("get_race_predictions", cache_mod.TTL_PROFILE)
        return fmt.normalise_race_predictions(raw)

    async def get_personal_records(self) -> dict[str, Any]:
        raw = await self._fetch("get_personal_record", cache_mod.TTL_PROFILE)
        return fmt.normalise_personal_records(raw)

    async def get_weekly_summary(
        self, start_date: str, end_date: str, activity_type: str = "running"
    ) -> dict[str, Any]:
        if not _TYPE_RE.match(activity_type or ""):
            raise InvalidRangeError(
                "activity_type must be a Garmin type key such as running, cycling or walking."
            )
        start, end = fmt.resolve_range(start_date, end_date, self.settings, self.today())
        raws = await self._fetch(
            "get_activities_by_date",
            self._day_ttl(end),
            startdate=start.isoformat(),
            enddate=end.isoformat(),
            activitytype=activity_type,
        )
        return fmt.build_weekly_summary(activity_type, raws or [], start, end)

    async def get_profile_and_zones(self) -> dict[str, Any]:
        async def lactate() -> Any:
            try:
                return await self._fetch("get_lactate_threshold", cache_mod.TTL_PROFILE)
            except (GarminNotFoundError, GarminUnavailableError):
                return None

        zones, profile, lt = await asyncio.gather(
            self._fetch("get_heart_rate_zones", cache_mod.TTL_PROFILE),
            self._fetch("get_user_profile", cache_mod.TTL_PROFILE),
            lactate(),
        )
        return fmt.normalise_profile_and_zones(zones, profile, lt)


def build_mcp(
    source: GarminSource,
    cache: Cache,
    settings: Settings,
    today: Callable[[], date] | None = None,
) -> FastMCP:
    """Create the FastMCP server. ``today`` (optional) overrides ``settings.today`` in tests."""
    mcp = FastMCP("garmin-connect", instructions=INSTRUCTIONS, mask_error_details=True)
    t = _Tools(source, cache, settings, today)
    max_days = settings.max_range_days
    rng = (
        f"Dates are YYYY-MM-DD (owner's local timezone); the range is inclusive and at most "
        f"{max_days} days; an end_date in the future is clamped to today."
    )

    def register(name: str, description: str) -> Callable[[ToolFn], Any]:
        def deco(fn: ToolFn) -> Any:
            return mcp.tool(name=name, description=description, annotations=_READ_ONLY)(
                _guard(name)(fn)
            )

        return deco

    StartDate = Annotated[str, Field(description="First day, YYYY-MM-DD.")]
    EndDate = Annotated[str, Field(description="Last day (inclusive), YYYY-MM-DD.")]
    OptDate = Annotated[
        str | None, Field(description="Day as YYYY-MM-DD; defaults to today when omitted.")
    ]

    @register(
        "list_activities",
        "List recorded activities (runs, rides, walks ...) in a date range, newest first. "
        "Returns per activity: id, local start 'YYYY-MM-DD HH:MM', type key, name, "
        "distance_km, duration (h:mm:ss), pace (min/km), avg/max heart rate (bpm), "
        "aerobic/anaerobic training effect (0-5), training_load and elevation_gain_m. "
        "Use this to find activity ids for get_activity / get_activity_timeseries. "
        f"{rng} activity_type filters by Garmin type key (e.g. running, cycling, walking, "
        "trail_running); limit 1-200 (default 50), 'truncated' tells whether more exist.",
    )
    async def list_activities(
        start_date: StartDate,
        end_date: EndDate,
        activity_type: Annotated[
            str | None, Field(description="Optional type key, e.g. 'running' or 'cycling'.")
        ] = None,
        limit: Annotated[int, Field(description="Max activities to return, 1-200.")] = 50,
    ) -> dict[str, Any]:
        return await t.list_activities(start_date, end_date, activity_type, limit)

    @register(
        "get_activity",
        "Detailed view of ONE activity by id (from list_activities): summary (distance_km, "
        "duration, moving_duration, pace in min/km, heart rate, cadence in steps/min, "
        "elevation gain/loss in m, calories, training effect, training load), per-lap splits "
        "(max 100), time in each heart-rate zone (minutes and percent) and weather "
        "(temp in degC, wind km/h) when available. For second-by-second curves use "
        "get_activity_timeseries instead.",
    )
    async def get_activity(
        activity_id: Annotated[int, Field(description="Garmin activity id.", ge=1, le=2**53)],
    ) -> dict[str, Any]:
        return await t.get_activity(activity_id)

    @register(
        "get_activity_timeseries",
        "Downsampled time series of one activity in columnar form: series.t_s (elapsed "
        "seconds) plus one array per requested metric: hr (bpm), pace (pace_s_per_km, "
        "seconds per km, null when standing), cadence (steps/min), elevation (m), distance "
        "(km), power (W). Allowed metrics: hr, pace, cadence, elevation, distance, power. "
        "resolution_s (1-600, default 30) is the bucket width; it is enlarged automatically "
        "so that at most 500 points are returned (see 'resolution_s' in the result). Use for "
        "pacing, heart-rate drift or cadence analysis within a single activity.",
    )
    async def get_activity_timeseries(
        activity_id: Annotated[int, Field(description="Garmin activity id.", ge=1, le=2**53)],
        metrics: Annotated[
            list[str],
            Field(description="Subset of: hr, pace, cadence, elevation, distance, power."),
        ] = fmt.DEFAULT_METRICS,
        resolution_s: Annotated[int, Field(description="Bucket width in seconds, 1-600.")] = 30,
    ) -> dict[str, Any]:
        return await t.get_activity_timeseries(activity_id, metrics, resolution_s)

    @register(
        "get_daily_summary",
        "All-day summary for one day: steps and step goal, distance_km, calories, resting/min/"
        "max heart rate (bpm), average/max stress (0-100), body battery (high, low, charged, "
        "drained, latest), intensity minutes (moderate, vigorous, weighted = moderate + "
        "2 x vigorous) and floors climbed. Good first call for 'how am I today'. "
        "Today's values are partial until the day ends.",
    )
    async def get_daily_summary(date: OptDate = None) -> dict[str, Any]:
        return await t.get_daily_summary(date)

    @register(
        "get_sleep",
        "Sleep per night for a date range (night is dated by wake-up day): sleep_start/"
        "sleep_end (HH:MM local), duration (h:mm), deep/light/REM/awake minutes, sleep score "
        "(0-100) and quality, overnight HRV (ms), respiration, resting heart rate and sleep "
        f"stress, plus averages. Nights without data are omitted. {rng}",
    )
    async def get_sleep(start_date: StartDate, end_date: EndDate) -> dict[str, Any]:
        return await t.get_sleep(start_date, end_date)

    @register(
        "get_hrv",
        "Overnight heart-rate variability per day: last night's average and 5-minute high "
        "(ms), 7-day average, personal balanced baseline range (baseline_low_ms - "
        "baseline_high_ms), status (e.g. BALANCED, UNBALANCED, LOW) and Garmin's feedback "
        f"code. Days without HRV are omitted. {rng}",
    )
    async def get_hrv(start_date: StartDate, end_date: EndDate) -> dict[str, Any]:
        return await t.get_hrv(start_date, end_date)

    @register(
        "get_body_battery_and_stress",
        "Daily body battery (high, low, charged, drained; 0-100) and stress (average, max; "
        "0-100; minutes of high stress and of rest) for a date range. Use for recovery and "
        f"load-vs-rest trends. {rng}",
    )
    async def get_body_battery_and_stress(
        start_date: StartDate, end_date: EndDate
    ) -> dict[str, Any]:
        return await t.get_body_battery_and_stress(start_date, end_date)

    @register(
        "get_resting_hr",
        "Resting heart rate (bpm) per day for a date range plus average, minimum and maximum. "
        f"A rising trend can indicate fatigue or illness. {rng}",
    )
    async def get_resting_hr(start_date: StartDate, end_date: EndDate) -> dict[str, Any]:
        return await t.get_resting_hr(start_date, end_date)

    @register(
        "get_training_status",
        "Garmin training status for a day: status label (e.g. PRODUCTIVE, MAINTAINING, "
        "OVERREACHING), training readiness (score 0-100, level, feedback, recovery time in "
        "hours), acute/chronic load with acute:chronic ratio (acwr) and its status, 4-week "
        "load focus (aerobic low/high, anaerobic) and latest running VO2max. Use to decide "
        "how hard to train; defaults to today.",
    )
    async def get_training_status(date: OptDate = None) -> dict[str, Any]:
        return await t.get_training_status(date)

    @register(
        "get_race_predictions",
        "Garmin's current race time predictions for 5k, 10k, half marathon and marathon: "
        "finish time (h:mm:ss) and average pace (min/km).",
    )
    async def get_race_predictions() -> dict[str, Any]:
        return await t.get_race_predictions()

    @register(
        "get_personal_records",
        "Personal records: fastest 1 km/mile/5k/10k/half/marathon (h:mm:ss), longest run and "
        "ride (km), max ascent and step records, each with date and activity id.",
    )
    async def get_personal_records() -> dict[str, Any]:
        return await t.get_personal_records()

    @register(
        "get_weekly_summary",
        "Training volume aggregated per ISO week (Mon-Sun) for one activity type: count, "
        "distance_km, duration, average pace (min/km), duration-weighted average heart rate, "
        "total training load and longest activity, plus totals for the whole range. Every "
        "week overlapping the range is listed (empty weeks have count 0). Best tool for "
        f"volume and fitness trends. {rng} activity_type defaults to 'running'.",
    )
    async def get_weekly_summary(
        start_date: StartDate,
        end_date: EndDate,
        activity_type: Annotated[
            str, Field(description="Garmin type key, e.g. running, cycling, walking.")
        ] = "running",
    ) -> dict[str, Any]:
        return await t.get_weekly_summary(start_date, end_date, activity_type)

    @register(
        "get_profile_and_zones",
        "Physiological profile: max and resting heart rate (bpm), lactate threshold (heart "
        "rate and pace in min/km), the five heart-rate zones (from_bpm/to_bpm, running zones "
        "preferred), body weight (kg) and running VO2max. Use to interpret heart rates and "
        "set intensity targets.",
    )
    async def get_profile_and_zones() -> dict[str, Any]:
        return await t.get_profile_and_zones()

    # -- prompts -------------------------------------------------------------------------
    @mcp.prompt(name="weekly_analysis", description="Analyse one training week and give advice.")
    def weekly_analysis(week_start: str | None = None) -> str:
        if week_start:
            fmt.parse_date(week_start, "week_start")
            span = f"die Woche ab {week_start} (7 Tage)"
        else:
            span = "die letzte abgeschlossene Woche (Montag bis Sonntag) und die laufende Woche"
        return (
            f"Analysiere {span} meines Trainings. Rufe dazu auf: list_activities und "
            "get_weekly_summary (Umfang, Pace, Trainingslast im Vergleich zu den Vorwochen), "
            "get_sleep, get_hrv, get_resting_hr und get_body_battery_and_stress für Erholung "
            "und get_training_status für Belastungsstatus. Fasse Umfang, Intensitätsverteilung, "
            "Besonderheiten und Erholungslage zusammen und gib konkrete Empfehlungen für die "
            "nächste Woche (Umfang, harte/lockere Einheiten, Ruhetage). Nenne Zahlen mit Einheit."
        )

    @mcp.prompt(name="recovery_check", description="Today: train hard, easy or rest?")
    def recovery_check() -> str:
        return (
            "Prüfe meine heutige Erholung. Rufe get_daily_summary, get_sleep (letzte 3 Nächte), "
            "get_hrv (letzte 7 Tage), get_resting_hr (letzte 7 Tage), "
            "get_body_battery_and_stress und get_training_status für heute auf. "
            "Beantworte klar: heute hart trainieren, locker trainieren oder pausieren? "
            "Begründe mit Schlafdauer/-score, HRV gegenüber Baseline, Ruhepuls gegenüber "
            "Durchschnitt, Body Battery und Training Readiness; nenne Unsicherheiten."
        )

    @mcp.prompt(name="form_curve", description="Fitness trend over the last N weeks (max 12).")
    def form_curve(weeks: int = 12) -> str:
        n = max(1, min(int(weeks), 12))
        return (
            f"Beurteile meine Formkurve der letzten {n} Wochen. Rufe get_weekly_summary "
            "(Laufumfang, Pace, Last pro Woche), get_training_status (VO2max, Belastung), "
            "get_race_predictions, get_resting_hr und get_hrv für denselben Zeitraum auf. "
            "Der Zeitraum darf höchstens "
            f"{max_days} Tage umfassen - teile ihn sonst auf. Beschreibe Trends bei Umfang, "
            "Fitness (VO2max, Wettkampfprognosen) und Erholung (Ruhepuls, HRV), und schließe "
            "mit einer Einschätzung, ob die Form steigt, stagniert oder fällt."
        )

    return mcp
