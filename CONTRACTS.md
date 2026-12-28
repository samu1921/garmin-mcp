# CONTRACTS – internal interfaces

Verified against installed versions (2026-12-13): **garminconnect 0.3.22**, **fastmcp 4.2.9**
(pulls **mcp 2.3.0**), pydantic-settings 2.16, Python 3.12, uv 0.13.

Rules:
- Code, identifiers, comments in English. Python ≥ 3.12, `from __future__ import annotations`.
- `uv run ruff check .` and `uv run pytest` must stay green. Ruff config is in `pyproject.toml`.
- Changing an interface below means updating this file and the tests with it.
- Never log tokens, passwords, or health data (values from Garmin responses).

## 0. Module overview

| Area | Files |
|---|---|
| Settings, errors | `garmin_mcp/config.py`, `garmin_mcp/errors.py` |
| Garmin access | `garmin_mcp/garmin/{source,fake,auth}.py`, `scripts/garmin_login.py`, `tests/fixtures/*` |
| Cache, analytics | `garmin_mcp/cache.py`, `garmin_mcp/analytics.py` |
| Server, tools | `garmin_mcp/server.py`, `garmin_mcp/tools.py`, `garmin_mcp/formatting.py` |
| Workouts (schema, payload, guardrails; no I/O) | `garmin_mcp/workouts.py`, `scripts/capture_workout.py`, `docs/workouts.md` |
| Deployment | `compose.yaml`, `deploy/*`, `.env.example` |

Dependencies are declared in `pyproject.toml` (garminconnect, fastmcp, pydantic-settings, uvicorn;
dev: pytest, pytest-asyncio with `asyncio_mode = "auto"`, ruff).
SQLite: stdlib `sqlite3` + `asyncio.to_thread`.

## 1. Settings – `garmin_mcp/config.py`

`Settings(BaseSettings)`; env var = upper-case field name; reads `.env` if present.

| Env var | Field | Default | Notes |
|---|---|---|---|
| `MCP_BEARER_TOKEN` | `mcp_bearer_token: SecretStr` | **required** | ≥ 32 chars, else ValidationError → server does not start |
| `GARMIN_TOKEN_DIR` | `garmin_token_dir: Path` | `/data/tokens` | contains `garmin_tokens.json` |
| `CACHE_DB_PATH` | `cache_db_path: Path` | `/data/cache/garmin-cache.sqlite3` | |
| `TZ` | `tz: str` | `Europe/Berlin` | validated IANA name; `settings.zoneinfo`, `settings.today()` |
| `LOG_LEVEL` | `log_level: str` | `INFO` | |
| `HOST` / `PORT` | `host`, `port` | `0.0.0.0` / `8000` | |
| `MAX_RANGE_DAYS` | `max_range_days: int` | `90` | inclusive day count limit |
| `GARMIN_WRITE_ENABLED` | `garmin_write_enabled: bool` | `false` | registers the write tools and allows the write methods |
| `GARMIN_FAKE` | `garmin_fake: bool` | `false` | `1/true` → FakeGarminSource |
| `GARMIN_FAKE_DIR` | `garmin_fake_dir: Path \| None` | `None` | fixtures dir, default `Path("tests/fixtures")` relative to CWD |

`get_settings()` returns a cached instance. In tests construct `Settings(mcp_bearer_token="x"*40, ...)` directly.

## 2. Errors – `garmin_mcp/errors.py`

All derive from `GarminMCPError(message: str | None = None)` (`.message` property, user-facing,
must not contain secrets/health data):
`GarminAuthError` (re-login needed), `GarminRateLimitError` (429 after retries),
`GarminUnavailableError` (network/5xx/unknown lib error), `GarminNotFoundError` (404 / unknown id),
`InvalidRangeError` (also a `ValueError`; bad dates, ranges, parameters),
`WorkoutRejectedError` (also a `ValueError`; a guardrail refused a workout or write),
`GarminWriteError` (Garmin refused a write, or its outcome is unknown).

## 3. Garmin access – `garmin_mcp/garmin/`

### 3.1 `GarminSource` Protocol (in `source.py`)

Method names are identical to `garminconnect.Garmin` methods. All async. Dates are ISO
`YYYY-MM-DD` strings. Return value = raw Garmin JSON (no normalisation, no rounding).

