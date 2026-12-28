# DECISIONS

Assumptions and research results. Newest entries are appended at the end.

## Defaults

| Parameter | Value | Where to change |
|---|---|---|
| Hostname | not in the repo (docs use `example.org`) | `GARMIN_MCP_HOST` in the `.env` of the proxy |
| Reverse proxy | Caddy stack in `deploy/edge/`; any other proxy works too | README 4.1 |
| Docker network | `edge` (external) | `compose.yaml`, `deploy/edge/compose.yaml` |
| Time zone | `Europe/Berlin` | `.env` → `TZ` |

## Research (2026-12-13)

### garminconnect 0.3.22
- `garth` is gone; the lib has its own client (`garminconnect.client`) with a mobile SSO flow
  on `curl_cffi` 0.17.
- Token store: `Garmin().login(tokenstore=<dir or .json path>)`. A directory resolves to
  `<dir>/garmin_tokens.json` containing `{"di_token", "di_refresh_token", "di_client_id"}`.
  Written with mode 0600 inside a 0700 dir; **symlinked paths are rejected** (unless owned by
  root) – relevant for Docker: use a plain bind mount/volume, no symlinks.
- Refresh: the DI access token is refreshed automatically shortly before expiry using the
  refresh token, and the lib **writes the refreshed tokens back to the token store path itself**
  (`_persist_tokens`). → The token volume must be writable for the container user.
- Login without credentials but with a valid token store works (no password on the server).
  Old garth-format token dirs (`oauth1_token.json`/`oauth2_token.json`) are explicitly rejected.
- MFA: `Garmin(email, password, prompt_mfa=callable)` or `return_on_mfa=True` + `resume_login()`.
- Exceptions: `GarminConnectAuthenticationError`, `GarminConnectTooManyRequestsError`,
  `GarminConnectConnectionError` (+ subclasses `GarminConnectNotFoundError`,
  `GarminConnectConsentRequiredError`). The lib retries 5xx itself (`retry_attempts`), 429
  fails fast → we add our own backoff for 429.
- All getters used are present (see CONTRACTS.md §3.1). Mapping of requested tools to lib calls:

| Tool | Lib methods |
|---|---|
| list_activities / get_weekly_summary | `get_activities_by_date` |
| get_activity | `get_activity`, `get_activity_splits`, `get_activity_hr_in_timezones`, `get_activity_weather` |
| get_activity_timeseries | `get_activity_details` + `activity_details.parse_activity_detail_metrics` |
| get_daily_summary, get_body_battery_and_stress, get_resting_hr | `get_user_summary` (per day) |
| get_sleep | `get_sleep_data` (per day) |
| get_hrv | `get_hrv_data` (per day) |
| get_training_status | `get_training_status`, `get_training_readiness` |
| get_race_predictions | `get_race_predictions` |
| get_personal_records | `get_personal_record` |
| get_profile_and_zones | `get_heart_rate_zones`, `get_user_profile`, `get_lactate_threshold` |

  Nothing from the requested tool list is missing in 0.3.22.
- Range endpoints exist too (`get_sleep_daily`, `get_hrv_data_range`, `get_rhr_daily`,
  `get_daily_stress_stats`, `get_daily_body_battery_stats` …), but their response shapes are
  undocumented and could not be verified without an account. **Decision:** use the well-known
  per-day endpoints and cache every day separately (historic days forever). First request for
  90 days costs up to 90 calls (concurrency-limited to 3), afterwards it is free. One
  `get_user_summary` per day serves three tools (daily summary, body battery/stress, RHR).

### FastMCP 4.2.9 / mcp 2.3.0
- `FastMCP.http_app(path="/mcp", stateless_http=True, transport="http", middleware=[…])`
  returns a Starlette app; `@mcp.custom_route("/health", methods=["GET"])` for health.
- Auth: FastMCP's `AuthProvider`s are OAuth/JWT oriented and would advertise OAuth metadata.
  **Decision:** plain ASGI bearer middleware with `hmac.compare_digest`, `/health` exempt.
- DNS-rebinding host/origin protection exists (`host_origin_protection`), default off when not
  on loopback. **Decision:** keep it off – every request needs the bearer token which a browser
  doing DNS rebinding cannot know; enabling it behind a proxy just adds a 421 failure mode.
