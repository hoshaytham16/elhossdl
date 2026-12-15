#!/bin/sh
# Start the bgutil PO-token provider beside the app, then the app.
# The provider binds to localhost only (127.0.0.1:4416) and is never
# exposed publicly. If it fails to start, the app still runs (YouTube
# may bot-wall some requests, exactly as before this integration).
set -u

POT_DIR="${POT_DIR:-/home/user/bgutil/server}"
if [ -d "$POT_DIR/node_modules" ]; then
  (
    cd "$POT_DIR/node_modules" || exit 1
    exec deno run --allow-env --allow-net --allow-ffi=. --allow-read=. \
      ../src/main.ts --port 4416 --host 127.0.0.1
  ) &
  POT_PID=$!
  # Wait briefly for the provider to answer /ping.
  i=0
  while [ $i -lt 30 ]; do
    if curl -fsS -m 2 http://127.0.0.1:4416/ping >/dev/null 2>&1; then
      echo "[elhoss-downloader] PO token provider up on 127.0.0.1:4416"
      break
    fi
    i=$((i + 1))
    sleep 1
  done
  if [ $i -ge 30 ]; then
    echo "[elhoss-downloader] WARNING: PO token provider did not answer /ping"
  fi
  trap 'kill $POT_PID 2>/dev/null' EXIT INT TERM
else
  echo "[elhoss-downloader] WARNING: PO token provider not installed at $POT_DIR"
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-7860}" --workers 1