```python
async def get_activities_by_date(startdate: str, enddate: str, activitytype: str | None = None) -> list[dict]
async def get_activity(activity_id: int) -> dict
async def get_activity_splits(activity_id: int) -> dict            # {"lapDTOs": [...]}
async def get_activity_hr_in_timezones(activity_id: int) -> list[dict]
async def get_activity_weather(activity_id: int) -> dict | None
async def get_activity_details(activity_id: int, maxchart: int = 2000) -> dict
async def get_user_summary(cdate: str) -> dict
async def get_sleep_data(cdate: str) -> dict
async def get_hrv_data(cdate: str) -> dict | None                  # None when no HRV that day
async def get_training_status(cdate: str) -> dict
async def get_training_readiness(cdate: str) -> list[dict]
async def get_race_predictions() -> dict
async def get_personal_record() -> list[dict]
async def get_heart_rate_zones() -> list[dict]
async def get_user_profile() -> dict
async def get_lactate_threshold() -> dict                          # lib call: get_lactate_threshold(latest=True)
async def get_workouts() -> list[dict]                             # lib call: get_workouts(0, 100, order_by="CREATED_DATE", order_seq="DESC")
async def get_workout_by_id(workout_id: int) -> dict
async def get_scheduled_workouts(year: int, month: int) -> dict    # month 1-12; {"calendarItems": [...]}
# writes
async def upload_workout(payload: dict) -> dict                    # {"workoutId": ...}
async def schedule_workout(workout_id: int, cdate: str) -> dict    # {"workoutScheduleId": ...}
async def delete_workout(workout_id: int) -> None
```

`READ_ONLY_METHODS` (frozenset of the getter names) and `WRITE_METHODS` (frozenset of
`upload_workout`, `schedule_workout`, `delete_workout`) are the whitelist; write methods are only
allowed with `write_enabled`.

Error mapping (both sources): unknown id / HTTP 404 → `GarminNotFoundError`; auth problems →
`GarminAuthError`; 429 after retries → `GarminRateLimitError`; everything else from the lib →
`GarminUnavailableError`. Never leak the original exception text if it might contain tokens.

### 3.2 `LiveGarminSource` (in `source.py`)

```python
class LiveGarminSource:  # implements GarminSource
    def __init__(self, token_dir: Path, *, max_concurrency: int = 3, max_retries: int = 3,
                 backoff_base_s: float = 2.0, client_factory: Callable[[], Any] | None = None,
                 auth_cooldown_s: float = 60.0, rate_limit_cooldown_s: float = 300.0,
                 clock: Callable[[], float] = time.monotonic, write_enabled: bool = False,
                 write_interval_s: float = 2.0, max_writes_per_hour: int = 20) -> None
    async def ensure_logged_in(self) -> None   # optional warm-up; lazily called by every method
```
- Loads **only** tokens: `Garmin()` (no email/password) then `.login(tokenstore=str(token_dir))`
  in `asyncio.to_thread`. Lib 0.3.22 reads `<dir>/garmin_tokens.json` (keys `di_token`,
  `di_refresh_token`, `di_client_id`), refreshes the DI token automatically when it expires and
  **writes refreshed tokens back to the same file itself** (`_persist_tokens`). Missing/invalid
  tokens → `GarminAuthError("Re-Login nötig: scripts/garmin_login.py lokal ausführen …")`.
- Lib exceptions: `GarminConnectAuthenticationError`, `GarminConnectTooManyRequestsError`,
  `GarminConnectNotFoundError` (subclass of `GarminConnectConnectionError`),
  `GarminConnectConnectionError`. Pass `Garmin(retry_attempts=…)` is for 5xx only; 429 fails fast
  in the lib → our own retry with exponential backoff (+ jitter), then `GarminRateLimitError`.
- Every call goes through one private dispatcher that rejects names not in `READ_ONLY_METHODS`
  (or `WRITE_METHODS` with `write_enabled`; raise `PermissionError`) and uses `asyncio.to_thread`, guarded by an `asyncio.Semaphore`
  (`max_concurrency`).
- `client_factory` lets tests inject a fake lib client (no network in tests).
- Writes run one at a time, at least `write_interval_s` apart, at most `max_writes_per_hour`
  (in memory; above it `GarminRateLimitError`). Only 429 is retried. The lib's write methods raise
  a plain `GarminConnectConnectionError` for HTTP errors, so 401/429 are recognised by status code;
  other 4xx → `GarminWriteError` ("rejected, nothing changed"), anything else → `GarminWriteError`
  (outcome unknown).

### 3.3 `FakeGarminSource` (in `fake.py`)

```python
class FakeGarminSource:  # implements GarminSource
    def __init__(self, fixtures_dir: Path | None = None, *, today: date | None = None) -> None
```
- Fixtures: `tests/fixtures/<method_name>.json` (one per protocol method), realistic and
  anonymised, shapes per §3.4. Default dir: `Path("tests/fixtures")` relative to CWD, falling
  back to the repo path next to the package if that does not exist.
