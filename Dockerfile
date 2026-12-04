FROM docker.io/library/python:3.12-slim-bookworm
ARG TARGETARCH
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp/dotsbridge-home GOMEMLIMIT=64MiB GOMAXPROCS=1 CONTROL_PLANE_POLL_CHANNELS=main CONTROL_PLANE_MAX_INFLIGHT_REQUESTS=2
WORKDIR /app
COPY requirements.lock requirements-cloud.lock ./
RUN pip install --no-cache-dir -r requirements-cloud.lock
COPY scripts/install-tunnel.py scripts/install-tunnel.py
RUN python scripts/install-tunnel.py /app/bin "$TARGETARCH" && /app/bin/tunnel-client-runtime --version
COPY probe/ probe/
COPY scripts/cloud-entrypoint.py scripts/cloud-healthcheck.py scripts/cloud-preflight.py scripts/safe-status.py scripts/transfer-state.py scripts/state-seed.py scripts/network-check.py scripts/
RUN useradd --system --uid 10001 --no-create-home dotsbridge
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 CMD ["python", "/app/scripts/cloud-healthcheck.py"]
CMD ["python", "/app/scripts/cloud-entrypoint.py"]
