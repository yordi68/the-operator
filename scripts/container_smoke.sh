#!/usr/bin/env bash
# End-to-end container smoke for the Docker packaging.
#
# Builds the image, starts the composed service with a named /data volume,
# runs the opt-in HTTP contract smoke, verifies the SQLite database and
# LangGraph checkpoint database live on the volume, restarts the service on
# the same volume, and verifies the effect persists without a duplicate send.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$ROOT/docker-compose.yml"
PROJECT="${PROJECT:-operator-agent-smoke-$$}"
IMAGE="${OPERATOR_IMAGE:-operator-agent:smoke}"
KEEP="${KEEP:-0}"
SKIP_BUILD="${SKIP_BUILD:-0}"
TIMEOUT="${SMOKE_TIMEOUT:-60}"

usage() {
  cat <<'EOF'
Usage: scripts/container_smoke.sh [--keep] [--no-build]

Options:
  --keep       Leave the composed stack and volume running after the smoke.
  --no-build   Skip the image build and use OPERATOR_IMAGE as-is.
  -h, --help   Show this help.

Environment:
  OPERATOR_IMAGE   Image tag to build/use (default: operator-agent:smoke)
  OPERATOR_PORT    Host port (default: a free localhost port)
  SMOKE_TIMEOUT    Seconds to wait for HTTP readiness/effects (default: 60)
  KEEP=1           Same as --keep
  SKIP_BUILD=1     Same as --no-build
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --keep) KEEP=1 ;;
    --no-build) SKIP_BUILD=1 ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

if ! command -v docker >/dev/null 2>&1; then
  echo "docker CLI not found; container smoke requires Docker" >&2
  exit 127
fi
if ! docker info >/dev/null 2>&1; then
  echo "Docker daemon is unavailable; start Docker and retry" >&2
  exit 127
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "docker compose plugin is unavailable; install Docker Compose v2+" >&2
  exit 127
fi

PYTHON_BIN="${PYTHON_BIN:-}"
if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN=python3
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN=python
  else
    echo "python3 is required on the host to run smoke assertions" >&2
    exit 127
  fi
fi

if [ -z "${OPERATOR_PORT:-}" ]; then
  OPERATOR_PORT="$("$PYTHON_BIN" - <<'PY'
import socket

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
)"
fi
PORT="$OPERATOR_PORT"
BASE_URL="http://127.0.0.1:${PORT}"

compose() {
  OPERATOR_IMAGE="$IMAGE" OPERATOR_PORT="$PORT" \
    docker compose -p "$PROJECT" -f "$COMPOSE_FILE" "$@"
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ]; then
    echo "--- container logs (tail) ---" >&2
    compose logs --no-color --tail=120 operator-agent >&2 || true
  fi
  if [ "$KEEP" = "1" ]; then
    echo "kept project '$PROJECT' on port $PORT; remove with:"
    echo "  OPERATOR_IMAGE=$IMAGE OPERATOR_PORT=$PORT docker compose -p $PROJECT -f $COMPOSE_FILE down -v"
  else
    compose down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  exit "$rc"
}
trap cleanup EXIT

wait_for_http() {
  local path="$1"
  local deadline=$((SECONDS + TIMEOUT))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if "$PYTHON_BIN" - "$BASE_URL$path" <<'PY'
import sys
import urllib.request

try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as response:
        raise SystemExit(0 if response.status == 200 else 1)
except Exception:
    raise SystemExit(1)
PY
    then
      return 0
    fi
    sleep 1
  done
  echo "timed out waiting for $BASE_URL$path after ${TIMEOUT}s" >&2
  return 1
}

verify_volume_files() {
  compose exec -T operator-agent sh -eu -c '
    test -s /data/operator.sqlite
    test -s /data/operator.sqlite.langgraph.sqlite
    test -d /data/artifacts
    python - <<"PY"
import sqlite3

conn = sqlite3.connect("/data/operator.sqlite.langgraph.sqlite")
try:
    count = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
finally:
    conn.close()
if count < 1:
    raise SystemExit("no LangGraph checkpoints persisted")
print(f"volume: langgraph checkpoints={count}")
PY
  '
  local uid
  uid="$(compose exec -T operator-agent id -u | tr -d '\r[:space:]')"
  if [ "$uid" = "0" ]; then
    echo "container is unexpectedly running as root" >&2
    return 1
  fi
  echo "volume: non-root uid=$uid, sqlite/checkpoint files present"
}

if [ "$SKIP_BUILD" != "1" ]; then
  echo "building $IMAGE"
  compose build
fi

echo "starting service project=$PROJECT port=$PORT"
compose up -d --no-build operator-agent

wait_for_http /health
wait_for_http /ready

PROSPECT_ID="${PROSPECT_ID:-container-smoke-$(date -u +%Y%m%d%H%M%S)-$$}"
EVENT_ID="${EVENT_ID:-${PROSPECT_ID}-evt}"

echo "running HTTP contract smoke"
"$PYTHON_BIN" "$ROOT/scripts/contract_smoke.py" \
  --base-url "$BASE_URL" \
  --prospect-id "$PROSPECT_ID" \
  --event-id "$EVENT_ID" \
  --timeout "$TIMEOUT"

echo "verifying persistent /data volume contents"
verify_volume_files

echo "restarting service on the same named volume"
compose restart operator-agent >/dev/null
wait_for_http /health
wait_for_http /ready

"$PYTHON_BIN" "$ROOT/scripts/contract_smoke.py" \
  --base-url "$BASE_URL" \
  --prospect-id "$PROSPECT_ID" \
  --event-id "$EVENT_ID" \
  --verify-only \
  --timeout "$TIMEOUT"

echo "verifying idempotent replay after restart"
"$PYTHON_BIN" "$ROOT/scripts/contract_smoke.py" \
  --base-url "$BASE_URL" \
  --prospect-id "$PROSPECT_ID" \
  --event-id "$EVENT_ID" \
  --timeout "$TIMEOUT"

verify_volume_files

echo "verifying opt-in CLI entrypoint and contract-smoke command"
docker run --rm "$IMAGE" contract-smoke --help >/dev/null
compose exec -T operator-agent python /app/scripts/contract_smoke.py \
  --base-url http://127.0.0.1:8000 \
  --prospect-id "$PROSPECT_ID" \
  --event-id "$EVENT_ID" \
  --verify-only \
  --timeout "$TIMEOUT"

echo "container smoke passed (project=$PROJECT, port=$PORT)"
