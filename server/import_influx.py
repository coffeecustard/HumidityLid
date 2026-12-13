"""One-time import of all readings from InfluxDB 2.x into SQLite.

    docker compose run --rm dashboard python import_influx.py

Settings (environment): INFLUX_URL, INFLUX_TOKEN (read access),
INFLUX_ORG_ID, INFLUX_BUCKET, and DB_PATH as for the dashboard.

Uses INSERT OR IGNORE, so running it again adds nothing. It only writes
rows; it never sends notifications.
"""

import csv
import datetime
import io
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request

import db
from app import DEFAULT_DB_PATH, LOCATION_RE, Reading, clean_values

FIELDS = ("temperature", "humidity", "battery_pct", "battery_voltage")
BATCH_SIZE = 1000
TIMEOUT_SECONDS = 300


def flux_string(value):
    """Quote a value as a Flux string literal."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${")
    return f'"{escaped}"'


def build_query(bucket):
    keep = ", ".join(json.dumps(c) for c in ("_time", "location") + FIELDS)
    return (
        f"from(bucket: {flux_string(bucket)})\n"
        "  |> range(start: 0)\n"
        '  |> filter(fn: (r) => r._measurement == "environment")\n'
        f"  |> filter(fn: (r) => contains(value: r._field, set: [{', '.join(json.dumps(f) for f in FIELDS)}]))\n"
        '  |> pivot(rowKey: ["_time", "location"], columnKey: ["_field"], valueColumn: "_value")\n'
        f"  |> keep(columns: [{keep}])\n"
        "  |> group()\n"
        '  |> sort(columns: ["_time"])\n'
    )


def parse_time(text):
    """RFC3339 from InfluxDB (e.g. 2026-12-13T10:00:00Z or with nanoseconds) to Unix seconds."""
    if not text:
        return None
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Drop fractional seconds; Python accepts at most 6 digits and the
    # firmware writes whole seconds anyway.
    if "." in text:
        head, _, rest = text.partition(".")
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        text = head + rest[i:]
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp())


def iter_csv_rows(lines):
    """Yield dicts from InfluxDB's CSV response.

    The response holds one or more tables separated by blank lines, each with
    its own header row. An error is returned as a table with an 'error' column.
    """
    header = None
    for row in csv.reader(lines):
        if not row or all(cell == "" for cell in row):
            header = None
            continue
        if row[0].startswith("#"):
            continue  # annotation rows, if any
        if header is None:
            header = row
            continue
        record = dict(zip(header, row))
        if "error" in header and "_time" not in header:
            raise RuntimeError(f"InfluxDB query error: {record.get('error')}")
        yield record


def to_reading(record):
    """Convert a CSV record to a Reading, or (None, reason)."""
    location = record.get("location") or ""
    if not LOCATION_RE.match(location):
        return None, "invalid location"
    ts = parse_time(record.get("_time"))
    if ts is None or ts <= 0:
        return None, "invalid time"
    values, _ = clean_values({f: record.get(f) for f in FIELDS})
    if all(v is None for v in values.values()):
        return None, "no readable values"
    return Reading(location=location, ts=ts, **values), None


def query_influx(url, token, org_id, bucket):
    """POST the Flux query and return a text stream of the CSV response."""
    endpoint = url.rstrip("/") + "/api/v2/query?" + urllib.parse.urlencode({"orgID": org_id})
    body = json.dumps({
        "query": build_query(bucket),
        "type": "flux",
        "dialect": {"header": True, "annotations": [], "delimiter": ","},
    }).encode()
    request = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Authorization": f"Token {token}",
        "Content-Type": "application/json",
        "Accept": "application/csv",
        "Accept-Encoding": "identity",
    })
    response = urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)
    return io.TextIOWrapper(response, encoding="utf-8", newline="")


def run_import(lines, db_path, out=None):
    """Import CSV lines into SQLite. Returns a stats dict."""
    out = out or sys.stdout
    db.init_db(db_path)
    stats = {"read": 0, "inserted": 0, "duplicate": 0, "invalid": 0, "first": None, "last": None}
    invalid_reasons = {}

    conn = db.connect(db_path)
    try:
        batch = []

        def flush():
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO readings "
                "(location, ts, temperature, humidity, battery_pct, battery_voltage) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            conn.commit()
            added = conn.total_changes - before
            stats["inserted"] += added
            stats["duplicate"] += len(batch) - added
            batch.clear()

        for record in iter_csv_rows(lines):
            stats["read"] += 1
            reading, reason = to_reading(record)
            if reading is None:
                stats["invalid"] += 1
                invalid_reasons[reason] = invalid_reasons.get(reason, 0) + 1
                continue
            stats["first"] = reading.ts if stats["first"] is None else min(stats["first"], reading.ts)
            stats["last"] = reading.ts if stats["last"] is None else max(stats["last"], reading.ts)
            batch.append(tuple(reading))
            if len(batch) >= BATCH_SIZE:
                flush()
        if batch:
            flush()
    finally:
        conn.close()

    stats["invalid_reasons"] = invalid_reasons
    print_stats(stats, out)
    return stats


def _fmt_ts(ts):
    if ts is None:
        return "-"
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def print_stats(stats, out):
    skipped = stats["duplicate"] + stats["invalid"]
    print(f"Rows read:      {stats['read']}", file=out)
    print(f"Inserted:       {stats['inserted']}", file=out)
    print(f"Skipped:        {skipped} "
          f"({stats['duplicate']} already present, {stats['invalid']} invalid)", file=out)
    for reason, n in sorted(stats["invalid_reasons"].items()):
        print(f"  invalid, {reason}: {n}", file=out)
    print(f"First reading:  {_fmt_ts(stats['first'])}", file=out)
    print(f"Last reading:   {_fmt_ts(stats['last'])}", file=out)


def main():
    settings = {name: os.environ.get(name, "").strip()
                for name in ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG_ID", "INFLUX_BUCKET")}
    missing = [name for name, value in settings.items() if not value]
    if missing:
        print(f"Missing settings: {', '.join(missing)}", file=sys.stderr)
        return 2
    db_path = os.environ.get("DB_PATH") or DEFAULT_DB_PATH

    print(f"Importing bucket {settings['INFLUX_BUCKET']!r} into {db_path}")
    try:
        stream = query_influx(settings["INFLUX_URL"], settings["INFLUX_TOKEN"],
                              settings["INFLUX_ORG_ID"], settings["INFLUX_BUCKET"])
        with stream:
            run_import(stream, db_path)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"InfluxDB returned HTTP {exc.code}: {detail}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
