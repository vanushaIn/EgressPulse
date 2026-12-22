# syntax=docker/dockerfile:1.7
# Multi-stage, non-root image for both egresspulse-agent and egresspulse-api.
# The same image runs either role; compose/Kubernetes select the command.

FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt


FROM python:3.12-slim AS runtime

ARG VERSION=1.0.0
LABEL org.opencontainers.image.title="egress-pulse" \
      org.opencontainers.image.description="EgressPulse synthetic connectivity and network-resilience monitoring" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="https://github.com/egresspulse/egress-pulse"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    EGRESSPULSE_DATA_DIR=/var/lib/egresspulse \
    EGRESSPULSE_METRICS_HOST=0.0.0.0 \
    EGRESSPULSE_METRICS_PORT=9100 \
    EGRESSPULSE_LOG_FORMAT=json \
    AETHER_BINARY=/opt/egresspulse/bin/aether

# Dedicated unprivileged account (UID/GID 10001) with a writable state directory.
RUN groupadd --system --gid 10001 egresspulse \
    && useradd --system --uid 10001 --gid egresspulse \
       --home-dir /var/lib/egresspulse --shell /usr/sbin/nologin egresspulse \
    && mkdir -p /var/lib/egresspulse /opt/egresspulse/bin /app \
    && chown -R egresspulse:egresspulse /var/lib/egresspulse /opt/egresspulse

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=egresspulse:egresspulse egresspulse ./egresspulse
COPY --chown=egresspulse:egresspulse pyproject.toml README.md ./

# /opt/egresspulse/bin is where an upstream transport engine binary can be
# mounted or copied by a derived image. Without it the agent runs direct
# baseline probes (lab/CI mode) and logs a warning.
VOLUME ["/var/lib/egresspulse"]
USER 10001:10001
EXPOSE 9100 8080

# Default role: probe agent. Override with:
#   docker run ... egress-pulse python -m egresspulse api --host 0.0.0.0 --port 8080
CMD ["python", "-m", "egresspulse", "agent"]