- Must return plausible data for **any** requested date: use the fixture as a template, set the
  date fields to the requested date and vary numbers deterministically (seeded by the date).
- Activities: synthesise deterministically for any range – a run on roughly every 2nd day
  (easy runs 6–12 km, a long run 16–24 km on Sundays), plus an occasional cycling activity.
  `activityId` derived from the date (e.g. `int(f"{yyyymmdd}{n:02d}")`), so `get_activity(id)`,
  splits, hr zones, weather and details return data consistent with that activity. Unknown id →
  `GarminNotFoundError`. `activitytype` filter: match `activityType.typeKey == t` or
  `typeKey.endswith("_" + t)` (e.g. `trail_running` matches `running`). Sorted newest first.
- `get_activity_details` must contain ≥ 1500 samples for a 45-min run (≈1 s resolution) so
  downsampling is exercised.
- No network, no randomness beyond date-seeded `random.Random`.
- Workout methods need no fixtures: library and calendar live in memory, preloaded with one
  workout of the owner (id 1001, no prefix) scheduled today. Deleting a workout also removes its
  schedule entries.

### 3.4 Raw shapes (the fields consumers read – fixtures MUST contain them)

Garmin units: distance **m**, duration **s** (floats), speed **m/s**, weight **g**, temps in the
weather endpoint **°F**, `*TimestampLocal`/`*TimestampGMT` in sleep = epoch **ms**,
`startTimeLocal` = `"YYYY-MM-DD HH:MM:SS"`.

