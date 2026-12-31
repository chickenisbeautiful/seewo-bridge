# seewo-bridge: a standard-library-only Python service (no package index needed at build time).
# Behind a mirror, build with:  docker compose build --build-arg BASE_IMAGE=<mirror>/library/python:3.12-slim
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data

# CA certificates for HTTPS to the Seewo API and the upload storage. Slim images
# already carry them; the guard keeps the layer empty when they do.
RUN if [ ! -e /etc/ssl/certs/ca-certificates.crt ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends ca-certificates \
        && rm -rf /var/lib/apt/lists/*; \
    fi \
    && groupadd --system --gid 10001 seewo \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin seewo \
    && mkdir -p /data \
    && chown seewo:seewo /data \
    && chmod 700 /data

WORKDIR /app
COPY app/ ./
RUN chown -R root:root /app && chmod -R u=rwX,go=rX /app

USER seewo
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "-m", "seewo_bridge"]
