"""SQLite schema and queries. Standard library only."""

import datetime
import os
import sqlite3

import readings

DEFAULT_DB_PATH = "/data/humiditylid.db"

VALUE_COLUMNS = tuple(readings.FIELDS)
_COLUMNS = ("location", "ts") + VALUE_COLUMNS

_VALUE_DDL = "\n".join(f"  {c} REAL," for c in VALUE_COLUMNS)

# CREATE TABLE IF NOT EXISTS does not alter an existing table: adding a field
# to readings.FIELDS later also needs an ALTER TABLE readings ADD COLUMN.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS readings (
  location TEXT    NOT NULL,
  ts       INTEGER NOT NULL,  -- Unix seconds, UTC
{_VALUE_DDL}
  PRIMARY KEY (location, ts)
);

-- Alert and weekly-message state, so a restart does not send again.
CREATE TABLE IF NOT EXISTS notify_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
""" + "".join(
    # So latest_status finds a column's newest value without scanning a
    # location's whole history when that column is always NULL there.
    f"CREATE INDEX IF NOT EXISTS readings_{c}_ts ON readings(location, ts) WHERE {c} IS NOT NULL;\n"
    for c in VALUE_COLUMNS
)

_INSERT = (
    f"INSERT OR IGNORE INTO readings ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)})"
)
_SELECT_SERIES = f"SELECT ts, {', '.join(VALUE_COLUMNS)} FROM readings "

BACKUP_PREFIX = "humiditylid-"
BACKUP_SUFFIX = ".db"


def connect(path):
    """Open a new connection. Use one per request; do not share across threads.

    timeout=5 is SQLite's busy timeout: wait up to 5 s for a lock.
    """
    return sqlite3.connect(path, timeout=5)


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


LIVE_PREFIX = "live:"


def insert_reading(conn, r, live=False):
    """Insert one reading. Returns True if stored, False if it was a duplicate.

    live=True (readings from the device, not the import) also marks the
    location as live in notify_state, in the same transaction: no-data alerts
    start only once a location has written to the dashboard itself.
    Commits before returning, so a True/False result means the data is durable.
    """
    cur = conn.execute(_INSERT, tuple(r))
    stored = cur.rowcount == 1
    if live:
        conn.execute(
            "INSERT OR IGNORE INTO notify_state (key, value) VALUES (?, '1')",
            (LIVE_PREFIX + r.location,),
        )
    conn.commit()
    return stored


def insert_many(conn, rows):
    """Insert reading tuples, skipping duplicates. Commits; returns the number stored."""
    before = conn.total_changes
    conn.executemany(_INSERT, rows)
    conn.commit()
    return conn.total_changes - before


def live_locations(conn):
    """Locations that have sent at least one reading to the dashboard itself."""
    return {
        key[len(LIVE_PREFIX):]
        for (key,) in conn.execute(
            "SELECT key FROM notify_state WHERE key LIKE ?", (LIVE_PREFIX + "%",)
        )
    }


def get_state(conn, key):
    """Value stored under key in notify_state, or None."""
    row = conn.execute("SELECT value FROM notify_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(conn, key, value):
    """Store value under key in notify_state and commit."""
    conn.execute(
        "INSERT INTO notify_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def delete_state(conn, key):
    """Remove key from notify_state, if present, and commit."""
    conn.execute("DELETE FROM notify_state WHERE key = ?", (key,))
    conn.commit()


def backup(db_path, backup_dir, keep=7, today=None):
    """Copy the database with SQLite's backup API and keep the newest `keep` copies.

    Returns the path of the backup written.
    """
    today = today or datetime.date.today()
    os.makedirs(backup_dir, exist_ok=True)
    dest_path = os.path.join(backup_dir, f"{BACKUP_PREFIX}{today:%Y%m%d}{BACKUP_SUFFIX}")
    tmp_path = dest_path + ".tmp"
    # A run that was killed part-way can leave a torn temp file behind;
    # backing up into it would fail every time after that.
    for leftover in (tmp_path, tmp_path + "-journal"):
        if os.path.exists(leftover):
            os.remove(leftover)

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


def latest_status(conn):
    """Latest state per location.

    A value can be missing in the newest reading (dropped at ingest), so each
    value is taken from the newest reading that has it, with its own time.
    Returns a list of dicts ordered by location.
    """
    result = []
    for location, last_seen in conn.execute(
        "SELECT location, MAX(ts) FROM readings GROUP BY location ORDER BY location"
    ).fetchall():
        entry = {"location": location, "last_seen": last_seen, "values": {}}
        for column in VALUE_COLUMNS:
            # column comes from readings.FIELDS, never from input.
            row = conn.execute(
                f"SELECT ts, {column} FROM readings "
                f"WHERE location = ? AND {column} IS NOT NULL ORDER BY ts DESC LIMIT 1",
                (location,),
            ).fetchone()
            entry["values"][column] = {"value": row[1], "ts": row[0]} if row else None
        result.append(entry)
    return result


def readings_since(conn, location, since=None):
    """Rows [ts, *VALUE_COLUMNS] in time order."""
    if since is None:
        cur = conn.execute(
            _SELECT_SERIES + "WHERE location = ? ORDER BY ts",
            (location,),
        )
    else:
        cur = conn.execute(
            _SELECT_SERIES + "WHERE location = ? AND ts >= ? ORDER BY ts",
            (location, since),
        )
    return [list(row) for row in cur]