```jsonc
// get_activities_by_date -> list of:
{"activityId": 2026121001, "activityName": "Easy Run", "startTimeLocal": "2026-12-10 07:12:33",
 "startTimeGMT": "2026-12-10 06:12:33", "activityType": {"typeKey": "running", "parentTypeId": 17},
 "distance": 10012.3, "duration": 3120.5, "movingDuration": 3101.0, "elapsedDuration": 3150.2,
 "averageSpeed": 3.21, "maxSpeed": 4.4, "averageHR": 146.0, "maxHR": 171.0,
 "averageRunningCadenceInStepsPerMinute": 172.4, "maxRunningCadenceInStepsPerMinute": 186.0,
 "elevationGain": 54.0, "elevationLoss": 52.0, "calories": 690.0,
 "aerobicTrainingEffect": 3.1, "anaerobicTrainingEffect": 0.8, "activityTrainingLoad": 112.4,
 "trainingEffectLabel": "AEROBIC_BASE", "vO2MaxValue": 52.0}

// get_activity
{"activityId": …, "activityName": "…", "activityTypeDTO": {"typeKey": "running"},
 "summaryDTO": {"startTimeLocal": "2026-12-10T07:12:33.0", "distance": …, "duration": …,
   "movingDuration": …, "averageSpeed": …, "maxSpeed": …, "averageHR": …, "maxHR": …,
   "averageRunCadence": 172.4, "maxRunCadence": 186.0, "elevationGain": …, "elevationLoss": …,
   "calories": …, "trainingEffect": 3.1, "anaerobicTrainingEffect": 0.8,
   "activityTrainingLoad": 112.4}}

// get_activity_splits
{"activityId": …, "lapDTOs": [{"lapIndex": 1, "startTimeGMT": "…", "distance": 1000.0,
  "duration": 311.2, "movingDuration": 310.0, "averageSpeed": 3.21, "averageHR": 140.0,
  "maxHR": 150.0, "averageRunCadence": 171.0, "elevationGain": 5.0, "elevationLoss": 4.0}]}

// get_activity_hr_in_timezones -> list of
{"zoneNumber": 1, "secsInZone": 312.0, "zoneLowBoundary": 98}

// get_activity_weather (or null)
{"temp": 41, "apparentTemp": 36, "relativeHumidity": 81, "windSpeed": 9, // °F, %, mph
 "windDirectionCompassPoint": "sw", "weatherTypeDTO": {"desc": "Cloudy"}}

// get_activity_details  (parse with garminconnect.activity_details.parse_activity_detail_metrics)
{"activityId": …, "measurementCount": 6, "metricsCount": 1800,
 "metricDescriptors": [{"metricsIndex": 0, "key": "sumElapsedDuration", "unit": {"key": "second"}},
   {"metricsIndex": 1, "key": "directHeartRate", "unit": {"key": "bpm"}},
   {"metricsIndex": 2, "key": "directSpeed", "unit": {"key": "mps"}},
   {"metricsIndex": 3, "key": "directDoubleCadence", "unit": {"key": "stepsPerMinute"}},
   {"metricsIndex": 4, "key": "directElevation", "unit": {"key": "meter"}},
   {"metricsIndex": 5, "key": "sumDistance", "unit": {"key": "meter"}}],
 "activityDetailMetrics": [{"metrics": [0.0, 98.0, 0.0, 0.0, 45.2, 0.0]}, …]}
 // individual values may be null; directRunCadence (strides/min) may appear instead of
 // directDoubleCadence (steps/min = 2 × directRunCadence); directPower optional.

// get_user_summary
{"calendarDate": "2026-12-10", "totalSteps": 11234, "dailyStepGoal": 10000,
 "totalDistanceMeters": 9120, "totalKilocalories": 2780.0, "activeKilocalories": 820.0,
 "restingHeartRate": 48, "minHeartRate": 45, "maxHeartRate": 172,
 "averageStressLevel": 28, "maxStressLevel": 89,
 "restStressDuration": 24120, "lowStressDuration": 15000, "mediumStressDuration": 5400,
 "highStressDuration": 1200,
 "bodyBatteryHighestValue": 88, "bodyBatteryLowestValue": 22, "bodyBatteryChargedValue": 61,
 "bodyBatteryDrainedValue": 66, "bodyBatteryMostRecentValue": 35,
 "moderateIntensityMinutes": 22, "vigorousIntensityMinutes": 41, "floorsAscended": 7.0}

// get_sleep_data
{"dailySleepDTO": {"calendarDate": "2026-12-10", "sleepTimeSeconds": 26400,
   "deepSleepSeconds": 5400, "lightSleepSeconds": 14400, "remSleepSeconds": 6000,
   "awakeSleepSeconds": 900, "sleepStartTimestampLocal": 1765320000000,
   "sleepEndTimestampLocal": 1765347300000, "averageRespirationValue": 14.2,
   "avgSleepStress": 14.0,
   "sleepScores": {"overall": {"value": 82, "qualifierKey": "GOOD"}}},
 "avgOvernightHrv": 61.0, "restingHeartRate": 47, "hrvStatus": "BALANCED"}
 // "dailySleepDTO" fields may be null on nights without data.

// get_hrv_data (or null)
{"hrvSummary": {"calendarDate": "2026-12-10", "weeklyAvg": 60, "lastNightAvg": 63,
  "lastNight5MinHigh": 88, "status": "BALANCED", "feedbackPhrase": "HRV_BALANCED_2",
  "baseline": {"lowUpper": 52, "balancedLow": 55, "balancedUpper": 68, "markerValue": 0.48}}}

// get_training_status
{"mostRecentVO2Max": {"generic": {"calendarDate": "2026-12-09", "vo2MaxPreciseValue": 52.4,
   "vo2MaxValue": 52.0}},
 "mostRecentTrainingStatus": {"latestTrainingStatusData": {"3412345678": {
   "calendarDate": "2026-12-10", "trainingStatus": 7,
   "trainingStatusFeedbackPhrase": "PRODUCTIVE_1", "primaryTrainingDevice": true,
   "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 612, "dailyTrainingLoadChronic": 540,
     "acwrPercent": 61, "acwrStatus": "OPTIMAL", "dailyAcuteChronicWorkloadRatio": 1.1}}}},
 "mostRecentTrainingLoadBalance": {"metricsTrainingLoadBalanceDTOMap": {"3412345678": {
   "calendarDate": "2026-12-10", "monthlyLoadAerobicLow": 620.0, "monthlyLoadAerobicHigh": 710.0,
   "monthlyLoadAnaerobic": 140.0, "trainingBalanceFeedbackPhrase": "BALANCED",
   "primaryTrainingDevice": true}}}}

// get_training_readiness -> list of
{"calendarDate": "2026-12-10", "timestamp": "2026-12-10T06:02:00.0", "score": 74,
 "level": "HIGH", "feedbackShort": "WELL_RECOVERED", "recoveryTime": 360,  // minutes
 "sleepScore": 82, "hrvWeeklyAverage": 60, "acuteLoad": 612}

// get_race_predictions
{"calendarDate": "2026-12-10", "time5K": 1305, "time10K": 2730, "timeHalfMarathon": 6080,
 "timeMarathon": 12950}  // seconds

// get_personal_record -> list of
{"typeId": 3, "activityId": 2026091401, "activityName": "5K Race",
 "activityType": "running", "value": 1290.0, "prStartTimeGmtFormatted": "2026-09-14T07:30:00.0"}
 // typeId: 1=1 km, 2=1 mile, 3=5 km, 4=10 km, 5=half marathon, 6=marathon (value = seconds);
 // 7=longest run (m); 8=longest ride (m); 9=max total ascent ride (m);
 // 12=most steps day, 13=most steps week, 14=most steps month (count)

// get_heart_rate_zones -> list of
{"trainingMethod": "HR_MAX", "sport": "DEFAULT" | "RUNNING" | "CYCLING",
 "restingHeartRateUsed": 48, "lactateThresholdHeartRateUsed": 172, "maxHeartRateUsed": 190,
 "zone1Floor": 98, "zone2Floor": 117, "zone3Floor": 136, "zone4Floor": 155, "zone5Floor": 174}

// get_user_profile
{"id": 123, "userData": {"gender": "MALE", "weight": 72500.0 /* g */, "height": 180.0,
  "vo2MaxRunning": 52.0, "lactateThresholdHeartRate": 172, "lactateThresholdSpeed": 0.3333,
  "measurementSystem": "metric"}}

// get_lactate_threshold
{"speed_and_heart_rate": {"calendarDate": "2026-11-20", "speed": 0.3333, "heartRate": 172},
 "power": {"functionalThresholdPower": 290}}
 // Garmin stores lactate threshold speed as m/s ÷ 10 (0.3333 → 3.333 m/s ≈ 5:00 /km).

// get_workouts -> list of (steps not included)
{"workoutId": 1001, "workoutName": "…"}
// get_workout_by_id: workout payload as in docs/workouts.md
// get_scheduled_workouts (not yet compared with a real account)
{"calendarItems": [{"id": 5001, "itemType": "workout", "workoutId": 1001,
  "title": "…", "date": "2026-12-10"}]}
```

