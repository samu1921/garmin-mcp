"""End-to-end smoke test against a running server (fake or live) over Streamable HTTP.

Usage:
    uv run python scripts/smoke_test.py --url http://127.0.0.1:8000/mcp --token <TOKEN>
    (token can also come from the MCP_BEARER_TOKEN environment variable)

Checks:
  * GET /health answers 200 without auth
  * POST /mcp without / with a wrong bearer token answers 401
  * every tool is listed and can be called once successfully, prompts are listed
Exit code 0 on success, 1 on any failure. Prints only tool names and status, no data
unless --verbose is given.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from urllib.parse import urlsplit, urlunsplit

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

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
# Only registered with GARMIN_WRITE_ENABLED=true; tested with dry_run, so nothing is written.
WRITE_TOOLS = {"create_running_workout", "schedule_workout", "delete_workout"}
EXPECTED_PROMPTS = {"weekly_analysis", "recovery_check", "form_curve"}

_INIT_BODY = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "smoke-test", "version": "0"},
        },
    }
).encode()


def _http_status(url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> int:
    req = urllib.request.Request(  # noqa: S310 - URL is supplied by the operator
        url,
        method=method,
        data=_INIT_BODY if method == "POST" else None,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _health_url(mcp_url: str) -> str:
    parts = urlsplit(mcp_url)
    return urlunsplit((parts.scheme, parts.netloc, "/health", "", ""))


class Checker:
    def __init__(self, verbose: bool) -> None:
        self.failures: list[str] = []
        self.verbose = verbose

    def check(self, ok: bool, label: str, detail: str = "") -> None:
        print(f"[{'OK' if ok else 'FAIL'}] {label}" + (f" ({detail})" if detail else ""))
        if not ok:
            self.failures.append(label)


async def _run_tools(url: str, token: str, chk: Checker) -> None:
    transport = StreamableHttpTransport(url, headers={"Authorization": f"Bearer {token}"})
    end = date.today()
    start = end - timedelta(days=13)
    s, e = start.isoformat(), end.isoformat()

    async with Client(transport) as client:
        tools = {t.name for t in await client.list_tools()}
        chk.check(
            tools in (EXPECTED_TOOLS, EXPECTED_TOOLS | WRITE_TOOLS),
            "tool list",
            f"{len(tools)} tools",
        )
        missing = EXPECTED_TOOLS - tools
        if missing:
            chk.check(False, "missing tools", ", ".join(sorted(missing)))
        prompts = {p.name for p in await client.list_prompts()}
        chk.check(EXPECTED_PROMPTS <= prompts, "prompt list", ", ".join(sorted(prompts)))
        for name in sorted(EXPECTED_PROMPTS & prompts):
            res = await client.get_prompt(name)
            chk.check(bool(res.messages), f"prompt {name}")

        async def call(name: str, args: dict) -> dict | None:
            res = await client.call_tool(name, args, raise_on_error=False)
            text = res.content[0].text if res.content else ""
            if res.is_error:
                chk.check(False, f"tool {name}", text[:200])
                return None
            data = res.structured_content or (json.loads(text) if text else {})
            chk.check(bool(data), f"tool {name}")
            if chk.verbose:
                print(json.dumps(data, ensure_ascii=False)[:600])
            return data

        acts = await call("list_activities", {"start_date": s, "end_date": e, "limit": 10})
        activity_id = None
        if acts and acts.get("activities"):
            activity_id = acts["activities"][0]["id"]
        if activity_id is None:
            chk.check(False, "need at least one activity in the last 14 days for detail tools")
        else:
            await call("get_activity", {"activity_id": activity_id})
            ts = await call(
                "get_activity_timeseries", {"activity_id": activity_id, "resolution_s": 30}
            )
            if ts:
                chk.check(0 < ts.get("points", 0) <= 500, "timeseries ≤ 500 points",
                          str(ts.get("points")))
        await call("get_daily_summary", {"date": e})
        await call("get_sleep", {"start_date": s, "end_date": e})
        await call("get_hrv", {"start_date": s, "end_date": e})
        await call("get_body_battery_and_stress", {"start_date": s, "end_date": e})
        await call("get_resting_hr", {"start_date": s, "end_date": e})
        await call("get_training_status", {})
        await call("get_race_predictions", {})
        await call("get_personal_records", {})
        await call("get_weekly_summary", {"start_date": (end - timedelta(days=83)).isoformat(),
                                          "end_date": e})
        await call("get_profile_and_zones", {})
        await call("list_planned_workouts", {})
        if WRITE_TOOLS <= tools:
            steps = [{"type": "interval", "duration_min": 30}]
            await call(
                "create_running_workout", {"name": "Smoke Test", "steps": steps, "dry_run": True}
            )

        # Range limit must be enforced with a readable error.
        res = await client.call_tool(
            "get_sleep",
            {"start_date": (end - timedelta(days=200)).isoformat(), "end_date": e},
            raise_on_error=False,
        )
        msg = res.content[0].text if res.content else ""
        chk.check(res.is_error and "90" in msg, "range > MAX_RANGE_DAYS rejected", msg[:120])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--token", default=os.environ.get("MCP_BEARER_TOKEN", ""))
    parser.add_argument("--verbose", action="store_true", help="print (truncated) tool output")
    args = parser.parse_args()
    if not args.token:
        print("No token: pass --token or set MCP_BEARER_TOKEN", file=sys.stderr)
        return 1

    chk = Checker(args.verbose)
    try:
        _http_status(_health_url(args.url))
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        print(f"Server not reachable (DNS, TLS certificate or proxy?): {reason}", file=sys.stderr)
        return 1
    chk.check(_http_status(_health_url(args.url)) == 200, "GET /health without auth → 200")
    status = _http_status(args.url, method="POST")
    chk.check(status == 401, "POST /mcp without token → 401", str(status))
    status = _http_status(args.url, method="POST", headers={"Authorization": "Bearer wrong"})
    chk.check(status == 401, "POST /mcp with wrong token → 401", str(status))
    # Never put the real token into a URL (it would end up in proxy access logs): a dummy
    # value is enough to prove that query-string tokens are ignored.
    status = _http_status(f"{args.url}?token=dummy-not-the-real-token", method="POST")
    chk.check(status == 401, "token in query string not accepted → 401", str(status))

    try:
        asyncio.run(_run_tools(args.url, args.token, chk))
    except Exception as exc:
        chk.check(False, "MCP session", f"{type(exc).__name__}: {exc}")

    if chk.failures:
        print(f"\n{len(chk.failures)} check(s) failed: {', '.join(chk.failures)}")
        return 1
    print("\nAll smoke checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
