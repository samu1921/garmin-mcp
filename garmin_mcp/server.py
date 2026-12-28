"""HTTP server: bearer-token ASGI middleware, ``create_app`` and the ``garmin-mcp`` entry point."""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import sys
from collections.abc import AsyncIterator, Callable
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from garmin_mcp.cache import Cache
from garmin_mcp.config import Settings
from garmin_mcp.garmin.source import GarminSource
from garmin_mcp.tools import build_mcp

logger = logging.getLogger("garmin_mcp.server")

_UNAUTHORIZED_BODY = json.dumps({"error": "unauthorized"}).encode()


class BearerAuthMiddleware:
    """Pure ASGI middleware: every HTTP request except ``GET``/``HEAD /health`` needs
    ``Authorization: Bearer <token>`` (exact scheme spelling, constant-time comparison).
    The query string is never inspected, so tokens passed there are not accepted."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            # The server exposes no websocket endpoints; refuse before the handshake.
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            return
        if scope["method"] in ("GET", "HEAD") and scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        if self._authorized(scope):
            await self.app(scope, receive, send)
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})

    def _authorized(self, scope: Scope) -> bool:
        header = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value
                break
        prefix = b"Bearer "
        if not header.startswith(prefix):
            return False
        return hmac.compare_digest(header[len(prefix) :], self._token)


def create_app(
    settings: Settings,
    source: GarminSource | None = None,
    cache: Cache | None = None,
    today: Callable[[], Any] | None = None,
) -> Starlette:
    """Build the ASGI app: MCP at ``/mcp`` (stateless Streamable HTTP) and ``GET /health``.

    ``today`` optionally overrides ``settings.today`` (used by tests)."""
    if source is None:
        if settings.garmin_fake:
            from garmin_mcp.garmin.fake import FakeGarminSource

            source = FakeGarminSource(settings.garmin_fake_dir, today=settings.today())
        else:
            from garmin_mcp.garmin.source import LiveGarminSource

            source = LiveGarminSource(
                settings.garmin_token_dir, write_enabled=settings.garmin_write_enabled
            )
    if cache is None:
        from garmin_mcp import cache as cache_mod

        cache = (
            cache_mod.MemoryCache()
            if settings.garmin_fake
            else cache_mod.SQLiteCache(settings.cache_db_path)
        )

    mcp = build_mcp(source, cache, settings, today)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        transport="http",
        middleware=[
            Middleware(BearerAuthMiddleware, token=settings.mcp_bearer_token.get_secret_value())
        ],
        host_origin_protection=False,
    )

    # Keep FastMCP's own lifespan (session manager) and additionally close the cache.
    inner = app.router.lifespan_context
    shutdown_cache = cache

    @contextlib.asynccontextmanager
    async def lifespan(a: Starlette) -> AsyncIterator[Any]:
        try:
            async with inner(a) as state:
                yield state
        finally:
            with contextlib.suppress(Exception):
                await shutdown_cache.close()

    app.router.lifespan_context = lifespan
    return app


class _NoTracebackFilter(logging.Filter):
    """Drop exception info from fastmcp log records so tracebacks (which may quote data)
    never reach the logs; the message itself only names the tool."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


_QUIET_LOGGERS = (
    "fastmcp",
    "mcp",
    "httpx",
    "httpx2",
    "httpcore",
    "uvicorn.access",
    "sse_starlette",
    "garminconnect",
    "curl_cffi",
    "asyncio",
)


def configure_logging(level: str) -> None:
    # Root stays at INFO (or higher): third-party DEBUG output can contain full tool results
    # (e.g. sse_starlette logs every SSE chunk) or Garmin responses. LOG_LEVEL=DEBUG therefore
    # only affects this package's own loggers.
    root_level = max(logging.INFO, logging.getLevelName(level))
    logging.basicConfig(
        level=root_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger("garmin_mcp").setLevel(level)
    # Writes to Garmin are always logged, whatever LOG_LEVEL says.
    logging.getLogger("garmin_mcp.audit").setLevel(logging.INFO)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    # Filters on handlers apply to records of all child loggers (unlike logger filters).
    for handler in [*logging.getLogger().handlers, *logging.getLogger("fastmcp").handlers]:
        handler.addFilter(_NoTracebackFilter())


def main() -> None:
    from pydantic import ValidationError

    from garmin_mcp.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        fields = ", ".join(sorted({str(e["loc"][0]).upper() for e in exc.errors() if e["loc"]}))
        print(
            "Invalid configuration (check these environment variables: "
            f"{fields or 'unknown'}). MCP_BEARER_TOKEN is required and must be at least 32 "
            "characters without surrounding whitespace, e.g. generate one with: "
            "openssl rand -hex 32",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    configure_logging(settings.log_level)
    app = create_app(settings)

    import uvicorn

    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        access_log=False,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
