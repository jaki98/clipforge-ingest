#!/bin/sh
set -eu

POT_HOST="${BGUTIL_POT_HOST:-127.0.0.1}"
POT_PORT="${BGUTIL_POT_PORT:-4416}"
POT_DIR="${BGUTIL_POT_DIR:-/opt/bgutil-pot}"
DENO_BIN="${DENO_PATH:-/usr/local/bin/deno}"
POT_V8_FLAGS="${BGUTIL_POT_V8_FLAGS:---max-old-space-size=80}"

export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/home/appuser/.cache}"
export YTDLP_CACHE_DIR="${YTDLP_CACHE_DIR:-$XDG_CACHE_HOME/yt-dlp}"
export CLIPFORGE_CACHE_DIR="${CLIPFORGE_CACHE_DIR:-$XDG_CACHE_HOME/clipforge-ingest}"
mkdir -p "$XDG_CACHE_HOME" "$YTDLP_CACHE_DIR" "$CLIPFORGE_CACHE_DIR" /tmp

start_pot_once() {
  if [ ! -x "$DENO_BIN" ] || [ ! -f "$POT_DIR/src/main.ts" ]; then
    echo "POT provider: Deno o sorgenti bgutil mancanti" >&2
    return 1
  fi

  export DENO_DIR="${DENO_DIR:-$POT_DIR/.cache/deno}"
  export DENO_NO_PROMPT=1
  export DENO_NO_UPDATE_CHECK=1

  (
    cd "$POT_DIR/node_modules"
    exec "$DENO_BIN" run \
      --v8-flags="$POT_V8_FLAGS" \
      --allow-env \
      --allow-net \
      --allow-ffi="$POT_DIR/node_modules" \
      --allow-read="$POT_DIR/node_modules" \
      "$POT_DIR/src/main.ts" \
      --host "$POT_HOST" \
      --port "$POT_PORT"
  ) &
  echo "$!" > /tmp/bgutil-pot.pid
}

wait_for_pot() {
  i=0
  while [ "$i" -lt 40 ]; do
    if python -c "import urllib.request; urllib.request.urlopen('http://${POT_HOST}:${POT_PORT}/ping', timeout=1)" >/dev/null 2>&1; then
      echo "POT provider pronto su ${POT_HOST}:${POT_PORT}"
      return 0
    fi
    i=$((i + 1))
    sleep 0.25
  done
  echo "POT provider non ha risposto in tempo" >&2
  return 1
}

supervise_pot() {
  while [ ! -f /tmp/bgutil-pot.stop ]; do
    while [ -f /tmp/bgutil-pot.pause ] && [ ! -f /tmp/bgutil-pot.stop ]; do
      sleep 0.1
    done
    if [ -f /tmp/bgutil-pot.stop ]; then
      break
    fi
    start_pot_once || true
    pid=$(cat /tmp/bgutil-pot.pid 2>/dev/null || true)
    if [ -n "${pid:-}" ]; then
      wait "$pid" || true
    else
      sleep 1
    fi
    if [ -f /tmp/bgutil-pot.stop ]; then
      break
    fi
    if [ -f /tmp/bgutil-pot.pause ]; then
      echo "POT provider in pausa durante lo solve JS"
      continue
    fi
    echo "POT provider uscito; riavvio per liberare memoria e ripristinare i token"
    sleep 0.2
  done
}

cleanup() {
  touch /tmp/bgutil-pot.stop
  if [ -f /tmp/bgutil-pot.pid ]; then
    pid=$(cat /tmp/bgutil-pot.pid 2>/dev/null || true)
    if [ -n "${pid:-}" ]; then
      kill "$pid" 2>/dev/null || true
    fi
  fi
  if [ -n "${SUPERVISOR_PID:-}" ]; then
    kill "$SUPERVISOR_PID" 2>/dev/null || true
  fi
}

trap cleanup EXIT INT TERM

rm -f /tmp/bgutil-pot.stop
supervise_pot &
SUPERVISOR_PID=$!
wait_for_pot || echo "POT provider non pronto; uvicorn parte comunque." >&2
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
