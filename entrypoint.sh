#!/bin/sh
set -eu

POT_HOST="${BGUTIL_POT_HOST:-127.0.0.1}"
POT_PORT="${BGUTIL_POT_PORT:-4416}"
POT_DIR="${BGUTIL_POT_DIR:-/opt/bgutil-pot}"
DENO_BIN="${DENO_PATH:-/usr/local/bin/deno}"

start_pot_server() {
  if [ ! -x "$DENO_BIN" ]; then
    echo "POT provider: Deno non trovato in $DENO_BIN" >&2
    return 0
  fi
  if [ ! -f "$POT_DIR/src/main.ts" ]; then
    echo "POT provider: sorgenti bgutil mancanti in $POT_DIR" >&2
    return 0
  fi

  export DENO_DIR="${DENO_DIR:-$POT_DIR/.cache/deno}"
  export DENO_NO_PROMPT=1
  export DENO_NO_UPDATE_CHECK=1

  # Il server ascolta solo in locale: non va esposto fuori dal container.
  (
    cd "$POT_DIR/node_modules"
    exec "$DENO_BIN" run \
      --allow-env \
      --allow-net \
      --allow-ffi="$POT_DIR/node_modules" \
      --allow-read="$POT_DIR/node_modules" \
      "$POT_DIR/src/main.ts" \
      --host "$POT_HOST" \
      --port "$POT_PORT"
  ) &
  POT_PID=$!
  echo "$POT_PID" > /tmp/bgutil-pot.pid

  i=0
  while [ "$i" -lt 40 ]; do
    if python -c "import urllib.request; urllib.request.urlopen('http://${POT_HOST}:${POT_PORT}/ping', timeout=1)" >/dev/null 2>&1; then
      echo "POT provider pronto su ${POT_HOST}:${POT_PORT}"
      return 0
    fi
    if ! kill -0 "$POT_PID" 2>/dev/null; then
      echo "POT provider terminato in avvio; i download YouTube continueranno senza token automatici." >&2
      return 0
    fi
    i=$((i + 1))
    sleep 0.25
  done
  echo "POT provider non ha risposto in tempo; uvicorn parte comunque." >&2
}

cleanup() {
  if [ -f /tmp/bgutil-pot.pid ]; then
    pid=$(cat /tmp/bgutil-pot.pid 2>/dev/null || true)
    if [ -n "${pid:-}" ]; then
      kill "$pid" 2>/dev/null || true
    fi
  fi
}

trap cleanup EXIT INT TERM

start_pot_server
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
