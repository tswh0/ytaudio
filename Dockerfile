FROM python:3.13-alpine AS builder

WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt \
 && rm -rf /opt/venv/lib/python3.13/site-packages/pip* /opt/venv/bin/pip*

FROM python:3.13-alpine

RUN apk add --no-cache bash ffmpeg nodejs \
 && rm -rf /usr/local/lib/python3.13/ensurepip /usr/local/lib/python3.13/site-packages/pip* /usr/local/bin/pip* \
 && addgroup -g 10001 -S ytaudio \
 && adduser -u 10001 -S -G ytaudio -H -s /sbin/nologin ytaudio \
 && mkdir -p /app /output \
 && chown 10001:10001 /output

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY ytaudio app.py ./
COPY static ./static
RUN chmod +x /app/ytaudio

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    OUTPUT_DIR=/output \
    TMPDIR=/tmp

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]

CMD ["/opt/venv/bin/uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log", "--log-level", "warning", "--no-server-header"]