## 4. Cache – `garmin_mcp/cache.py`

```python
TTL = float | None                     # seconds; None = never expires
TtlSpec = TTL | Callable[[Any], TTL]   # callable receives the fetched value

class Cache(Protocol):
    async def get(self, key: str) -> Any | None          # None on miss/expired
    async def set(self, key: str, value: Any, ttl: TTL) -> None
    async def get_or_fetch(self, key: str, ttl: TtlSpec,
                           fetch_fn: Callable[[], Awaitable[Any]]) -> Any
    async def close(self) -> None

class SQLiteCache:  # implements Cache
    def __init__(self, path: Path) -> None   # creates parent dirs (0o700) + table lazily/at init
class MemoryCache:  # implements Cache (tests / fake mode)
    def __init__(self) -> None

def make_key(method: str, **params: Any) -> str   # deterministic: method + sorted JSON params
TTL_RECENT: float = 900        # today / yesterday
TTL_STATUS: float = 1800       # training status / readiness
TTL_PROFILE: float = 86400     # profile, zones, race predictions, personal records
TTL_HISTORIC: TTL = None       # data older than 2 days never changes
def ttl_for_date(day: date | str | None, today: date) -> TTL
    # day <= today - 2 days → TTL_HISTORIC; today-1, today, future, None → TTL_RECENT
def ttl_for_activity(raw: Any, today: date) -> TTL
    # reads startTimeLocal or summaryDTO.startTimeLocal (either "YYYY-MM-DD HH:MM:SS" or
    # "YYYY-MM-DDTHH:MM:SS.0"); unknown → TTL_RECENT; else ttl_for_date(activity_date)
```
- Values are JSON-serialised. `get_or_fetch` **also caches `None` results** (a historic day
  without data must not be refetched) – internally distinguish "miss" from "cached None".
- Exceptions from `fetch_fn` are propagated and **never cached**.
- Concurrent `get_or_fetch` for the same key should share one fetch (single-flight via
  per-key `asyncio.Lock`) – nice to have.
- Expired rows are treated as misses; opportunistic cleanup is fine. The cache file can contain
  health data → create file with mode 0o600.

## 5. Analytics – `garmin_mcp/analytics.py` (pure functions, no I/O)

```python
def speed_to_pace_s_per_km(speed_mps: float | None) -> float | None   # None if None/<=0.5 m/s
def pace_s_per_km(distance_m: float | None, duration_s: float | None) -> float | None
def format_pace(s_per_km: float | None) -> str | None        # 312.4 -> "5:12" (rounded secs; 59.6 s → next minute)
def format_duration(seconds: float | None) -> str | None     # 3725 -> "1:02:05", 725 -> "12:05"
def iso_week_key(d: date) -> str                             # "2026-W50"
def week_start(d: date) -> date                              # Monday of the ISO week
def weekly_summary(activities: list[dict], start: date, end: date) -> list[dict]
def bucket_timeseries(samples: list[dict[str, float | None]], resolution_s: int,
                      max_points: int = 500, time_key: str = "t") -> tuple[int, list[dict]]
def hr_zone_distribution(zones_raw: list[dict]) -> list[dict]
```
- `weekly_summary`: input = raw Garmin activity dicts (§3.4 list shape). Includes **every** ISO
  week overlapping `[start, end]` (empty weeks with count 0), chronological. Per week:
  `{"week": "2026-W50", "week_start": "2026-12-07", "count": 3, "distance_km": 32.4,
  "duration": "3:05:12", "avg_pace": "5:43", "avg_hr": 148, "training_load": 312,
  "longest_km": 18.2}` – `avg_pace` = Σ moving (fallback: duration) / Σ distance;
  `avg_hr` = duration-weighted mean of `averageHR` (int); load = Σ `activityTrainingLoad` (int);
  km rounded to 1 decimal (`distance_km` 1 decimal); empty week → zeros / `None` for pace & hr.
