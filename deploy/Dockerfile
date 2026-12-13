# syntax=docker/dockerfile:1
# Build: docker build -f deploy/Dockerfile -t garmin-mcp .   (Kontext = Repo-Root)

# ---------- Builder ----------
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Abhaengigkeiten zuerst (Layer-Cache)
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Projekt installieren (nicht editierbar). --reinstall-package verhindert, dass uv ein
# im Cache-Mount liegendes, veraltetes Wheel derselben Version wiederverwendet.
COPY README.md ./
COPY garmin_mcp ./garmin_mcp
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --reinstall-package garmin-mcp

# ---------- Runtime ----------
FROM python:3.12-slim-bookworm AS runtime

RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data/tokens /data/cache \
 && chown -R 10001:10001 /data \
 && chmod 700 /data/tokens

WORKDIR /app

# venv-Pfad identisch zum Builder (/app/.venv)
COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
# Fixtures fuer den Fake-Modus (GARMIN_FAKE=1)
COPY --chown=10001:10001 tests/fixtures /app/tests/fixtures

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    GARMIN_TOKEN_DIR=/data/tokens \
    CACHE_DB_PATH=/data/cache/garmin-cache.sqlite3

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

USER 10001:10001

CMD ["garmin-mcp"]
