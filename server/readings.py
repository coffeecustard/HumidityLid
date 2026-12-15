"""The readings schema: value fields, their valid ranges, and line parsing.

FIELDS is the one place the measurement fields are defined. The database
columns (db.py), the import (import_influx.py) and the read API all follow it.
Standard library only.
"""

import collections
import math
import re

# field name -> (min, max), inclusive. Order is the column order everywhere.
FIELDS = {
    "temperature": (-40.0, 85.0),
    "humidity": (0.0, 100.0),
    "battery_pct": (0.0, 120.0),
    "battery_voltage": (0.0, 5.0),
}

# Humidity levels, lowest first: each starts at "from" (%) and runs up to the
# next one. Same levels as the device's display. The dashboard gets them from
# /api/status; notify.py derives its weekly "All good" limit from them.
HUMIDITY_LEVELS = [
    {"key": "dry", "label": "Dry", "from": 0},
    {"key": "watch", "label": "Watch", "from": 15},
    {"key": "warning", "label": "Warning", "from": 18},
    {"key": "critical", "label": "Critical", "from": 20},
]

# Battery levels, highest first: each applies at or below "at_most" (%), as the
# firmware's BATTERY_WARNING / BATTERY_CRITICAL / BATTERY_EMERGENCY. Above the
# first one the battery is fine. The dashboard colours the battery icon by them.
BATTERY_LEVELS = [
    {"key": "warning", "at_most": 30},
    {"key": "critical", "at_most": 15},
    {"key": "emergency", "at_most": 5},
]

# Battery is low at or below this (%): the weekly summary reports it.
BATTERY_LOW_PCT = BATTERY_LEVELS[0]["at_most"]

# Fields a reading may leave out without it being a problem. The CircuitPython
# firmware omits the battery fields when the board has no battery monitor.
OPTIONAL = frozenset({"battery_pct", "battery_voltage"})

# location: str, ts: int (Unix seconds), then one float | None per field.
Reading = collections.namedtuple("Reading", ["location", "ts", *FIELDS])

LOCATION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
NUMBER_RE = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")
INT_FIELD_RE = re.compile(r"^-?\d+i$")
TS_RE = re.compile(r"^\d{1,12}$")


def _parse_number(text):
    if INT_FIELD_RE.match(text):
        return float(int(text[:-1]))
    if NUMBER_RE.match(text):
        value = float(text)
        return value if math.isfinite(value) else None
    return None  # nan, inf, strings, booleans, empty


def clean_values(fields):
    """Validate the measurement fields from a {name: text} dict.

    Returns ({name: float | None}, problems). A missing, unreadable or
    out-of-range value becomes None and is named in problems, except that a
    missing OPTIONAL field is not a problem.
    """
    values, problems = {}, []
    for name, (lo, hi) in FIELDS.items():
        value = None
        text = fields.get(name)
        if text is None or text == "":
            if name not in OPTIONAL:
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

    Returns (Reading | None, problems). The Reading is None if the line
    cannot be stored at all; a value that is unreadable or out of range
    becomes None in the Reading. problems is a list of strings: why the line
    was dropped, or which values were dropped from a reading that is still
    stored.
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