- `bucket_timeseries`: groups samples into windows of `resolution_s` seconds by `time_key`;
  if that yields > `max_points` buckets, enlarge resolution to `ceil(duration / max_points)`.
  Each output point: `{time_key: bucket_start_int, <other keys>: mean of non-None values or None}`.
  Returns `(effective_resolution_s, points)`. Samples without `time_key` are skipped.
- `hr_zone_distribution`: input §3.4 hr-zones list; output sorted by zone:
  `[{"zone": 1, "from_bpm": 98, "minutes": 5.2, "percent": 11.6}]` (minutes 1 decimal,
  percent of total 1 decimal; zero total → percent 0.0).

## 6. MCP server & tools – `formatting.py`, `tools.py`, `server.py`

### 6.1 Wiring
```python
# tools.py
def build_mcp(source: GarminSource, cache: Cache, settings: Settings,
              today: Callable[[], date] | None = None) -> FastMCP
    # creates FastMCP("garmin-connect", instructions=…, mask_error_details=True),
    # registers tools + prompts (each tool wrapped for error mapping and logging), returns it.
    # The write tools and the write part of the instructions only if settings.garmin_write_enabled;
    # otherwise the instructions say that nothing can be written.
# server.py
def create_app(settings: Settings, source: GarminSource | None = None,
               cache: Cache | None = None) -> Starlette
    # source None → FakeGarminSource(settings.garmin_fake_dir) if settings.garmin_fake
    #               else LiveGarminSource(settings.garmin_token_dir,
    #                                     write_enabled=settings.garmin_write_enabled)
    # cache None  → MemoryCache() if settings.garmin_fake else SQLiteCache(settings.cache_db_path)
    # mcp.http_app(path="/mcp", stateless_http=True, transport="http",
    #              middleware=[BearerAuthMiddleware], host_origin_protection=False)
    # plus GET /health (no auth, returns {"status": "ok"} only)
def main() -> None   # console script `garmin-mcp`; get_settings(), logging setup, uvicorn.run(…,
                     # proxy_headers=True, access_log=False)
```
- Bearer auth: pure ASGI middleware. Every HTTP request except `GET /health` requires
  `Authorization: Bearer <MCP_BEARER_TOKEN>`; compare with `hmac.compare_digest` on bytes;
  otherwise `401` JSON `{"error": "unauthorized"}` with `WWW-Authenticate: Bearer`. Tokens in the
  query string are never accepted.
- Tool errors: `GarminMCPError` → `fastmcp.exceptions.ToolError(err.message)`; any other
  exception → generic `ToolError("Internal error while fetching Garmin data.")` (no stack traces
  to client). Logging: one line per tool call `tool=<name> status=<ok|error> error=<ClassName>
  duration_ms=<n>` – no arguments, no results. Every write attempt is also logged on
  `garmin_mcp.audit` (always INFO): tool, status, error class, name, duration and step count,
  date or workout id; no heart rates. Dry runs and rejected requests are not audit entries. Ensure fastmcp/uvicorn loggers don't print tool
  results or tracebacks with data.
- Read tools are registered with `annotations={"readOnlyHint": True, "idempotentHint": True,
  "openWorldHint": True}`, write tools with `readOnlyHint: False, destructiveHint: False` (delete:
  `True`), `idempotentHint: True, openWorldHint: True`; all with a precise description (Claude selects tools by description:
  say what it returns, units, date-range limit).
- Caching: every source call goes through `cache.get_or_fetch(make_key(method, **params), ttl, fn)`:
  per-day methods → `ttl_for_date(day, today)`; activity-by-id → `lambda v: ttl_for_activity(v, today)`
  (for splits/zones/weather/details use the TTL of the cached `get_activity` result);
  activity list → `ttl_for_date(enddate, today)`; training status/readiness → `TTL_STATUS`
  (historic dates → `TTL_HISTORIC`); profile/zones/lactate/race predictions/PRs → `TTL_PROFILE`.
- Exception: calendar, workout list and workout detail are never cached. The heart-rate check of
  `create_running_workout` uses the cached profile/zones.