- Tool errors: raise `fastmcp.exceptions.ToolError`; `mask_error_details=True` hides other
  exceptions' text.

### Claude custom connectors
- Official docs (claude.com/docs/connectors/custom/remote-mcp) describe adding an API key /
  bearer token as a **request header** in the "Add custom connector" dialog; the value is sent
  verbatim, so it must be entered as `Bearer <token>`. Some sources say the header field is
  still in beta / not visible for every account. Tokens must not go into the URL (MCP spec).
  → README documents the header approach and the fallbacks (Claude Code
  `claude mcp add --transport http … --header`, Claude Desktop via `mcp-remote`).

## Design decisions
- Added `GarminNotFoundError` for unknown activity ids.
- Protocol method names = lib method names → whitelist is trivial and auditable.
- Dates are passed as ISO strings through the whole stack (cache keys stay simple).
- Activity-by-id TTL is derived from the activity's own start date after the first fetch.
- Fake mode uses an in-memory cache; fixtures are shipped in the image (`/app/tests/fixtures`)
  so the container can be smoke-tested without Garmin.
- Weather temps from Garmin are °F and wind mph → converted to °C / km/h.
- Lactate threshold speed is stored by Garmin as m/s ÷ 10 – assumption from community
  reports (see open points).
- `restingHeartRate` etc. come from per-day summaries rather than the separate RHR endpoint.

## Implementation notes
- **Lib type hints vs. payloads:** `get_personal_record` and `get_activity_hr_in_timezones` are
  typed `-> dict` in 0.3.22 but are treated as lists (as Garmin delivers them per community
  knowledge).
- `get_activities_by_date` paginates internally (20 per page); `get_personal_record` needs the
  display name loaded at login (happens automatically).
- A 429/427 during login is mapped to `GarminRateLimitError`; connection errors during login to
  `GarminUnavailableError`; only real auth errors ask for a re-login.
- Bearer scheme is matched case-sensitively (`Bearer `); `bearer`/`BEARER` → 401. claude.ai sends
  the header verbatim, so the README tells the user to type `Bearer <token>`.
- `tools.py` intentionally has no `from __future__ import annotations` (FastMCP must resolve the
  `Annotated` parameter aliases at registration time).
- Error mapping and the one-line access log are a wrapper (`_guard`) around each tool instead of a
  FastMCP middleware; fastmcp's own logger is set to WARNING and tracebacks are stripped.
- Weather / splits / HR zones / lactate threshold are optional: `GarminNotFoundError` → `null`.
- Timeseries: buckets anchored at the first sample; resolution is enlarged automatically so that
  at most 500 points are returned. `distance_km` in timeseries uses 3 decimals.
- Fake source: `today` = server timezone date at startup; 1-s detail resolution; HRV missing on
  every 29th day to exercise `null` handling.
- Docker: uv's build cache could reuse a stale wheel of the same project version → the project
  install uses `--reinstall-package garmin-mcp`.
- Verified: the HTTP smoke test (`scripts/smoke_test.py`) passes locally and against the hardened container (read-only rootfs, cap_drop ALL, uid 10001,
  healthcheck `healthy`); live mode without token file answers with the re-login message; cache
  DB files are created with mode 0600.

## Open points
1. The smoke test passes against a real account (every tool returns data), but individual values
   were not compared field by field with the Garmin Connect app. The formatters are defensive
   (missing fields → `null`).
2. Lactate threshold speed factor (÷10) – still to be compared with the Garmin Connect app.
3. claude.ai "request header" field for custom connectors may not be visible for every account
   (beta). Fallbacks documented in README.

## Security review – findings and handling
No critical/high findings. Auth bypass probes (path tricks, query token, header variants,
websocket, default fastmcp routes) all returned 401/404; read-only whitelist verified against
the lib source (all 16 methods are GETs via `connectapi`).

