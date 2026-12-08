# syntax=docker/dockerfile:1
#
# Dependency layers are independent of application source. A code-only update
# reuses the cached venv; set BB_PULL=1 to refresh python:3.12-slim.

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
RUN pip install --no-cache-dir uv

FROM base AS hub-deps
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping network-manager \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_COMPILE_BYTECODE=1 uv sync --frozen --no-dev --no-install-project

FROM base AS ffmpeg
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*
ARG TARGETARCH
RUN set -eux; \
    case "${TARGETARCH}" in \
      arm64) arch=linuxarm64 ;; \
      *) arch=linux64 ;; \
    esac; \
    curl -fsSL -o /tmp/ffmpeg.tar.xz "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-${arch}-gpl.tar.xz"; \
    tar -xJf /tmp/ffmpeg.tar.xz -C /tmp; \
    install -m 755 "/tmp/ffmpeg-master-latest-${arch}-gpl/bin/ffmpeg" /usr/local/bin/ffmpeg; \
    install -m 755 "/tmp/ffmpeg-master-latest-${arch}-gpl/bin/ffprobe" /usr/local/bin/ffprobe; \
    rm -rf /tmp/ffmpeg*

FROM hub-deps AS hub
COPY --from=ffmpeg /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg
COPY platform ./platform
COPY bb_platform ./bb_platform
COPY services ./services
COPY workers ./workers
COPY presets ./presets
COPY ui ./ui
COPY blackbox ./blackbox
COPY modbus_acquire ./modbus_acquire
ENV DBUS_SYSTEM_BUS_ADDRESS=unix:path=/run/dbus/system_bus_socket
EXPOSE 8080
ENTRYPOINT ["/app/.venv/bin/uvicorn", "services.hub.app:app", "--host", "0.0.0.0", "--port", "8080"]

FROM base AS worker
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=deploy/worker-requirements.txt,target=/tmp/worker-requirements.txt \
    uv venv /app/.venv \
    && uv pip install --python /app/.venv/bin/python -r /tmp/worker-requirements.txt
COPY platform ./platform
COPY bb_platform ./bb_platform
COPY workers ./workers

FROM worker AS worker-simulator
ENTRYPOINT ["/app/.venv/bin/python", "-m", "workers.simulator.main"]

FROM worker AS worker-rtu
ENTRYPOINT ["/app/.venv/bin/python", "-m", "workers.modbus_rtu.main"]

FROM worker AS worker-tcp
ENTRYPOINT ["/app/.venv/bin/python", "-m", "workers.modbus_tcp.main"]

FROM worker AS worker-gpio
# Debian 13 names the libgpiod 2.x library libgpiod3. libgpiod2 was the 1.6 ABI.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgpiod3 \
    && rm -rf /var/lib/apt/lists/*
RUN uv pip install --python /app/.venv/bin/python "gpiod>=2.1,<3"
ENTRYPOINT ["/app/.venv/bin/python", "-m", "workers.gpio.main"]

FROM base AS scada-gateway
COPY services/__init__.py ./services/__init__.py
COPY services/scada_gateway ./services/scada_gateway
EXPOSE 502
ENTRYPOINT ["python", "-m", "services.scada_gateway.main"]

FROM base AS video
COPY --from=ffmpeg /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /usr/local/bin/ffprobe /usr/local/bin/ffprobe
RUN pip install --no-cache-dir "pydantic>=2.12.5"
COPY services/__init__.py ./services/__init__.py
COPY services/video ./services/video
ENTRYPOINT ["python", "-m", "services.video.main"]

FROM hub-deps AS legacy
COPY blackbox ./blackbox
COPY modbus_acquire ./modbus_acquire
COPY legacy ./legacy
EXPOSE 5000
