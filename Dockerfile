FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    GATEWAY_DB_PATH=/data/gateway.db

WORKDIR /app

# Install runtime dependencies
COPY requirements.txt /app/
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# libatomic1: newer Playwright drivers bundle a node binary linked against it, and the slim
# base lacks it, so `playwright install` would die with exit 127 before --with-deps runs.
RUN apt-get update && \
    apt-get install -y --no-install-recommends libatomic1 && \
    rm -rf /var/lib/apt/lists/*
RUN mkdir -p /ms-playwright && \
    pip install --upgrade pip && \
    pip install -r requirements.txt --no-cache-dir && \
    playwright install --with-deps chromium && \
    chmod -R 777 /ms-playwright

# jemalloc for the gateway process (see CMD and backend/src/gateway/util/allocator.py).
# Under glibc malloc, the parse/convert worker threads' arenas kept every freed block:
# 3.7 GB resident+swapped for ~300 MB of live memory after 2.7 days.
RUN apt-get update && \
    apt-get install -y --no-install-recommends libjemalloc2 && \
    rm -rf /var/lib/apt/lists/* && \
    test -f /usr/lib/x86_64-linux-gnu/libjemalloc.so.2

# App code and default config
COPY backend/src/gateway /app/backend/src/gateway
COPY backend/config/schemas /app/backend/config/schemas
# The v2 client library, served to consumer apps at /v2/client/python/search_gateway_client.tar.gz
COPY clients/python /app/clients/python
ENV PYTHONPATH=/app/backend/src
# The shipped files and, when present, their .local.yaml overlays
COPY provider-catalog*.yaml client-overrides*.yaml /app/

# Data dir for SQLite DB/cache
RUN useradd -ms /bin/bash appuser && mkdir -p /data && chown -R appuser:appuser /data /app
USER appuser

EXPOSE 7083
# Simple healthcheck: TCP connect to the service port (defaults to 7083)
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import socket,sys,os; s=socket.socket(); s.settimeout(2); s.connect(('127.0.0.1', int(os.environ.get('PORT','7083')))); s.close()"

# jemalloc is preloaded into uvicorn only, not set image-wide; the app removes it from its own
# environment at import so Chromium and the other subprocesses keep their own allocators.
# background_thread purges freed pages even while an arena is idle. Single worker only: a
# `--workers N` child would start without the preload.
CMD ["env", "LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2", "MALLOC_CONF=background_thread:true", \
     "uvicorn", "gateway.app:app", "--host", "0.0.0.0", "--port", "7083"]
