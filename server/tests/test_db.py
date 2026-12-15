import datetime
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import db  # noqa: E402
from readings import Reading  # noqa: E402


class DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "sub", "test.db")
        db.init_db(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_and_wal(self):
        conn = db.connect(self.path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            cols = [r[1] for r in conn.execute("PRAGMA table_info(readings)")]
            pk = [r[1] for r in conn.execute("PRAGMA table_info(readings)") if r[5]]
        finally:
            conn.close()
        self.assertEqual(mode, "wal")
        self.assertEqual(cols, ["location", "ts", "temperature", "humidity",
                                "battery_pct", "battery_voltage"])
        self.assertEqual(pk, ["location", "ts"])

    def test_connect_sets_busy_timeout(self):
        conn = db.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        finally:
            conn.close()

    def test_init_is_idempotent(self):
        db.init_db(self.path)

    def _index_names(self):
        conn = db.connect(self.path)
        try:
            return {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'readings'")}
        finally:
            conn.close()

    def test_status_lookups_use_partial_indexes(self):
        conn = db.connect(self.path)
        try:
            db.insert_reading(conn, Reading("bucket", 1, 20.0, 10.0, None, None))
            # Capture the exact per-column queries latest_status runs.
            statements = []
            conn.set_trace_callback(statements.append)
            db.latest_status(conn)
            conn.set_trace_callback(None)
            for column in db.VALUE_COLUMNS:
                with self.subTest(column=column):
                    sql = next(s for s in statements
                               if f"{column} IS NOT NULL" in s and "LIMIT 1" in s)
                    plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
                    self.assertIn(f"USING INDEX readings_{column}_ts", plan)
        finally:
            conn.close()

    def test_init_adds_indexes_to_existing_database(self):
        conn = db.connect(self.path)
        try:
            for column in db.VALUE_COLUMNS:
                conn.execute(f"DROP INDEX readings_{column}_ts")
            db.insert_reading(conn, Reading("bucket", 1, 20.0, 10.0, None, None))
        finally:
            conn.close()
        expected = {f"readings_{c}_ts" for c in db.VALUE_COLUMNS}
        self.assertFalse(expected & self._index_names())
        db.init_db(self.path)
        db.init_db(self.path)
        self.assertLessEqual(expected, self._index_names())

    def test_insert_and_duplicate(self):
        r = Reading("bucket", 1797196800, 21.3, 12.4, 71.0, 3.89)
        conn = db.connect(self.path)
        try:
            self.assertTrue(db.insert_reading(conn, r))
            self.assertFalse(db.insert_reading(conn, r._replace(humidity=50.0)))
            self.assertTrue(db.insert_reading(conn, r._replace(ts=r.ts + 1)))
            rows = conn.execute("SELECT location, ts, humidity FROM readings ORDER BY ts").fetchall()
        finally:
            conn.close()
        # The first value wins on a duplicate.
        self.assertEqual(rows, [("bucket", 1797196800, 12.4), ("bucket", 1797196801, 12.4)])

    def test_backup_copies_and_keeps_seven(self):
        conn = db.connect(self.path)
        db.insert_reading(conn, Reading("bucket", 1, 20.0, 10.0, 50.0, 3.7))
        conn.close()

        backup_dir = os.path.join(self.tmp.name, "backups")
        start = datetime.date(2026, 12, 1)
        for i in range(10):
            last = db.backup(self.path, backup_dir, keep=7, today=start + datetime.timedelta(days=i))

        names = sorted(os.listdir(backup_dir))
        self.assertEqual(len(names), 7)
        self.assertEqual(names[0], "humiditylid-20261204.db")
        self.assertEqual(names[-1], "humiditylid-20261210.db")

        copy = sqlite3.connect(last)
        try:
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 1)
        finally:
            copy.close()

    def test_backup_same_day_overwrites(self):
        backup_dir = os.path.join(self.tmp.name, "backups")
        day = datetime.date(2026, 12, 13)
        db.backup(self.path, backup_dir, today=day)
        db.backup(self.path, backup_dir, today=day)
        self.assertEqual(os.listdir(backup_dir), ["humiditylid-20261213.db"])


if __name__ == "__main__":
    unittest.main()
