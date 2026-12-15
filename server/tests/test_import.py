"""Tests for import_influx.py against a fake InfluxDB HTTP server."""

import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import import_influx  # noqa: E402

TOKEN = "fake-read-token"
ORG_ID = "0123456789abcdef"

# Two tables with different columns (the old CircuitPython firmware sometimes
# sent no battery fields), as InfluxDB returns them with header=true, no annotations.
CSV_RESPONSE = (
    ",result,table,_time,battery_pct,battery_voltage,humidity,location,temperature\r\n"
    ",_result,0,2026-05-03T10:00:00Z,80,4.01,11.5,bucket,20.25\r\n"
    ",_result,0,2026-05-03T10:30:00.000000000Z,79.5,4,11.6,bucket,20.5\r\n"
    ",_result,0,2026-05-03T11:00:00Z,,,11.7,bucket,20.75\r\n"
    ",_result,0,2026-05-03T11:30:00Z,79,3.99,250,bucket,21\r\n"        # humidity out of range
    ",_result,0,2026-05-03T12:00:00Z,,,,bucket,\r\n"                   # nothing readable
    ",_result,0,2026-05-03T12:30:00Z,79,3.99,11.8,bad/loc,21\r\n"      # bad location
    "\r\n"
    ",result,table,_time,humidity,location,temperature\r\n"
    ",_result,1,2026-05-02T09:00:00Z,10.25,bucket,19.5\r\n"
    ",_result,1,2026-12-13T08:00:00.5Z,12.4,shelf,21.3\r\n"
)

ERROR_CSV = "error,reference\r\nbucket not found,\r\n"


class FakeInflux(http.server.BaseHTTPRequestHandler):
    response_body = CSV_RESPONSE
    status = 200
    requests = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        FakeInflux.requests.append({
            "path": self.path,
            "headers": dict(self.headers),
            "body": json.loads(body),
        })
        if self.headers.get("Authorization") != f"Token {TOKEN}":
            self.send_response(401)
            payload = b'{"code":"unauthorized","message":"unauthorized access"}'
        else:
            self.send_response(self.status)
            payload = self.response_body.encode()
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ImportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeInflux)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "data", "humiditylid.db")
        FakeInflux.requests = []
        FakeInflux.response_body = CSV_RESPONSE
        FakeInflux.status = 200
        self.env = {
            "INFLUX_URL": self.url + "/",
            "INFLUX_TOKEN": TOKEN,
            "INFLUX_ORG_ID": ORG_ID,
            "INFLUX_BUCKET": "humidity",
            "DB_PATH": self.db_path,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or self.env, clear=False), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = import_influx.main()
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM readings ORDER BY ts, location").fetchall()
        finally:
            conn.close()

    def test_import_counts(self):
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertIn("Rows read:      8", out)
        self.assertIn("Inserted:       6", out)
        self.assertIn("Skipped:        2 (0 already present, 2 invalid)", out)
        self.assertIn("invalid, invalid location: 1", out)
        self.assertIn("invalid, no readable values: 1", out)
        self.assertIn("First reading:  2026-05-02 09:00:00 UTC", out)
        self.assertIn("Last reading:   2026-12-13 08:00:00 UTC", out)

    def test_rows_stored_as_expected(self):
        self.run_main()
        self.assertEqual(self.rows(), [
            ("bucket", 1777712400, 19.5, 10.25, None, None),
            ("bucket", 1777802400, 20.25, 11.5, 80.0, 4.01),
            ("bucket", 1777804200, 20.5, 11.6, 79.5, 4.0),
            ("bucket", 1777806000, 20.75, 11.7, None, None),
            ("bucket", 1777807800, 21.0, None, 79.0, 3.99),
            ("shelf", 1797148800, 21.3, 12.4, None, None),
        ])

    def test_import_does_not_mark_locations_live(self):
        import db
        self.run_main()
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(db.live_locations(conn), set())
        finally:
            conn.close()

    def test_second_run_adds_nothing(self):
        self.run_main()
        first = self.rows()
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("Inserted:       0", out)
        self.assertIn("Skipped:        8 (6 already present, 2 invalid)", out)
        self.assertEqual(self.rows(), first)

    def test_existing_dashboard_row_is_not_overwritten(self):
        import db
        from readings import Reading
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        db.insert_reading(conn, Reading("bucket", 1777802400, 1.0, 2.0, 3.0, 3.5))
        conn.close()
        self.run_main()
        self.assertIn(("bucket", 1777802400, 1.0, 2.0, 3.0, 3.5), self.rows())

    def test_request_sent_to_influx(self):
        self.run_main()
        req = FakeInflux.requests[0]
        path, _, query = req["path"].partition("?")
        self.assertEqual(path, "/api/v2/query")
        self.assertEqual(urllib.parse.parse_qs(query), {"orgID": [ORG_ID]})
        self.assertEqual(req["headers"]["Authorization"], f"Token {TOKEN}")
        self.assertEqual(req["body"]["type"], "flux")
        flux = req["body"]["query"]
        self.assertIn('from(bucket: "humidity")', flux)
        self.assertIn("range(start: 0)", flux)
        self.assertIn('r._measurement == "environment"', flux)
        self.assertIn('pivot(rowKey: ["_time", "location"]', flux)

    def test_bad_token(self):
        env = dict(self.env, INFLUX_TOKEN="wrong")
        code, out, err = self.run_main(env)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", err)
        self.assertNotIn("wrong", out + err)

    def test_query_error_in_csv(self):
        FakeInflux.response_body = ERROR_CSV
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("bucket not found", err)

    def test_unreachable(self):
        code, _, err = self.run_main(dict(self.env, INFLUX_URL="http://127.0.0.1:1"))
        self.assertEqual(code, 1)
        self.assertIn("Import failed", err)

    def test_missing_settings(self):
        env = {k: "" for k in ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG_ID", "INFLUX_BUCKET")}
        code, _, err = self.run_main(env)
        self.assertEqual(code, 2)
        self.assertIn("INFLUX_URL", err)

    def test_empty_bucket(self):
        FakeInflux.response_body = "\r\n"
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("Rows read:      0", out)
        self.assertEqual(self.rows(), [])


class HelpersTest(unittest.TestCase):
    def test_parse_time(self):
        p = import_influx.parse_time
        self.assertEqual(p("1970-01-01T00:00:00Z"), 0)
        self.assertEqual(p("2026-12-13T08:00:00Z"), 1797148800)
        self.assertEqual(p("2026-12-13T08:00:00.999999999Z"), 1797148800)
        self.assertEqual(p("2026-12-13T09:00:00+01:00"), 1797148800)
        self.assertIsNone(p(""))
        self.assertIsNone(p("yesterday"))

    def test_flux_string_escapes(self):
        f = import_influx.flux_string
        self.assertEqual(f("humidity"), '"humidity"')
        self.assertEqual(f('a"b\\c${x}'), '"a\\"b\\\\c\\${x}"')


if __name__ == "__main__":
    unittest.main()
