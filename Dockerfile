FROM nousresearch/hermes-agent:latest

# Bake the boot script + Composio proxy. boot.sh (already the service's start
# command) writes the NVIDIA model config at runtime, launches the Hermes
# gateway on an internal port, then starts the dependency-free Python proxy
# (proxy.py) on Render's public $PORT. The proxy adds the Composio tool
# endpoints and streams everything else to the gateway.
#
# NOTE: intentionally no CMD/ENTRYPOINT — the original image relied on the
# service's existing start command (/boot.sh). Preserving that avoids colliding
# with the base image's entrypoint.
COPY boot.sh /boot.sh
COPY proxy.py /proxy.py
RUN chmod +x /boot.sh /proxy.py
