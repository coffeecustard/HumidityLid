# HumidityLid Lite Dashboard. One container, one SQLite file in /data.
FROM python:3.13.18-slim-bookworm
# Links the published image (ghcr.io) to this repository.
LABEL org.opencontainers.image.source=https://github.com/coffeecustard/HumidityLid

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py notify.py readings.py import_influx.py ./
COPY static ./static

# Non-root. Compose sets the real user from PUID/PGID; /data must be writable by it.
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000:1000

EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/status', timeout=5)"]

CMD ["python", "app.py"]
