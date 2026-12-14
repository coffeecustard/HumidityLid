"""Notifications and scheduled jobs, with a fake clock and a fake ntfy."""

import datetime
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app  # noqa: E402
import db  # noqa: E402
import notify  # noqa: E402
import readings  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=-5))  # fixed offset keeps tests DST-free
HOUR = 3600
DAY = 24 * HOUR
SUN = 6


def local_ts(y, mo, d, h=0, mi=0):
    return int(datetime.datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp())


# Sunday 2026-12-13 12:00 local, six hours before the weekly slot.
NOW = local_ts(2026, 12, 13, 12)


class FakeNtfy:
    """Records messages; can be told to fail."""

    def __init__(self):
        self.sent = []
        self.fail = False

    def __call__(self, title, message, priority="default", tags=""):
        if self.fail:
            return False
        self.sent.append({"title": title, "message": message, "priority": priority, "tags": tags})
        return True

    def alerts(self):
        """Messages other than the weekly summary."""
        return [m for m in self.sent if not m["title"].startswith("HumidityLid")]

    def titles(self):
        """Titles of alerts, leaving out weekly summaries."""
        return [m["title"] for m in self.alerts()]


class CheckerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.backups = os.path.join(self.tmp.name, "backups")
        db.init_db(self.db_path)
        self.ntfy = FakeNtfy()
        self.checker = notify.Checker(self.db_path, self.ntfy, 24, SUN, (18, 0),
                                      backup_dir=self.backups, tz=TZ)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, ts, location="bucket", humidity=12.4, battery=71.0, live=True):
        """Store a reading as the device would (live) or as the import does."""
        conn = db.connect(self.db_path)
        try:
            db.insert_reading(conn, readings.Reading(location, ts, 21.3, humidity, battery, 3.89), live=live)
        finally:
            conn.close()

    def state(self, key):
        conn = db.connect(self.db_path)
        try:
            return db.get_state(conn, key)
        finally:
            conn.close()


