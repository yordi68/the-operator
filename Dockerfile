# syntax=docker/dockerfile:1.7

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.14.0

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Install the locked dependency graph and the service package. The lockfile is
# enforced with --locked and development-only dependencies are excluded.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    OPERATOR_DB_PATH=/data/operator.sqlite \
    OPERATOR_ARTIFACT_DIR=/data/artifacts \
    OPERATOR_REGISTRY_DIR=/app/registry

WORKDIR /app

# Run unprivileged. /data is owned by the service user so a fresh named volume
# inherits writable ownership; the SQLite database, its -wal/-shm sidecars, the
# LangGraph checkpoint database and artifacts all live under this one volume.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data/artifacts \
    && chown -R app:app /data /app

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app registry /app/registry
COPY --chown=app:app scripts/contract_smoke.py /app/scripts/contract_smoke.py

USER app

VOLUME ["/data"]
EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import json, sys, urllib.request; health = json.load(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)); ready = json.load(urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)); sys.exit(0 if health.get('status') == 'ok' and ready.get('status') == 'ready' else 1)"]

# Keep the CLI as the entrypoint so opt-in subcommands (such as the contract
# smoke command) can be run against the same image without rebuilding it.
ENTRYPOINT ["operator-agent"]
CMD ["serve", "--profile", "local", "--host", "0.0.0.0", "--port", "8000", "--database", "/data/operator.sqlite", "--artifact-dir", "/data/artifacts"]
