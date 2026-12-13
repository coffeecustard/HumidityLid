"""SQLite schema and queries. Standard library only."""

import datetime
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
  location        TEXT    NOT NULL,
  ts              INTEGER NOT NULL,  -- Unix seconds, UTC
  temperature     REAL,
  humidity        REAL,
  battery_pct     REAL,
  battery_voltage REAL,
  PRIMARY KEY (location, ts)
);
"""

BACKUP_PREFIX = "humiditylid-"
BACKUP_SUFFIX = ".db"


def connect(path):
    """Open a new connection. Use one per request; do not share across threads."""
    conn = sqlite3.connect(path, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(path):
    """Create the database file, schema and WAL mode. Safe to call repeatedly."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def insert_reading(conn, r):
    """Insert one reading. Returns True if stored, False if it was a duplicate.

    Commits before returning, so a True/False result means the data is durable.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO readings "
        "(location, ts, temperature, humidity, battery_pct, battery_voltage) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (r.location, r.ts, r.temperature, r.humidity, r.battery_pct, r.battery_voltage),
    )
    conn.commit()
    return cur.rowcount == 1


def backup(db_path, backup_dir, keep=7, today=None):
    """Copy the database with SQLite's backup API and keep the newest `keep` copies.

    Returns the path of the backup written.
    """
    today = today or datetime.date.today()
    os.makedirs(backup_dir, exist_ok=True)
    dest_path = os.path.join(backup_dir, f"{BACKUP_PREFIX}{today:%Y%m%d}{BACKUP_SUFFIX}")
    tmp_path = dest_path + ".tmp"

    src = connect(db_path)
    try:
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp_path, dest_path)

    names = sorted(
        n for n in os.listdir(backup_dir)
        if n.startswith(BACKUP_PREFIX) and n.endswith(BACKUP_SUFFIX)
    )
    for old in names[:-keep] if keep > 0 else names:
        os.remove(os.path.join(backup_dir, old))
    return dest_path
