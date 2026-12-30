FROM ghcr.io/nightly-labs/openbot:0.97.0@sha256:8d8f7e7f1375f1aa2b0bc7b479888d819c5a209c3abcc611f82c639aead3e36e

# Wrapper HTTP + controlador STANDBY do 3o no (Render Free).
# O entrypoint original (tini -- openbot-container) e substituido pelo controlador,
# que mantem o OpenBot PARADO enquanto fusiora/pc-casa detiverem o lease.
# Nenhum segredo neste arquivo: ARBITER_TOKEN entra so como variavel de ambiente no Render.

USER root
COPY standby_controller.py /opt/render-no3/standby_controller.py
RUN chmod 0755 /opt/render-no3/standby_controller.py
USER openbot

ENV PORT=10000 \
    NODE_PUBLIC_NAME=render-no3 \
    ARBITER_NODE=no3 \
    ARBITER_URL=https://openbot-arbitro.wmm-fusiora.workers.dev \
    POLL_INTERVAL=30 \
    ACTIVATE_MODE=manual \
    PYTHONUNBUFFERED=1

EXPOSE 10000
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/render-no3/standby_controller.py"]
CMD []
