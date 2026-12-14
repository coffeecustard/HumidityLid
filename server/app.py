"""HumidityLid Lite Dashboard: WSGI app and routes.

- POST /api/v2/write: InfluxDB-compatible write, so the existing ESP32
  firmware works unchanged.
- GET /api/status, GET /api/readings: read API (no login; LAN/WireGuard only).
- Everything else: files from static/.

main() also starts the scheduled checks in notify.py (ntfy alerts, weekly
summary, daily backup).

Runtime dependency: waitress (only used in main()).
"""

import argparse
import hmac
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.parse

import db
import notify
import readings
from readings import LOCATION_RE, parse_line_reason

log = logging.getLogger("humiditylid")

# Request body cap. waitress enforces it (max_request_body_size in main), since
# it buffers the whole body before the app runs; _read_body's bounded read is a
# backstop for other WSGI servers and the tests.
MAX_BODY_BYTES = 4096
DEFAULT_PORT = 8080
DEFAULT_NO_DATA_HOURS = 24
# Readings dated further ahead of the server clock are dropped: one bad
# timestamp would otherwise stay "last seen" and silence no-data alerts.
MAX_FUTURE_SECONDS = 600
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# range name -> seconds back from now (None = all)
READ_RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "1y": 365 * 86400, "all": None}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

SECURITY_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    # ECharts tooltips use inline style attributes, hence 'unsafe-inline' for styles only.
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
     "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
     "form-action 'none'"),
]

def _respond(start_response, status, body=b"", content_type="text/plain; charset=utf-8",
             extra_headers=(), head=False):
    headers = [("Content-Length", str(len(body)))]
    if body:
        headers.append(("Content-Type", content_type))
    headers.extend(extra_headers)
    headers.extend(SECURITY_HEADERS)
    start_response(status, headers)
    return [b""] if head else [body]


def _json(start_response, status, data, head=False):
    body = json.dumps(data, separators=(",", ":")).encode()
    return _respond(start_response, status, body, "application/json",
                    [("Cache-Control", "no-store")], head=head)


def _method_not_allowed(start_response, allow):
    return _respond(start_response, "405 Method Not Allowed", b"method not allowed\n",
                    extra_headers=[("Allow", allow)])


def scan_static(static_dir):
    """Map URL path -> (file path, content type) for every file in static_dir.

    Only files found here are ever served, so no request path can reach
    anything outside the folder.
    """
    files = {}
    if not os.path.isdir(static_dir):
        return files
    for root, dirs, names in os.walk(static_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, static_dir).replace(os.sep, "/")
            ext = os.path.splitext(name)[1].lower()
            content_type = CONTENT_TYPES.get(ext, "text/plain; charset=utf-8" if ext == "" else "application/octet-stream")
            files["/" + rel] = (full, content_type)
    if "/index.html" in files:
        files["/"] = files["/index.html"]
    return files


def _authorized(environ, token):
    header = environ.get("HTTP_AUTHORIZATION", "")
    scheme, _, supplied = header.partition(" ")
    if scheme != "Token" or not supplied:
        return False
    return hmac.compare_digest(supplied.strip().encode(), token.encode())


def _read_body(environ):
    """Return the body bytes, or None if it is larger than MAX_BODY_BYTES."""
    data = environ["wsgi.input"].read(MAX_BODY_BYTES + 1)
    if len(data) > MAX_BODY_BYTES:
        return None
    return data