- Ranges with per-day endpoints (sleep, hrv, daily summaries) fetch day by day with
  `asyncio.gather` (the live source limits concurrency itself).

### 6.2 Date rules (formatting.py helpers)
`parse_date(s, name) -> date` (strict `YYYY-MM-DD`, else `InvalidRangeError` naming the param);
`resolve_range(start, end, settings) -> tuple[date, date]`: `start > end` → error;
`end` in the future → clamped to today; `start` in the future → error;
`(end - start).days + 1 > max_range_days` → `InvalidRangeError("Range of N days exceeds the
maximum of 90 days – split the request.")`. Optional single dates default to `settings.today()`.

### 6.3 Tools (exact names & parameters; outputs are JSON objects)

Common output rules: metric units in key names (`_km`, `_m`, `_min`, `_ms`, `_bpm` only where
not obvious), distances km with 2 decimals, paces `"m:ss"` per km (key suffix none, e.g.
`"pace": "5:12"` and documented as min/km), durations `"h:mm:ss"`, HR ints, `None` → omit key
or `null` (be consistent: use `null`). No raw Garmin dumps.

| Tool | Params | Output |
|---|---|---|
| `list_activities` | `start_date: str, end_date: str, activity_type: str \| None = None, limit: int = 50` (1–200) | `{"count", "truncated", "activities": [{"id", "date": "YYYY-MM-DD HH:MM", "type", "name", "distance_km", "duration", "pace", "avg_hr", "max_hr", "aerobic_te", "anaerobic_te", "training_load", "elevation_gain_m"}]}` newest first |
| `get_activity` | `activity_id: int` | `{"id","name","type","start","summary":{distance_km,duration,moving_duration,pace,avg_hr,max_hr,avg_cadence_spm,max_cadence_spm,elevation_gain_m,elevation_loss_m,calories,aerobic_te,anaerobic_te,training_load},"laps":[{lap,distance_km,duration,pace,avg_hr,max_hr,cadence_spm,elevation_gain_m}],"hr_zones":[…§5],"weather":{temp_c,feels_like_c,humidity_pct,wind_kmh,wind_dir,condition}\|null}` (max 100 laps + `laps_truncated`) |
| `get_activity_timeseries` | `activity_id: int, metrics: list[str] = ["hr","pace","cadence","elevation"], resolution_s: int = 30` (allowed metrics: hr, pace, cadence, elevation, distance, power; resolution 1–600) | columnar: `{"activity_id","resolution_s"(effective),"points","units":{…},"series":{"t_s":[…],"hr":[…],"pace_s_per_km":[…],"cadence_spm":[…],"elevation_m":[…],"distance_km":[…],"power_w":[…]}}` max 500 points; pace computed from bucket-mean speed, `null` when < 0.5 m/s |
| `get_daily_summary` | `date: str \| None = None` | `{"date","steps","step_goal","distance_km","calories_total","calories_active","resting_hr","min_hr","max_hr","avg_stress","max_stress","body_battery":{"high","low","charged","drained","latest"},"intensity_minutes":{"moderate","vigorous","weighted"},"floors"}` (weighted = moderate + 2×vigorous) |
| `get_sleep` | `start_date: str, end_date: str` | `{"nights":[{"date","sleep_start":"HH:MM","sleep_end":"HH:MM","duration":"h:mm","deep_min","light_min","rem_min","awake_min","score","quality","avg_hrv_ms","avg_respiration","resting_hr","avg_sleep_stress"}],"averages":{"duration","score","avg_hrv_ms"}}` (nights without data omitted; `*TimestampLocal` ms are local wall-clock → format with UTC) |
| `get_hrv` | `start_date: str, end_date: str` | `{"days":[{"date","last_night_avg_ms","last_night_5min_high_ms","weekly_avg_ms","baseline_low_ms","baseline_high_ms","status","feedback"}]}` (baseline_low = balancedLow, baseline_high = balancedUpper) |
| `get_body_battery_and_stress` | `start_date: str, end_date: str` | `{"days":[{"date","bb_high","bb_low","bb_charged","bb_drained","avg_stress","max_stress","high_stress_min","rest_stress_min"}]}` |
| `get_resting_hr` | `start_date: str, end_date: str` | `{"days":[{"date","resting_hr"}],"avg","min","max"}` (from user summaries) |
| `get_training_status` | `date: str \| None = None` | `{"date","training_status","status_feedback","readiness":{"score","level","feedback","recovery_time_h"},"load":{"acute","chronic","acwr","acwr_status"},"load_focus":{"aerobic_low","aerobic_high","anaerobic","feedback"},"vo2max":{"running","date"}}` (device maps: prefer entry with `primaryTrainingDevice: true`, else first; `training_status` = feedback phrase without trailing `_<n>`) |
| `get_race_predictions` | – | `{"date","predictions":{"5k":{"time","pace"},"10k":…,"half_marathon":…,"marathon":…}}` |
| `get_personal_records` | – | `{"records":[{"record":"5 km","value":"21:30","date","activity_id"}]}` (distance types: value as km string, step types: int) |
| `get_weekly_summary` | `start_date: str, end_date: str, activity_type: str = "running"` | `{"activity_type","weeks":[…§5 weekly_summary],"totals":{"count","distance_km","duration"}}` |
| `get_profile_and_zones` | – | `{"max_hr","resting_hr","lactate_threshold":{"hr","pace"},"hr_zones":{"sport","method","zones":[{"zone","from_bpm","to_bpm"}]},"weight_kg","vo2max_running"}` (zones: prefer sport RUNNING, else DEFAULT; zone5 `to_bpm` = max_hr) |
| `list_planned_workouts` | `start_date: str \| None = None, end_date: str \| None = None` (default today, start + 14 days; future allowed; ≤ `MAX_RANGE_DAYS`) | `{"start_date","end_date","count","workouts":[{"schedule_id","workout_id","date","name","created_by_claude"}]}` |