class NoDataTest(CheckerTestBase):
    def test_alert_once_then_back_online_once(self):
        self.add(NOW)
        self.checker.run_once(NOW)                    # first sight: nothing sent
        self.checker.run_once(NOW + 24 * HOUR)        # exactly 24 h: not yet
        self.assertEqual(self.ntfy.titles(), [])

        self.checker.run_once(NOW + 24 * HOUR + 60)
        self.checker.run_once(NOW + 30 * HOUR)        # still stale: no repeat
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])
        self.assertEqual(self.ntfy.alerts()[0]["priority"], "high")
        self.assertIn("24 h", self.ntfy.alerts()[0]["message"])
        self.assertIn("2026-12-13 12:00", self.ntfy.alerts()[0]["message"])

        self.add(NOW + 31 * HOUR, humidity=13.0, battery=65)
        self.checker.run_once(NOW + 31 * HOUR + 60)
        self.checker.run_once(NOW + 31 * HOUR + 120)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket", "bucket back online"])
        self.assertIn("31 h", self.ntfy.alerts()[1]["message"])
        self.assertIn("humidity 13.0%", self.ntfy.alerts()[1]["message"])

        # A second outage alerts again.
        self.checker.run_once(NOW + 56 * HOUR)
        self.assertEqual(self.ntfy.titles()[-1], "No data from bucket")
        self.assertEqual(len(self.ntfy.alerts()), 3)

    def test_per_location(self):
        self.add(NOW, "bucket")
        self.add(NOW + 20 * HOUR, "dryer")
        self.checker.run_once(NOW)
        self.checker.run_once(NOW + 25 * HOUR)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])

    def test_failed_send_is_retried(self):
        self.add(NOW)
        self.checker.run_once(NOW)
        self.ntfy.fail = True
        self.checker.run_once(NOW + 25 * HOUR)
        self.assertEqual(self.ntfy.alerts(), [])
        self.ntfy.fail = False
        self.checker.run_once(NOW + 25 * HOUR + 60)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])

        self.add(NOW + 26 * HOUR)
        self.ntfy.fail = True
        self.checker.run_once(NOW + 26 * HOUR + 60)
        self.ntfy.fail = False
        self.checker.run_once(NOW + 26 * HOUR + 120)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket", "bucket back online"])

    def test_restart_does_not_resend(self):
        self.add(NOW)
        self.checker.run_once(NOW)
        self.checker.run_once(NOW + 25 * HOUR)
        restarted = notify.Checker(self.db_path, self.ntfy, 24, SUN, (18, 0), tz=TZ)
        restarted.run_once(NOW + 25 * HOUR + 60)
        self.assertEqual(len(self.ntfy.alerts()), 1)

    def test_imported_old_data_sends_nothing(self):
        # As after the InfluxDB import: history that ended long ago.
        for i in range(10):
            self.add(NOW - 400 * DAY + i * HOUR, "old-box", live=False)
        self.checker.run_once(NOW)
        self.checker.run_once(NOW + HOUR)
        self.assertEqual(self.ntfy.alerts(), [])
        # More old rows (a second import run) still send nothing.
        self.add(NOW - 300 * DAY, "old-box", live=False)
        self.checker.run_once(NOW + 2 * HOUR)
        self.assertEqual(self.ntfy.alerts(), [])
        # The device coming back is quiet too (no alert was ever sent), but a
        # later outage alerts as usual.
        self.add(NOW + 3 * HOUR, "old-box")
        self.checker.run_once(NOW + 3 * HOUR)
        self.assertEqual(self.ntfy.alerts(), [])
        self.checker.run_once(NOW + 28 * HOUR)
        self.assertEqual(self.ntfy.titles(), ["No data from old-box"])

    def test_cutover_gap_after_import_sends_nothing(self):
        # README cutover: dashboard running, recent history imported, but the
        # device keeps writing to InfluxDB for days before HOST_PORT moves.
        for i in range(48):
            self.add(NOW - i * HOUR, "bucket", live=False)
        for hours in (0, 25, 48, 72, 96):
            self.checker.run_once(NOW + hours * HOUR)
        # A second import run with newer InfluxDB rows changes nothing either.
        self.add(NOW + 90 * HOUR, "bucket", live=False)
        self.checker.run_once(NOW + 120 * HOUR)
        self.assertEqual(self.ntfy.alerts(), [])
        # After cutover the device writes here; from then on outages alert.
        self.add(NOW + 121 * HOUR, "bucket")
        self.checker.run_once(NOW + 121 * HOUR)
        self.checker.run_once(NOW + 146 * HOUR)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])

    def set_state(self, key, value):
        conn = db.connect(self.db_path)
        try:
            db.set_state(conn, key, value)
        finally:
            conn.close()

    def test_state_key_lifecycle(self):
        self.add(NOW)
        self.checker.run_once(NOW)                    # fresh: no state written
        self.assertIsNone(self.state("no_data:bucket"))

        self.ntfy.fail = True
        self.checker.run_once(NOW + 25 * HOUR)        # failed send: still absent
        self.assertIsNone(self.state("no_data:bucket"))
        self.ntfy.fail = False
        self.checker.run_once(NOW + 25 * HOUR + 60)
        self.checker.run_once(NOW + 26 * HOUR)        # not repeated
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])
        self.assertEqual(self.state("no_data:bucket"), str(NOW))

        self.add(NOW + 27 * HOUR)
        self.ntfy.fail = True
        self.checker.run_once(NOW + 27 * HOUR + 60)   # failed: key kept
        self.assertEqual(self.state("no_data:bucket"), str(NOW))
        self.ntfy.fail = False
        self.checker.run_once(NOW + 27 * HOUR + 120)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket", "bucket back online"])
        self.assertIsNone(self.state("no_data:bucket"))

    def test_live_location_already_stale_alerts(self):
        # The live gate decides what is checked; a stale live location alerts.
        self.add(NOW)
        self.checker.run_once(NOW + 25 * HOUR)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])

    def test_old_json_alerted_then_back_online(self):
        self.add(NOW)
        self.set_state("no_data:bucket", json.dumps({"alerted": True, "silent": False, "last_seen": NOW}))
        self.checker.run_once(NOW + 30 * HOUR)        # still stale: no repeat
        self.assertEqual(self.ntfy.alerts(), [])
        self.add(NOW + 31 * HOUR)
        self.checker.run_once(NOW + 31 * HOUR + 60)
        self.assertEqual(self.ntfy.titles(), ["bucket back online"])
        self.assertIn("31 h", self.ntfy.alerts()[0]["message"])
        self.assertIsNone(self.state("no_data:bucket"))

    def test_old_json_not_alerted_treated_as_absent(self):
        for value in ({"alerted": False, "silent": True, "last_seen": NOW},
                      {"alerted": False, "silent": False, "last_seen": NOW}):
            with self.subTest(value=value):
                self.ntfy.sent.clear()
                self.add(NOW)
                self.set_state("no_data:bucket", json.dumps(value))
                self.checker.run_once(NOW + HOUR)     # fresh: old state dropped
                self.assertIsNone(self.state("no_data:bucket"))
                self.assertEqual(self.ntfy.alerts(), [])
                self.set_state("no_data:bucket", json.dumps(value))
                self.checker.run_once(NOW + 25 * HOUR)  # stale: alerts
                self.assertEqual(self.ntfy.titles(), ["No data from bucket"])
                self.assertEqual(self.state("no_data:bucket"), str(NOW))

    def test_check_does_not_touch_readings(self):
        self.add(NOW)
        self.checker.run_once(NOW + 25 * HOUR)
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 1)
        finally:
            conn.close()