def make_app(token, db_path, no_data_hours=DEFAULT_NO_DATA_HOURS, static_dir=STATIC_DIR,
             clock=time.time):
    if not token:
        raise ValueError("WRITE_TOKEN must not be empty")
    static_files = scan_static(static_dir)

    def handle_write(environ, start_response):
        if not _authorized(environ, token):
            return _respond(start_response, "401 Unauthorized", b"unauthorized\n")

        body = _read_body(environ)
        if body is None:
            return _respond(start_response, "413 Payload Too Large", b"body too large\n")

        text = body.decode("utf-8", errors="replace")
        readings = []
        for line in text.splitlines():
            if not line.strip():
                continue
            reading, problems = parse_line_reason(line)
            if reading is None:
                log.warning("dropped reading (%s): %r", "; ".join(problems), line[:200])
            else:
                if problems:
                    log.warning("dropped values (%s), stored the rest: %r",
                                "; ".join(problems), line[:200])
                if reading.ts > clock() + MAX_FUTURE_SECONDS:
                    log.warning("dropped reading (timestamp in the future): %r", line[:200])
                    continue
                readings.append(reading)

        if readings:
            try:
                conn = db.connect(db_path)
                try:
                    for reading in readings:
                        if not db.insert_reading(conn, reading, live=True):
                            log.info("duplicate ignored: %s %d", reading.location, reading.ts)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                log.error("database error, reading not stored: %s", exc)
                return _respond(start_response, "500 Internal Server Error", b"database error\n")

        return _respond(start_response, "204 No Content")

    def handle_status(environ, start_response, head):
        try:
            conn = db.connect(db_path)
            try:
                locations = db.latest_status(conn)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            log.error("database error in /api/status: %s", exc)
            return _json(start_response, "500 Internal Server Error", {"error": "database error"})
        return _json(start_response, "200 OK", {
            "now": int(clock()),
            "no_data_hours": no_data_hours,
            "humidity_levels": readings.HUMIDITY_LEVELS,
            "battery_low_pct": readings.BATTERY_LOW_PCT,
            "locations": locations,
        }, head=head)

    def handle_readings(environ, start_response, head):
        query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
        location = query.get("location", [""])[0]
        range_name = query.get("range", ["30d"])[0]
        if not LOCATION_RE.match(location):
            return _json(start_response, "400 Bad Request", {"error": "invalid location"})
        if range_name not in READ_RANGES:
            return _json(start_response, "400 Bad Request",
                         {"error": "range must be one of " + ", ".join(READ_RANGES)})
        now = int(clock())
        seconds = READ_RANGES[range_name]
        since = None if seconds is None else now - seconds
        try:
            conn = db.connect(db_path)
            try:
                points = db.readings_since(conn, location, since)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            log.error("database error in /api/readings: %s", exc)
            return _json(start_response, "500 Internal Server Error", {"error": "database error"})
        return _json(start_response, "200 OK", {
            "location": location,
            "range": range_name,
            "from": since,
            "to": now,
            "columns": ["ts"] + list(db.VALUE_COLUMNS),
            "points": points,
        }, head=head)

    def handle_static(environ, start_response, path, head):
        entry = static_files.get(path)
        if entry is None:
            return _respond(start_response, "404 Not Found", b"not found\n", head=head)
        full, content_type = entry
        try:
            st = os.stat(full)
            etag = f'"{st.st_size:x}-{st.st_mtime_ns:x}"'
            cache = [("Cache-Control", "no-cache"), ("ETag", etag)]
            if environ.get("HTTP_IF_NONE_MATCH") == etag:
                start_response("304 Not Modified", cache + SECURITY_HEADERS)
                return [b""]
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return _respond(start_response, "404 Not Found", b"not found\n", head=head)
        return _respond(start_response, "200 OK", body, content_type, cache, head=head)

    def application(environ, start_response):
        path = environ.get("PATH_INFO", "") or "/"
        method = environ.get("REQUEST_METHOD", "GET")
        head = method == "HEAD"

        if path == "/api/v2/write":
            if method != "POST":
                return _method_not_allowed(start_response, "POST")
            return handle_write(environ, start_response)

        if method not in ("GET", "HEAD"):
            return _method_not_allowed(start_response, "GET, HEAD")
        if path == "/api/status":
            return handle_status(environ, start_response, head)
        if path == "/api/readings":
            return handle_readings(environ, start_response, head)
        if path.startswith("/api/"):
            return _respond(start_response, "404 Not Found", b"not found\n", head=head)
        return handle_static(environ, start_response, path, head)

    return application


def main(argv=None):
    parser = argparse.ArgumentParser(description="HumidityLid Lite Dashboard")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    token = os.environ.get("WRITE_TOKEN", "").strip()
    if not token:
        log.error("WRITE_TOKEN is empty; refusing to start")
        return 2
    db_path = os.environ.get("DB_PATH") or db.DEFAULT_DB_PATH
    try:
        no_data_hours = float(os.environ.get("NO_DATA_HOURS") or DEFAULT_NO_DATA_HOURS)
        if not no_data_hours > 0:
            raise ValueError
    except ValueError:
        log.error("NO_DATA_HOURS must be a positive number; refusing to start")
        return 2
    if no_data_hours.is_integer():
        no_data_hours = int(no_data_hours)
    try:
        settings = notify.parse_settings(os.environ)
    except notify.SettingsError as exc:
        log.error("%s; refusing to start", exc)
        return 2

    db.init_db(db_path)
    app = make_app(token, db_path, no_data_hours=no_data_hours)
    if settings["ntfy_url"] is None:
        log.info("ntfy not configured; notifications off")
        send = None
    else:
        send = notify.ntfy_sender(settings["ntfy_url"])
    checker = notify.Checker(
        db_path,
        send,
        no_data_hours,
        settings["weekly_day"],
        settings["weekly_time"],
        backup_dir=os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups"),
    )
    notify.start_thread(checker)

    import waitress  # the only runtime dependency

    log.info("listening on %s:%d, database %s", args.host, args.port, db_path)
    waitress.serve(app, host=args.host, port=args.port, max_request_body_size=MAX_BODY_BYTES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
