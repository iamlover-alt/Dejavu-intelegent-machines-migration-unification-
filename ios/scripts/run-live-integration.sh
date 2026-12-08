#!/bin/sh
# Boot the mid-plane gateway on localhost and run the MidplaneKit package tests.
#
# The public gateway (python -m midplane.gateway.public) reads MIDPLANE_USER_TOKEN
# and MIDPLANE_API_TOKEN on boot and installs each non-empty value as a bearer
# key scoped to client ios-dev. This script generates one throwaway token, passes
# it only as MIDPLANE_USER_TOKEN, and does not write it to disk.
#
# LiveGatewayIntegrationTests runs only when MIDPLANE_LIVE_BASE_URL and
# MIDPLANE_LIVE_API_KEY are set. CI does not set them, so the live tests skip
# there. This script is not a required CI job.
#
# Extra arguments are forwarded to `swift test` (for example --filter
# LiveGatewayIntegrationTests).
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
cd "$root"

if [ -x "$root/.venv/bin/python" ]; then
  python="$root/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  python=python3
else
  python=python
fi

if ! "$python" -c 'import midplane.gateway.public' >/dev/null 2>&1; then
  echo "The midplane package is not importable. From the repo root: python -m pip install -e ." >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required to wait for /healthz." >&2
  exit 1
fi
if ! command -v swift >/dev/null 2>&1; then
  echo "swift is required. The package tests need Swift 6." >&2
  exit 1
fi

port=${MIDPLANE_LIVE_PORT:-8765}
host=127.0.0.1
workdir=$(mktemp -d "${TMPDIR:-/tmp}/midplane-live.XXXXXX")
db="$workdir/gateway.sqlite"
log="$workdir/gateway.log"
token=$("$python" -c 'import secrets; print("mp_" + secrets.token_urlsafe(32))')
server_pid=

cleanup() {
  if [ -n "$server_pid" ]; then
    kill "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
  fi
  rm -rf "$workdir"
}
trap cleanup EXIT INT TERM

MIDPLANE_USER_TOKEN="$token" \
  MIDPLANE_HOST="$host" \
  MIDPLANE_PORT="$port" \
  MIDPLANE_DATABASE_URL="sqlite:///$db" \
  DATABASE_URL="sqlite:///$db" \
  MIDPLANE_MODEL_PROVIDER=fake \
  MIDPLANE_SEED_DEV_KEY=0 \
  "$python" -m midplane.gateway.public >"$log" 2>&1 &
server_pid=$!

ready=0
i=0
while [ "$i" -lt 100 ]; do
  if ! kill -0 "$server_pid" 2>/dev/null; then
    echo "gateway exited before /healthz" >&2
    cat "$log" >&2
    exit 1
  fi
  if curl -sf "http://$host:$port/healthz" >/dev/null; then
    ready=1
    break
  fi
  i=$((i + 1))
  sleep 0.2
done

if [ "$ready" -ne 1 ]; then
  echo "gateway did not become ready on http://$host:$port" >&2
  cat "$log" >&2
  exit 1
fi

set +e
MIDPLANE_LIVE_BASE_URL="http://$host:$port" \
  MIDPLANE_LIVE_API_KEY="$token" \
  swift test --package-path "$root/ios" "$@"
status=$?
set -e

if [ "$status" -ne 0 ]; then
  echo "swift test failed; gateway log follows" >&2
  cat "$log" >&2
fi
exit "$status"
