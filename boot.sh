#!/bin/sh
# Boot script for the MavadoClaw Render service.
#
# Topology:
#   Internet ─▶ proxy.py (0.0.0.0:$PORT) ─▶ Hermes gateway (127.0.0.1:$UPSTREAM_PORT)
#
# The proxy adds Composio endpoints (/v1/tools, /v1/tools/execute, /v1/connections*)
# and streams everything else to the Hermes gateway. The Composio key lives here
# as a server env var and never reaches the browser.
#
# IMPORTANT: Render routes public traffic to whatever port it puts in $PORT — and
# for this service $PORT happens to be 8642, which is ALSO the Hermes gateway's
# default API port. So we must pin the gateway to a DIFFERENT internal port and
# give the public port to the proxy, or they collide.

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

# --- Ports: proxy owns the public $PORT; gateway gets a distinct internal port ---
PORT="${PORT:-10000}"
UPSTREAM_PORT="${UPSTREAM_PORT:-8770}"
# Guarantee the internal port never equals the public port.
if [ "$UPSTREAM_PORT" = "$PORT" ]; then
  UPSTREAM_PORT=$((PORT + 1))
fi
export PORT UPSTREAM_PORT

# Force the Hermes gateway onto the internal loopback port.
export API_SERVER_ENABLED=true
export API_SERVER_HOST=127.0.0.1
export API_SERVER_PORT="$UPSTREAM_PORT"

echo "[boot] public PORT=$PORT | internal gateway UPSTREAM_PORT=$UPSTREAM_PORT"

# --- Launch the Hermes gateway (background) ---
echo "[boot] starting Hermes gateway on 127.0.0.1:$UPSTREAM_PORT"
hermes gateway run &

# --- Wait for the gateway to accept connections on the internal port ---
# (The gateway daemonizes, so we poll the port rather than track a PID.)
echo "[boot] waiting for gateway on 127.0.0.1:$UPSTREAM_PORT …"
i=0
until python3 - "$UPSTREAM_PORT" <<'PY' 2>/dev/null
import socket, sys
s = socket.socket(); s.settimeout(1)
try:
    s.connect(("127.0.0.1", int(sys.argv[1]))); sys.exit(0)
except Exception:
    sys.exit(1)
PY
do
  i=$((i + 1))
  if [ "$i" -ge 120 ]; then
    echo "[boot] gateway not reachable after ${i}s — starting proxy anyway (chat may 502 until it comes up)"
    break
  fi
  sleep 1
done
[ "$i" -lt 120 ] && echo "[boot] gateway reachable after ${i}s"

# --- Launch the proxy on the public port (foreground) ---
echo "[boot] starting Composio proxy on 0.0.0.0:$PORT"
exec python3 /proxy.py