class WeeklyTest(CheckerTestBase):
    def test_slot_calculation(self):
        slot = notify.last_weekly_slot(NOW, SUN, 18, 0, TZ)
        self.assertEqual(slot, local_ts(2026, 12, 6, 18))       # last Sunday
        self.assertEqual(notify.last_weekly_slot(local_ts(2026, 12, 13, 18), SUN, 18, 0, TZ),
                         local_ts(2026, 12, 13, 18))             # exactly at the slot
        self.assertEqual(notify.last_weekly_slot(local_ts(2026, 12, 16, 9), 2, 8, 30, TZ),
                         local_ts(2026, 12, 16, 8, 30))          # Wednesday 08:30

    def test_first_start_waits_for_next_slot_then_sends_once(self):
        self.add(NOW - HOUR)
        self.checker.run_once(NOW)                       # first start: no weekly yet
        self.add(NOW + 5 * HOUR)
        self.checker.run_once(NOW + 6 * HOUR - 60)       # 17:59
        self.assertEqual(self.ntfy.sent, [])
        self.checker.run_once(NOW + 6 * HOUR)            # 18:00
        self.checker.run_once(NOW + 6 * HOUR + 60)
        self.assertEqual(len(self.ntfy.sent), 1)
        weekly = self.ntfy.sent[0]
        self.assertEqual(weekly["title"], "HumidityLid: all good")
        self.assertEqual(weekly["message"], "All good: bucket 12% humidity, battery 71%, last seen 1 h ago")
        self.assertEqual(weekly["priority"], "low")

        # Next week, once.
        self.add(NOW + 7 * DAY)
        self.checker.run_once(NOW + 7 * DAY + 6 * HOUR)
        self.checker.run_once(NOW + 7 * DAY + 7 * HOUR)
        self.assertEqual(len(self.ntfy.sent), 2)

    def test_missed_slot_sent_after_downtime_and_failures_retry(self):
        self.add(NOW)
        self.checker.run_once(NOW)
        self.ntfy.fail = True
        self.checker.run_once(NOW + 6 * HOUR)
        self.ntfy.fail = False
        self.add(NOW + 30 * HOUR)
        self.checker.run_once(NOW + 30 * HOUR)            # Monday, after the outage
        weekly = [m for m in self.ntfy.sent if m["title"].startswith("HumidityLid")]
        self.assertEqual(len(weekly), 1)

    def test_check_message(self):
        self.add(NOW - HOUR, "bucket", humidity=12.4, battery=71)
        self.add(NOW - 2 * HOUR, "dryer", humidity=15.0, battery=30.0)
        self.add(NOW - 30 * HOUR, "spool", humidity=9.0, battery=80)
        title, message, good = notify.weekly_message(self.status(), NOW, 24)
        self.assertFalse(good)
        self.assertEqual(title, "HumidityLid: check")
        self.assertEqual(message,
                         "Check: dryer humidity is 15%; dryer battery is 30%; "
                         "spool has sent nothing for 30 h. "
                         "Now: bucket 12% humidity, battery 71%, last seen 1 h ago; "
                         "dryer 15% humidity, battery 30%, last seen 2 h ago; "
                         "spool 9% humidity, battery 80%, last seen 30 h ago")

    def test_good_limits_and_missing_values(self):
        self.add(NOW, "bucket", humidity=14.99, battery=30.5)
        title, message, good = notify.weekly_message(self.status(), NOW, 24)
        self.assertTrue(good, message)
        self.assertIn("bucket 14% humidity, battery 30%", message)

        self.add(NOW, "empty", humidity=None, battery=None)
        _, message, good = notify.weekly_message(self.status(), NOW, 24)
        self.assertFalse(good)
        self.assertIn("empty has no humidity reading", message)
        self.assertNotIn("battery reading", message)

        self.assertEqual(notify.weekly_message([], NOW, 24)[1], "Check: no readings received yet.")

    def test_no_battery_value_is_all_good(self):
        # A board without a battery monitor never reports a battery.
        self.add(NOW - HOUR, "bucket", humidity=12.4, battery=None)
        title, message, good = notify.weekly_message(self.status(), NOW, 24)
        self.assertTrue(good, message)
        self.assertEqual(title, "HumidityLid: all good")
        self.assertEqual(message, "All good: bucket 12% humidity, last seen 1 h ago")
        self.assertNotIn("battery", message)

    def test_low_battery_still_a_problem(self):
        self.add(NOW - HOUR, "bucket", humidity=12.4, battery=notify.GOOD_BATTERY_ABOVE)
        _, message, good = notify.weekly_message(self.status(), NOW, 24)
        self.assertFalse(good)
        self.assertIn("bucket battery is 30%", message)

    def test_stale_only_reported_for_live_locations(self):
        self.add(NOW - 30 * HOUR, "imported", live=False)
        self.add(NOW - 30 * HOUR, "device")
        conn = db.connect(self.db_path)
        try:
            live = db.live_locations(conn)
        finally:
            conn.close()
        self.assertEqual(live, {"device"})
        _, message, good = notify.weekly_message(self.status(), NOW, 24, live)
        self.assertFalse(good)
        self.assertIn("device has sent nothing for 30 h", message)
        self.assertNotIn("imported has sent nothing", message)

    def test_battery_over_100_shown_as_100(self):
        self.add(NOW, battery=112)
        self.assertIn("battery 100%", notify.weekly_message(self.status(), NOW, 24)[1])

    def status(self):
        conn = db.connect(self.db_path)
        try:
            return db.latest_status(conn)
        finally:
            conn.close()


