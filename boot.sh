#!/bin/sh
# Boot script for the Hermes headless gateway on Render.
# Writes a self-contained model config at runtime (after any volume mount),
# then launches the OpenAI-compatible API server. This guarantees the
# gateway-served agent uses the NVIDIA endpoint instead of falling back to
# OpenRouter, and survives disk wipes because it runs on every start.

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

exec hermes gateway run
