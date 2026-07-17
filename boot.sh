#!/bin/sh
# Boot script for the MavadoClaw Render service.
#
# Topology:
#   Internet ─▶ proxy.py (0.0.0.0:$PORT) ─▶ Hermes gateway (127.0.0.1:8642)
#
# The proxy adds Composio tool endpoints (/v1/tools, /v1/tools/execute) and
# streams everything else straight to the Hermes gateway. The Composio key
# lives here as a server env var and never reaches the browser.
#
# 1) Write the NVIDIA model config (unchanged — guarantees the gateway uses the
#    NVIDIA endpoint and survives disk wipes).
# 2) Launch the Hermes gateway bound to an INTERNAL port (127.0.0.1:8642).
# 3) Wait until the gateway is healthy.
# 4) Launch the proxy on Render's public $PORT.

set -e

CONFIG='model:
  name: nvidia/nemotron-3-ultra-550b-a55b
  provider: openai-api
  base_url: https://integrate.api.nvidia.com/v1
  api_key: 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
'

# Write to every location Hermes might read config from.
for dir in "${HERMES_HOME:-/opt/data}" "/opt/data" "$HOME/.hermes" "/root/.hermes"; do
  [ -n "$dir" ] || continue
  mkdir -p "$dir" 2>/dev/null || true
  printf '%s' "$CONFIG" > "$dir/config.yaml" 2>/dev/null && echo "[boot] wrote $dir/config.yaml" || true
done

# --- Public / internal ports ---
PORT="${PORT:-10000}"
UPSTREAM_PORT="${UPSTREAM_PORT:-8642}"
export PORT UPSTREAM_PORT

# Force the Hermes gateway onto the internal loopback port; the proxy owns $PORT.
export API_SERVER_ENABLED=true
export API_SERVER_HOST=127.0.0.1
export API_SERVER_PORT="$UPSTREAM_PORT"

# --- 2) Launch the Hermes gateway (background) ---
echo "[boot] starting Hermes gateway on 127.0.0.1:$UPSTREAM_PORT"
hermes gateway run &
GATEWAY_PID=$!

# --- 3) Wait for the gateway to accept connections ---
echo "[boot] waiting for gateway health…"
i=0
until python3 - "$UPSTREAM_PORT" <<'PY' 2>/dev/null
import socket, sys
s = socket.socket()
s.settimeout(1)
try:
    s.connect(("127.0.0.1", int(sys.argv[1])))
    sys.exit(0)
except Exception:
    sys.exit(1)
PY
do
  i=$((i + 1))
  if [ "$i" -ge 90 ]; then
    echo "[boot] gateway did not come up in time — starting proxy anyway"
    break
  fi
  # If the gateway process already died, stop waiting.
  if ! kill -0 "$GATEWAY_PID" 2>/dev/null; then
    echo "[boot] gateway process exited early (pid $GATEWAY_PID)"
    break
  fi
  sleep 1
done
echo "[boot] gateway reachable (or timeout) after ${i}s"

# --- 4) Launch the proxy on the public port (foreground) ---
echo "[boot] starting Composio proxy on 0.0.0.0:$PORT"
exec python3 /proxy.py