class BackupTest(CheckerTestBase):
    def test_daily_backup_once_per_local_day_keeps_7(self):
        self.add(NOW)
        for day in range(9):
            self.checker.run_once(NOW + day * DAY)
            self.checker.run_once(NOW + day * DAY + HOUR)
        names = sorted(os.listdir(self.backups))
        self.assertEqual(len(names), 7)
        self.assertEqual(names[-1], "humiditylid-20261221.db")
        self.assertEqual(names[0], "humiditylid-20261215.db")

    def test_leftover_temp_file_from_killed_backup(self):
        self.add(NOW)
        os.makedirs(self.backups)
        torn = os.path.join(self.backups, "humiditylid-20261213.db.tmp")
        with open(torn, "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 50)  # torn header
        with open(torn + "-journal", "wb") as f:
            f.write(b"junk")
        self.checker.run_once(NOW)
        self.assertEqual(sorted(os.listdir(self.backups)), ["humiditylid-20261213.db"])
        conn = db.connect(os.path.join(self.backups, "humiditylid-20261213.db"))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 1)
        finally:
            conn.close()

    def test_backup_failure_does_not_stop_checks(self):
        self.add(NOW)
        self.checker.run_once(NOW)
        with mock.patch.object(db, "backup", side_effect=OSError("disk full")):
            with self.assertLogs("humiditylid.notify", "ERROR"):
                self.checker.run_once(NOW + 25 * HOUR)
        self.assertEqual(self.ntfy.titles(), ["No data from bucket"])


