"""HumidityLid Lite Dashboard: WSGI app and routes.

Stage 1: InfluxDB-compatible write endpoint, so the existing ESP32 firmware
works unchanged. Runtime dependency: waitress (only used in main()).
"""

import argparse
import hmac
import logging
import math
import os
import re
import sqlite3
import sys
from typing import NamedTuple, Optional

import db

log = logging.getLogger("humiditylid")

MAX_BODY_BYTES = 4096
DEFAULT_DB_PATH = "/data/humiditylid.db"
DEFAULT_PORT = 8080

LOCATION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
NUMBER_RE = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")
INT_FIELD_RE = re.compile(r"^-?\d+i$")
TS_RE = re.compile(r"^\d{1,12}$")

# field name -> (min, max), inclusive
RANGES = {
    "temperature": (-40.0, 85.0),
    "humidity": (0.0, 100.0),
    "battery_pct": (0.0, 120.0),
    "battery_voltage": (0.0, 5.0),
}


class Reading(NamedTuple):
    location: str
    ts: int
    temperature: Optional[float]
    humidity: Optional[float]
    battery_pct: Optional[float]
    battery_voltage: Optional[float]


def _parse_number(text):
    if INT_FIELD_RE.match(text):
        return float(int(text[:-1]))
    if NUMBER_RE.match(text):
        value = float(text)
        return value if math.isfinite(value) else None
    return None  # nan, inf, strings, booleans, empty


def clean_values(fields):
    """Validate the four measurement fields from a {name: text} dict.

    Returns ({name: float | None}, problems). A missing, unreadable or
    out-of-range value becomes None and is named in problems.
    """
    values, problems = {}, []
    for name, (lo, hi) in RANGES.items():
        value = None
        text = fields.get(name)
        if text is None or text == "":
            problems.append(f"missing {name}")
        else:
            value = _parse_number(text)
            if value is None:
                problems.append(f"unreadable {name}")
            elif not lo <= value <= hi:
                problems.append(f"{name} out of range")
                value = None
        values[name] = value
    return values, problems


def parse_line(line):
    """Parse one line of InfluxDB line protocol as the firmware sends it.

    Returns a Reading, or None if the line cannot be stored at all.
    A value that is unreadable or out of range becomes None in the Reading.
    """
    reading, _ = parse_line_reason(line)
    return reading


def parse_line_reason(line):
    """Like parse_line, but returns (Reading | None, problems).

    problems is a list of strings: why the line was dropped, or which values
    were dropped from a reading that is still stored.
    """
    parts = line.strip().split(" ")
    if len(parts) != 3:
        return None, ["expected 'measurement,tags fields timestamp'"]
    head, fields_text, ts_text = parts

    head_parts = head.split(",")
    if head_parts[0] != "environment":
        return None, ["measurement is not 'environment'"]
    tags = {}
    for tag in head_parts[1:]:
        key, sep, value = tag.partition("=")
        if not sep:
            return None, ["malformed tag"]
        tags[key] = value
    location = tags.get("location", "")
    if not LOCATION_RE.match(location):
        return None, ["invalid location"]

    if not TS_RE.match(ts_text) or int(ts_text) <= 0:
        return None, ["invalid timestamp"]

    fields = {}
    for field in fields_text.split(","):
        key, sep, value = field.partition("=")
        if sep:
            fields[key] = value

    values, problems = clean_values(fields)

    if all(v is None for v in values.values()):
        return None, problems + ["no readable values"]

    return Reading(location=location, ts=int(ts_text), **values), problems


def _respond(start_response, status, body=b"", content_type="text/plain; charset=utf-8"):
    headers = [("Content-Length", str(len(body)))]
    if body:
        headers.append(("Content-Type", content_type))
    start_response(status, headers)
    return [body]


def _authorized(environ, token):
    header = environ.get("HTTP_AUTHORIZATION", "")
    scheme, _, supplied = header.partition(" ")
    if scheme != "Token" or not supplied:
        return False
    return hmac.compare_digest(supplied.strip().encode(), token.encode())


def _read_body(environ):
    """Return the body bytes, or None if it is larger than MAX_BODY_BYTES."""
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > MAX_BODY_BYTES:
        return None
    stream = environ["wsgi.input"]
    data = stream.read(min(length, MAX_BODY_BYTES + 1)) if length else stream.read(MAX_BODY_BYTES + 1)
    if len(data) > MAX_BODY_BYTES:
        return None
    return data


def make_app(token, db_path):
    if not token:
        raise ValueError("WRITE_TOKEN must not be empty")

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
                readings.append(reading)

        if readings:
            try:
                conn = db.connect(db_path)
                try:
                    for reading in readings:
                        if not db.insert_reading(conn, reading):
                            log.info("duplicate ignored: %s %d", reading.location, reading.ts)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                log.error("database error, reading not stored: %s", exc)
                return _respond(start_response, "500 Internal Server Error", b"database error\n")

        return _respond(start_response, "204 No Content")

    def application(environ, start_response):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET")
        if path == "/api/v2/write":
            if method != "POST":
                start_response("405 Method Not Allowed", [("Allow", "POST"), ("Content-Length", "0")])
                return [b""]
            return handle_write(environ, start_response)
        return _respond(start_response, "404 Not Found", b"not found\n")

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
    db_path = os.environ.get("DB_PATH") or DEFAULT_DB_PATH

    db.init_db(db_path)
    app = make_app(token, db_path)

    import waitress  # the only runtime dependency

    log.info("listening on %s:%d, database %s", args.host, args.port, db_path)
    waitress.serve(app, host=args.host, port=args.port, max_request_body_size=MAX_BODY_BYTES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