Only with `GARMIN_WRITE_ENABLED` (schema and guardrails: `docs/workouts.md`):

| Tool | Params | Output |
|---|---|---|
| `create_running_workout` | `name: str, steps: list[Step], dry_run: bool = False` | `{"workout_id","already_existed","summary":{"name","estimated_duration","steps":[str]}}`; dry run: `{"dry_run": true,"summary","payload"}` |
| `schedule_workout` | `workout_id: int, date: str, dry_run: bool = False` | `{"workout_id","name","date","schedule_id","already_scheduled"}`; dry run: `{"dry_run": true,"summary":{"workout_id","name","date"},"payload":{"date"}}` (an already planned one is reported as such) |
| `delete_workout` | `workout_id: int, dry_run: bool = False` | `{"workout_id","name","deleted": true}`; dry run: `{"dry_run": true,"summary":{"workout_id","name"},"payload": null}` |

Schedule and delete read the workout first and refuse names without the `[Claude] ` prefix. An
unknown calendar format raises `GarminUnavailableError`. One lock serialises check-then-write.

### 6.4 Prompts (in tools.py)
- `weekly_analysis(week_start: str | None = None)` – analyse one week (activities, load, sleep,
  HRV, recovery) and give concrete recommendations.
- `recovery_check()` – today's readiness from sleep, HRV, resting HR, body battery, training
  status; answer "train hard / easy / rest" with reasoning.
- `form_curve(weeks: int = 12)` – fitness trend over the last N (≤ 12) weeks via
  `get_weekly_summary`, VO2max, race predictions, resting HR / HRV trends.
The prompt texts are in German and name the tools to call.

## 7. Scripts
- `scripts/garmin_login.py`: `uv run python scripts/garmin_login.py [--token-dir DIR]`
  (default `./garmin-tokens`). Prompts e-mail (`input`), password (`getpass`), MFA code via
  `prompt_mfa` callback. Calls `Garmin(email, password, prompt_mfa=…).login(tokenstore=DIR)`
  (lib writes `DIR/garmin_tokens.json`, mode 0600, dir 0700). Prints only the path + success,
  never tokens. Exits non-zero with a clear message on failure. Can also be run without the
  repo: only needs `garminconnect`.
- `scripts/smoke_test.py`: calls the tools over HTTP + checks 401. If the write tools are
  registered, only `create_running_workout` is called, with `dry_run`.
- `scripts/capture_workout.py`: `--token-dir DIR [--id ID]`. Read-only; without `--id` lists
  workouts, with it saves the defining fields to `tests/fixtures/workout_reference.json`.

## 8. Deployment facts (background: DECISIONS.md)
- Compose file: `compose.yaml` at the repo root (`docker compose up -d --build`).
- Container runs as `${APP_UID}:${APP_GID}` (default 10001), `WORKDIR /app`, listens on
  `0.0.0.0:8000`, MCP endpoint **`/mcp`**, health **`GET`/`HEAD /health`** (no auth).
- Volumes: `./data/tokens` (writable – lib persists refreshed tokens) and `./data/cache`.
- Fake mode: `GARMIN_FAKE=1`; image also copies `tests/fixtures` to `/app/tests/fixtures`.
- No published host port; joins the external network **`edge`** created by `deploy/edge/`
  (Caddy) or by hand for another reverse proxy. Container name `garmin-mcp`.