class NotificationsOffTest(CheckerTestBase):
    def test_backup_only_without_send(self):
        checker = notify.Checker(self.db_path, None, 24, SUN, (18, 0),
                                 backup_dir=self.backups, tz=TZ)
        self.add(NOW - 3 * DAY)  # stale: would alert if notifications were on
        checker.run_once(NOW)
        checker.run_once(NOW + 2 * DAY)  # past a weekly slot
        self.assertEqual(sorted(os.listdir(self.backups)),
                         ["humiditylid-20261213.db", "humiditylid-20261215.db"])
        self.assertEqual(self.ntfy.sent, [])
        self.assertIsNone(self.state(notify.NO_DATA_PREFIX + "bucket"))
        self.assertIsNone(self.state(notify.WEEKLY_KEY))


class FakeNtfyServer:
    """A real HTTP server on localhost that records what an ntfy server would get."""

    def __init__(self, status=200):
        received = self.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                received.append({"path": self.path, "headers": dict(self.headers),
                                 "body": body.decode("utf-8")})
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class NtfySenderTest(unittest.TestCase):
    def test_posts_title_priority_tags_and_body(self):
        fake = FakeNtfyServer()
        try:
            send = notify.ntfy_sender(fake.url + "/humiditylid")
            self.assertTrue(send("No data from bucket", "No reading for 25 h. 12.4% – ok",
                                 "high", "warning"))
        finally:
            fake.close()
        req = fake.received[0]
        self.assertEqual(req["path"], "/humiditylid")
        self.assertEqual(req["headers"]["Title"], "No data from bucket")
        self.assertEqual(req["headers"]["Priority"], "high")
        self.assertEqual(req["headers"]["Tags"], "warning")
        self.assertEqual(req["body"], "No reading for 25 h. 12.4% – ok")

    def test_title_forced_to_ascii(self):
        fake = FakeNtfyServer()
        try:
            notify.ntfy_sender(fake.url + "/t")("Café ✓", "x")
        finally:
            fake.close()
        self.assertEqual(fake.received[0]["headers"]["Title"], "Caf? ?")

    def test_error_status_and_unreachable_return_false(self):
        fake = FakeNtfyServer(status=500)
        try:
            with self.assertLogs("humiditylid.notify", "WARNING"):
                self.assertFalse(notify.ntfy_sender(fake.url + "/t")("t", "m"))
        finally:
            fake.close()
        dead = FakeNtfyServer()
        url = dead.url
        dead.close()
        with self.assertLogs("humiditylid.notify", "WARNING"):
            self.assertFalse(notify.ntfy_sender(url + "/t", timeout=2)("t", "m"))

    def test_checker_with_real_http(self):
        fake = FakeNtfyServer()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            db.init_db(path)
            conn = db.connect(path)
            db.insert_reading(conn, readings.Reading("bucket", NOW, 21.0, 12.0, 70.0, 3.9), live=True)
            conn.close()
            checker = notify.Checker(path, notify.ntfy_sender(fake.url + "/topic"), 24, SUN, (18, 0), tz=TZ)
            try:
                checker.run_once(NOW)
                checker.run_once(NOW + 25 * HOUR)
            finally:
                fake.close()
        titles = [r["headers"]["Title"] for r in fake.received]
        self.assertEqual(titles[0], "No data from bucket")  # then the weekly summary (Sunday 18:00 passed)