| # | Finding | Handling |
|---|---|---|
| M-1 | `LOG_LEVEL=DEBUG` let `sse_starlette` log full tool results | **Fixed:** root logger never below INFO; DEBUG only for `garmin_mcp.*`; sse_starlette, garminconnect, curl_cffi, httpx2, asyncio … capped at WARNING. Verified: DEBUG run logs no data. |
| M-2 | No circuit breaker: dead token / 429 × 90 parallel day calls → hundreds of upstream requests | **Fixed:** shared 429 backoff; after auth failure 60 s / after exhausted 429 retries 300 s fail-fast cooldown; failed login is attempted once for all queued callers (tests added). |
| L-1 | Weak 32-char tokens accepted | **Fixed:** ≥ 10 distinct characters required. |
| L-2 | Unbounded `activity_id`; unbounded cache growth | `activity_id` bounded to 1…2^53. Cache size cap **not** implemented (single trusted user; open point). |
| L-3 | Pydantic validation errors echo the caller's own input | Accepted (only the caller's own input, no internals). |
| L-4 | Real token in smoke-test query string / shell history in README | **Fixed:** dummy token for the query check; README reads tokens from a 0600 file. |
| L-5 | Shared `proxy` network; base images not digest-pinned; no CPU limit | `cpus: 1.0` added. Digest pinning and a dedicated network left as open points (network must be shared with the existing proxy anyway). |
| L-6 | Proxy path matchers too broad (`/mcp*`), no body limit in Caddy | **Fixed:** Caddy `path /mcp /mcp/*` + `request_body max_size 1MB`, nginx `location = /mcp`. |
| Info | `HEAD /health` returned 401 | **Fixed:** GET and HEAD allowed on /health. |

Further open points from the review: pin base images by digest; consider an LRU cap for the
SQLite cache; the bearer token is visible via `docker inspect` to anyone with Docker access on
the server (inherent to env-based config).

## Deployment: reverse proxy as a separate stack
- The proxy (`deploy/edge/`) is its own compose project: it is the only container publishing
  80/443 and can serve further apps, one hostname and one file in `config/sites/` per app. An
  existing reverse proxy can be used instead.
- The garmin-mcp hostname exposes only `/mcp`, `/mcp/*` and `/health`; everything else is 404.
- The config is mounted as a directory, because editors replace files (new inode) and a single-file
  bind mount would not notice. Compose refuses to start if the hostname is empty.
- garmin-mcp runs with the UID/GID of its own system user (`APP_UID`/`APP_GID` in `.env`), so `data/`
  simply belongs to that user. `compose.yaml` sits in the repo root so that `.env` interpolation
  works with a plain `docker compose up -d`.
- Let's Encrypt limits new certificates per registered domain, which provider hostnames share among
  all customers. Caddy falls back to ZeroSSL only if an e-mail address is configured (optional
  block in the `Caddyfile`).

## Workout writes
- **Feature flag** (`GARMIN_WRITE_ENABLED`, default off): the server stays read-only unless the
  owner opts in. Without it the write tools are not registered and the source refuses write methods.
- **The `[Claude] ` name prefix marks ownership.** It is visible in Garmin Connect, needs no local
  state and survives restarts and cache deletion. Only such workouts can be deleted.
- **Only `[Claude]` workouts can be scheduled**, too: the weekly limit and the duplicate check
  count calendar entries by that prefix, so scheduling others would bypass them.
- **Writes are never retried except on 429.** After any other error the write may already have been
  applied. Unlike the getters, the lib's write methods raise plain connection errors for 401/429,
  so the status code is inspected.
- **Throttle:** 2 s between writes and 20 per hour, kept in memory (reset on restart), to protect
  the account on an unofficial API.
- **The calendar is never cached**: the weekly limit and the duplicate check need current data.
- **An unknown calendar format fails closed** (error instead of an empty list), for the same reason.
- **Zone 5 is usually refused**: targets are capped at lactate threshold + 5 and zone 5 ends at max
  heart rate.
- **Distance steps without a pace target** are estimated at 6:30/km for the duration check.

- **Pace targets: faster value first** (m/s), as in a workout captured from Garmin Connect
  (`tests/fixtures/workout_reference_pace.json`). The docstring of the lib says the opposite.

Open points:
1. Checked against that workout: step types warmup/interval/cooldown, distance, no target, pace.
   Not yet checked: heart-rate targets, time, recovery and repeat groups (`docs/workouts.md`).
2. Whether deleting a workout also removes its calendar entries is not verified (the fake source
   and the tool description assume it does).
3. The calendar response format is not verified against a real account.
