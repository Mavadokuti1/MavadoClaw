FROM nousresearch/hermes-agent:latest

# Bake the boot script that writes the NVIDIA model config at runtime,
# then launches the headless OpenAI-compatible gateway.
COPY boot.sh /boot.sh
RUN chmod +x /boot.sh