class SettingsTest(unittest.TestCase):
    def test_defaults_and_url(self):
        s = notify.parse_settings({"NTFY_HOST": "http://nas.lan:8090/", "NTFY_TOPIC": "humiditylid"})
        self.assertEqual(s, {"ntfy_url": "http://nas.lan:8090/humiditylid",
                             "weekly_day": SUN, "weekly_time": (18, 0)})
        s = notify.parse_settings({"NTFY_HOST": "https://ntfy.sh", "NTFY_TOPIC": "a_b-1",
                                   "WEEKLY_DAY": "Monday", "WEEKLY_TIME": "7:05"})
        self.assertEqual((s["weekly_day"], s["weekly_time"]), (0, (7, 5)))

    def test_bad_values(self):
        good = {"NTFY_HOST": "http://h", "NTFY_TOPIC": "t"}
        for change in ({"NTFY_HOST": ""}, {"NTFY_HOST": "nas.lan"}, {"NTFY_TOPIC": ""},
                       {"NTFY_TOPIC": "a/b"}, {"WEEKLY_DAY": "funday"},
                       {"WEEKLY_TIME": "24:00"}, {"WEEKLY_TIME": "6pm"}):
            with self.subTest(change=change):
                with self.assertRaises(notify.SettingsError):
                    notify.parse_settings(dict(good, **change))

    def test_both_empty_turns_notifications_off(self):
        for env in ({}, {"NTFY_HOST": "", "NTFY_TOPIC": " "}):
            with self.subTest(env=env):
                s = notify.parse_settings(dict(env, WEEKLY_DAY="mon"))
                self.assertEqual(s, {"ntfy_url": None, "weekly_day": 0, "weekly_time": (18, 0)})
        with self.assertRaises(notify.SettingsError):
            notify.parse_settings({"WEEKLY_TIME": "6pm"})  # still validated

    def test_only_one_set_is_refused(self):
        for env in ({"NTFY_HOST": "http://h"}, {"NTFY_TOPIC": "t"},
                    {"NTFY_HOST": "", "NTFY_TOPIC": "t"}):
            with self.subTest(env=env):
                with self.assertRaisesRegex(notify.SettingsError, "leave both empty"):
                    notify.parse_settings(env)

    def test_main_without_ntfy_runs_with_notifications_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"WRITE_TOKEN": "x", "DB_PATH": os.path.join(tmp, "t.db"),
                   "NTFY_HOST": "", "NTFY_TOPIC": ""}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(notify, "start_thread") as start, \
                    mock.patch.dict(sys.modules, {"waitress": mock.MagicMock()}):
                with self.assertLogs("humiditylid", "INFO") as logs:
                    self.assertEqual(app.main([]), 0)
                sys.modules["waitress"].serve.assert_called_once()
        self.assertIsNone(start.call_args[0][0].send)
        self.assertIn("ntfy not configured; notifications off", "".join(logs.output))

    def test_main_refuses_with_only_one_ntfy_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"WRITE_TOKEN": "x", "DB_PATH": os.path.join(tmp, "t.db"),
                   "NTFY_HOST": "", "NTFY_TOPIC": "t"}
            with mock.patch.dict(os.environ, env):
                with self.assertLogs("humiditylid", "ERROR") as logs:
                    self.assertEqual(app.main([]), 2)
        self.assertIn("NTFY_HOST", "".join(logs.output))


class StateTableTest(unittest.TestCase):
    def test_state_round_trip_and_schema_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            db.init_db(path)
            db.init_db(path)
            conn = db.connect(path)
            try:
                self.assertIsNone(db.get_state(conn, "k"))
                db.set_state(conn, "k", json.dumps({"a": 1}))
                db.set_state(conn, "k", "2")
                self.assertEqual(db.get_state(conn, "k"), "2")
                db.delete_state(conn, "k")
                self.assertIsNone(db.get_state(conn, "k"))
                db.delete_state(conn, "k")  # absent key is fine
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
