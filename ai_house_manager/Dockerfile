FROM python:3.12-slim-bookworm

ARG BUILD_COMMIT=unknown
ARG BUILD_TIME=unknown
ARG BUILD_SOURCE=ha_addon_local_build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    HA_ADDON=1 \
    APP_BUILD_COMMIT=${BUILD_COMMIT} \
    APP_BUILD_TIME=${BUILD_TIME} \
    APP_BUILD_SOURCE=${BUILD_SOURCE} \
    TZ=Asia/Ho_Chi_Minh

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
        libjpeg62-turbo \
        zlib1g \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY src /app/src
COPY config /app/default_config
COPY run.sh /app/run.sh
COPY entrypoint.py /app/entrypoint.py

RUN BUILD_TIME_VAL="${BUILD_TIME}"; \
    if [ -z "${BUILD_TIME_VAL}" ] || [ "${BUILD_TIME_VAL}" = "unknown" ]; then \
        BUILD_TIME_VAL="$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
    fi; \
    printf '%s\n' "${BUILD_COMMIT}" > /app/.build_commit \
    && printf '%s\n' "${BUILD_TIME_VAL}" > /app/.build_time \
    && printf '%s\n' "${BUILD_SOURCE}" > /app/.build_source \
    && sed -i 's/\r$//' /app/run.sh \
    && chmod +x /app/run.sh

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)" || exit 1

CMD ["/app/run.sh"]
