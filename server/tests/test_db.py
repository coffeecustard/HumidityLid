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

    def test_init_is_idempotent(self):
        db.init_db(self.path)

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
