"""In-process tests of the write endpoint, one per row of SPEC section 5."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from wsgiref.util import setup_testing_defaults

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app  # noqa: E402
import db  # noqa: E402

TOKEN = "test-token-not-a-secret"
GOOD = ("environment,location=bucket "
        "temperature=21.30,humidity=12.40,battery_pct=71.0,battery_voltage=3.89 1797196800")
WRITE_PATH = "/api/v2/write"
QUERY = "org=someorg&bucket=humidity&precision=s"


class WriteEndpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        db.init_db(self.db_path)
        self.app = app.make_app(TOKEN, self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, body=GOOD, token=TOKEN, method="POST", path=WRITE_PATH,
                content_length=None, scheme="Token"):
        data = body.encode() if isinstance(body, str) else body
        environ = {}
        setup_testing_defaults(environ)
        environ.update({
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": QUERY,
            "CONTENT_TYPE": "text/plain; charset=utf-8",
            "CONTENT_LENGTH": str(len(data) if content_length is None else content_length),
            "wsgi.input": io.BytesIO(data),
        })
        if token is not None:
            environ["HTTP_AUTHORIZATION"] = f"{scheme} {token}"
        status = {}

        def start_response(s, headers):
            status["code"] = int(s.split()[0])

        b"".join(self.app(environ, start_response))
        return status["code"]

    def count(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        finally:
            conn.close()

    # --- Section 5 table ---

    def test_stored_204(self):
        self.assertEqual(self.request(), 204)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT * FROM readings").fetchone()
        conn.close()
        self.assertEqual(row, ("bucket", 1797196800, 21.3, 12.4, 71.0, 3.89))

    def test_duplicate_204_ignored(self):
        self.assertEqual(self.request(), 204)
        self.assertEqual(self.request(GOOD.replace("humidity=12.40", "humidity=50.00")), 204)
        self.assertEqual(self.count(), 1)

    def test_bad_token_401(self):
        self.assertEqual(self.request(token="wrong"), 401)
        self.assertEqual(self.request(token=None), 401)
        self.assertEqual(self.request(scheme="Bearer"), 401)
        self.assertEqual(self.request(token=""), 401)
        self.assertEqual(self.count(), 0)

    def rows(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM readings ORDER BY ts").fetchall()
        finally:
            conn.close()

    def test_bad_values_204_only_those_dropped(self):
        cases = [
            ("humidity=12.40", "humidity=nan", ("bucket", 1, 21.3, None, 71.0, 3.89)),
            ("temperature=21.30", "temperature=nan", ("bucket", 2, None, 12.4, 71.0, 3.89)),
            ("humidity=12.40", "humidity=101.00", ("bucket", 3, 21.3, None, 71.0, 3.89)),
            ("battery_voltage=3.89", "battery_voltage=7.00", ("bucket", 4, 21.3, 12.4, 71.0, None)),
        ]
        for ts, (old, new, _) in enumerate(cases, start=1):
            body = GOOD.replace(old, new).replace("1797196800", str(ts))
            with self.subTest(body=body):
                self.assertEqual(self.request(body), 204)
        self.assertEqual(self.rows(), [c[2] for c in cases])

    def test_no_battery_fields_stored_without_warning(self):
        body = "environment,location=bucket temperature=21.30,humidity=12.40 1797196800"
        with self.assertNoLogs("humiditylid", "WARNING"):
            self.assertEqual(self.request(body), 204)
        self.assertEqual(self.rows(), [("bucket", 1797196800, 21.3, 12.4, None, None)])

    def test_out_of_range_battery_logged(self):
        with self.assertLogs("humiditylid", "WARNING") as logs:
            self.assertEqual(self.request(GOOD.replace("battery_pct=71.0", "battery_pct=150.0")), 204)
        self.assertIn("battery_pct out of range", logs.output[0])
        self.assertEqual(self.rows(), [("bucket", 1797196800, 21.3, 12.4, None, 3.89)])

    def test_three_bad_values_keep_fourth(self):
        body = ("environment,location=bucket temperature=nan,humidity=12.40,"
                "battery_pct=nan,battery_voltage=9.99 1797196800")
        self.assertEqual(self.request(body), 204)
        self.assertEqual(self.rows(), [("bucket", 1797196800, None, 12.4, None, None)])

    def test_unstorable_line_204_dropped(self):
        for body in (
            "environment,location=bucket temperature=nan,humidity=nan,"
            "battery_pct=nan,battery_voltage=nan 1797196800",
            GOOD.replace("location=bucket", "location=bad/loc"),
            GOOD.replace("1797196800", "abc"),
            "complete garbage",
            b"\xff\xfe\x00",
            "",
        ):
            with self.subTest(body=body):
                self.assertEqual(self.request(body), 204)
        self.assertEqual(self.count(), 0)

    def test_body_over_4kb_413(self):
        self.assertEqual(self.request("x" * 4097), 413)
        # Content-Length lies low, actual stream is bigger (no Content-Length case).
        self.assertEqual(self.request("x" * 5000, content_length=0), 413)
        self.assertEqual(self.count(), 0)

    def test_body_exactly_4kb_accepted(self):
        body = GOOD + "\n" + " " * (4096 - len(GOOD) - 1)
        self.assertEqual(len(body), 4096)
        self.assertEqual(self.request(body), 204)
        self.assertEqual(self.count(), 1)

    def test_database_error_500(self):
        with mock.patch.object(db, "insert_reading",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(self.request(), 500)
        self.assertEqual(self.count(), 0)

    def test_database_missing_500(self):
        broken = app.make_app(TOKEN, os.path.join(self.tmp.name, "nope", "x.db"))
        environ = {}
        setup_testing_defaults(environ)
        environ.update({"REQUEST_METHOD": "POST", "PATH_INFO": WRITE_PATH,
                        "CONTENT_LENGTH": str(len(GOOD)), "wsgi.input": io.BytesIO(GOOD.encode()),
                        "HTTP_AUTHORIZATION": f"Token {TOKEN}"})
        codes = []
        broken(environ, lambda s, h: codes.append(int(s.split()[0])))
        self.assertEqual(codes, [500])

    # --- Other behaviour ---

    def test_multiple_lines(self):
        second = GOOD.replace("1797196800", "1797198600")
        self.assertEqual(self.request(GOOD + "\nnan line\n" + second + "\n"), 204)
        self.assertEqual(self.count(), 2)

    def test_not_found_and_method(self):
        self.assertEqual(self.request(method="GET", path="/missing"), 404)
        self.assertEqual(self.request(path="/"), 405)  # POST to a page
        self.assertEqual(self.request(method="GET"), 405)

    def test_future_timestamp_dropped(self):
        clocked = app.make_app(TOKEN, self.db_path, clock=lambda: 1797196800)
        self.app = clocked
        ahead = GOOD.replace("1797196800", str(1797196800 + app.MAX_FUTURE_SECONDS + 1))
        with self.assertLogs("humiditylid", "WARNING"):
            self.assertEqual(self.request(ahead), 204)
        self.assertEqual(self.count(), 0)
        # Small clock differences are fine.
        near = GOOD.replace("1797196800", str(1797196800 + app.MAX_FUTURE_SECONDS))
        self.assertEqual(self.request(near), 204)
        self.assertEqual(self.count(), 1)

    def test_negative_content_length(self):
        # Treated like a missing length: the read stays capped at 4 KB + 1.
        big = GOOD + "\n" + "x" * 10000
        self.assertEqual(self.request(big, content_length=-1), 413)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.request(GOOD, content_length=-1), 204)
        self.assertEqual(self.count(), 1)

    def test_device_writes_mark_location_live(self):
        self.assertEqual(self.request(), 204)
        self.assertEqual(self.request(), 204)  # duplicate keeps it live
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(db.live_locations(conn), {"bucket"})
        finally:
            conn.close()

    def test_empty_token_refused(self):
        with self.assertRaises(ValueError):
            app.make_app("", self.db_path)
        with mock.patch.dict(os.environ, {"WRITE_TOKEN": "  ", "DB_PATH": self.db_path}):
            with self.assertLogs("humiditylid", "ERROR"):
                self.assertEqual(app.main([]), 2)


if __name__ == "__main__":
    unittest.main()
