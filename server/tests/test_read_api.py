"""Tests for GET /api/status, GET /api/readings and static file serving."""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from wsgiref.util import setup_testing_defaults

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app  # noqa: E402
import db  # noqa: E402
import notify  # noqa: E402
import readings  # noqa: E402
from readings import Reading  # noqa: E402

NOW = 1797148800  # 2026-12-13 08:00 UTC
TOKEN = "test-token"


class Client:
    def __init__(self, application):
        self.app = application

    def get(self, path, query="", method="GET", headers=None):
        environ = {}
        setup_testing_defaults(environ)
        environ.update({"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
                        "wsgi.input": io.BytesIO(b""), "CONTENT_LENGTH": "0"})
        for k, v in (headers or {}).items():
            environ["HTTP_" + k.upper().replace("-", "_")] = v
        result = {}

        def start_response(status, hdrs):
            result["status"] = int(status.split()[0])
            result["headers"] = dict(hdrs)

        result["body"] = b"".join(self.app(environ, start_response))
        return result

    def json(self, path, query=""):
        r = self.get(path, query)
        return r["status"], json.loads(r["body"])


class ReadApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        db.init_db(self.db_path)
        self.client = Client(app.make_app(TOKEN, self.db_path, no_data_hours=24,
                                          clock=lambda: NOW))

    def tearDown(self):
        self.tmp.cleanup()

    def insert(self, *readings):
        conn = db.connect(self.db_path)
        for r in readings:
            db.insert_reading(conn, r)
        conn.close()

    def test_status_empty(self):
        status, data = self.client.json("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"now": NOW, "no_data_hours": 24,
                                "humidity_levels": readings.HUMIDITY_LEVELS,
                                "battery_low_pct": readings.BATTERY_LOW_PCT, "locations": []})

    def test_status_humidity_levels(self):
        _, data = self.client.json("/api/status")
        self.assertEqual([(lv["key"], lv["from"]) for lv in data["humidity_levels"]],
                         [("dry", 0), ("watch", 15), ("warning", 18), ("critical", 20)])
        self.assertEqual(notify.GOOD_HUMIDITY_BELOW, 15)

    def test_status_latest_per_location_and_value(self):
        self.insert(
            Reading("bucket", NOW - 7200, 20.0, 11.0, 72.0, 3.90),
            Reading("bucket", NOW - 3600, 21.3, None, 71.0, 3.89),  # humidity dropped
            Reading("shelf", NOW - 100, 19.0, 13.0, 50.0, 3.80),
        )
        status, data = self.client.json("/api/status")
        self.assertEqual(status, 200)
        bucket, shelf = data["locations"]
        self.assertEqual(bucket["location"], "bucket")
        self.assertEqual(bucket["last_seen"], NOW - 3600)
        self.assertEqual(bucket["values"]["humidity"], {"value": 11.0, "ts": NOW - 7200})
        self.assertEqual(bucket["values"]["temperature"], {"value": 21.3, "ts": NOW - 3600})
        self.assertEqual(shelf["last_seen"], NOW - 100)

    def test_status_value_never_seen(self):
        self.insert(Reading("bucket", NOW, 20.0, 11.0, None, None))
        _, data = self.client.json("/api/status")
        self.assertIsNone(data["locations"][0]["values"]["battery_pct"])

    def test_readings_ranges(self):
        ages = {"1h": 3600, "2d": 2 * 86400, "10d": 10 * 86400, "60d": 60 * 86400, "2y": 730 * 86400}
        self.insert(*(Reading("bucket", NOW - a, 20.0, 10.0, 50.0, 3.8) for a in ages.values()))
        self.insert(Reading("shelf", NOW - 60, 20.0, 10.0, 50.0, 3.8))
        expected = {"24h": 1, "7d": 2, "30d": 3, "1y": 4, "all": 5}
        for range_name, count in expected.items():
            with self.subTest(range=range_name):
                status, data = self.client.json("/api/readings", f"location=bucket&range={range_name}")
                self.assertEqual(status, 200)
                self.assertEqual(len(data["points"]), count)
                self.assertEqual(data["to"], NOW)
                ts = [p[0] for p in data["points"]]
                self.assertEqual(ts, sorted(ts))

    def test_readings_shape_and_nulls(self):
        self.insert(Reading("bucket", NOW - 60, 21.3, None, 71.0, 3.89))
        _, data = self.client.json("/api/readings", "location=bucket&range=24h")
        self.assertEqual(data["columns"],
                         ["ts", "temperature", "humidity", "battery_pct", "battery_voltage"])
        self.assertEqual(data["points"], [[NOW - 60, 21.3, None, 71.0, 3.89]])
        self.assertEqual(data["from"], NOW - 86400)
        self.assertEqual(data["range"], "24h")

    def test_readings_default_range_is_30d(self):
        _, data = self.client.json("/api/readings", "location=bucket")
        self.assertEqual(data["range"], "30d")
        self.assertEqual(data["from"], NOW - 30 * 86400)

    def test_readings_all_has_no_start(self):
        _, data = self.client.json("/api/readings", "location=bucket&range=all")
        self.assertIsNone(data["from"])

    def test_readings_unknown_location_is_empty(self):
        status, data = self.client.json("/api/readings", "location=nobody&range=7d")
        self.assertEqual(status, 200)
        self.assertEqual(data["points"], [])

    def test_readings_bad_params(self):
        for query in ("", "location=&range=7d", "location=a/b&range=7d",
                      "location=bucket&range=2w", "location=bucket&range=ALL",
                      "location=" + "x" * 33):
            with self.subTest(query=query):
                status, data = self.client.json("/api/readings", query)
                self.assertEqual(status, 400)
                self.assertIn("error", data)

    def test_api_headers(self):
        r = self.client.get("/api/status")
        self.assertEqual(r["headers"]["Content-Type"], "application/json")
        self.assertEqual(r["headers"]["Cache-Control"], "no-store")
        self.assertEqual(r["headers"]["X-Content-Type-Options"], "nosniff")

    def test_api_methods_and_unknown(self):
        self.assertEqual(self.client.get("/api/status", method="POST")["status"], 405)
        self.assertEqual(self.client.get("/api/status", method="DELETE")["status"], 405)
        self.assertEqual(self.client.get("/api/nothing")["status"], 404)
        head = self.client.get("/api/status", method="HEAD")
        self.assertEqual((head["status"], head["body"]), (200, b""))

    def test_database_error_500(self):
        with mock.patch.object(db, "latest_status", side_effect=sqlite3.OperationalError("boom")):
            self.assertEqual(self.client.get("/api/status")["status"], 500)
        with mock.patch.object(db, "readings_since", side_effect=sqlite3.OperationalError("boom")):
            self.assertEqual(self.client.get("/api/readings", "location=bucket")["status"], 500)


class StaticTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.static = os.path.join(self.tmp.name, "static")
        os.makedirs(os.path.join(self.static, "vendor"))
        with open(os.path.join(self.static, "index.html"), "w") as f:
            f.write("<!DOCTYPE html><title>t</title>")
        with open(os.path.join(self.static, "app.js"), "w") as f:
            f.write("console.log(1)")
        with open(os.path.join(self.static, "vendor", "LICENSE"), "w") as f:
            f.write("license")
        with open(os.path.join(self.static, ".hidden"), "w") as f:
            f.write("secret")
        # A file outside the static folder that must never be served.
        with open(os.path.join(self.tmp.name, "outside.txt"), "w") as f:
            f.write("outside")
        db_path = os.path.join(self.tmp.name, "test.db")
        db.init_db(db_path)
        self.client = Client(app.make_app(TOKEN, db_path, static_dir=self.static))

    def tearDown(self):
        self.tmp.cleanup()

    def test_index_and_types(self):
        r = self.client.get("/")
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["headers"]["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("Content-Security-Policy", r["headers"])
        self.assertEqual(self.client.get("/index.html")["body"], r["body"])
        js = self.client.get("/app.js")
        self.assertEqual(js["headers"]["Content-Type"], "text/javascript; charset=utf-8")
        lic = self.client.get("/vendor/LICENSE")
        self.assertEqual((lic["status"], lic["headers"]["Content-Type"]),
                         (200, "text/plain; charset=utf-8"))

    def test_etag_304(self):
        first = self.client.get("/app.js")
        etag = first["headers"]["ETag"]
        self.assertEqual(first["headers"]["Cache-Control"], "no-cache")
        again = self.client.get("/app.js", headers={"If-None-Match": etag})
        self.assertEqual((again["status"], again["body"]), (304, b""))

    def test_head(self):
        r = self.client.get("/app.js", method="HEAD")
        self.assertEqual((r["status"], r["body"]), (200, b""))
        self.assertEqual(r["headers"]["Content-Length"], str(len("console.log(1)")))

    def test_not_served(self):
        for path in ("/missing.js", "/.hidden", "/../outside.txt", "/vendor/../../outside.txt",
                     "/vendor", "/vendor/", "//etc/passwd", "/%2e%2e/outside.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path)["status"], 404)

    def test_write_still_routed(self):
        r = self.client.get("/api/v2/write")
        self.assertEqual(r["status"], 405)

    def test_real_static_folder_has_page_and_vendored_echarts(self):
        files = app.scan_static(app.STATIC_DIR)
        for path in ("/", "/index.html", "/app.js", "/style.css",
                     "/vendor/echarts/echarts.min.js", "/vendor/echarts/LICENSE",
                     "/vendor/echarts/NOTICE", "/manifest.webmanifest", "/icons/icon.svg",
                     "/icons/icon-192.png", "/icons/icon-512.png", "/icons/apple-touch-icon.png"):
            self.assertIn(path, files)


class DemoDataTest(unittest.TestCase):
    def test_demo_has_gap_and_dropped_value(self):
        sys.path.insert(0, os.path.dirname(__file__))
        import demo_data
        rows = list(demo_data.generate(NOW, days=60))
        gaps = [b.ts - a.ts for a, b in zip(rows, rows[1:])]
        self.assertTrue(any(g > 86400 for g in gaps))
        self.assertTrue(all(r.location == "bucket" for r in rows))


if __name__ == "__main__":
    unittest.main()
