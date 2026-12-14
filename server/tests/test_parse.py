import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from readings import FIELDS, Reading, parse_line_reason  # noqa: E402

FIRMWARE_LINE = (
    "environment,location=bucket "
    "temperature=21.30,humidity=12.40,battery_pct=71.0,battery_voltage=3.89 1797196800"
)


def line(temperature="21.30", humidity="12.40", battery_pct="71.0",
         battery_voltage="3.89", location="bucket", ts="1797196800"):
    return (f"environment,location={location} temperature={temperature},humidity={humidity},"
            f"battery_pct={battery_pct},battery_voltage={battery_voltage} {ts}")


def parse_line(text):
    """The Reading alone, or None if the line was dropped."""
    return parse_line_reason(text)[0]


class ParseLineTest(unittest.TestCase):
    def test_firmware_line(self):
        self.assertEqual(
            parse_line(FIRMWARE_LINE),
            Reading("bucket", 1797196800, 21.30, 12.40, 71.0, 3.89),
        )

    def test_trailing_newline_ok(self):
        self.assertIsNotNone(parse_line(FIRMWARE_LINE + "\n"))

    def test_nan_in_each_field_drops_only_that_value(self):
        for field in FIELDS:
            for bad in ("nan", "-nan", "NaN", "inf", "-inf"):
                with self.subTest(field=field, value=bad):
                    r = parse_line(line(**{field: bad}))
                    self.assertIsNone(getattr(r, field))
                    for other in FIELDS:
                        if other != field:
                            self.assertIsNotNone(getattr(r, other))

    def test_three_bad_values_keep_the_fourth(self):
        r = parse_line(line(temperature="nan", battery_pct="nan", battery_voltage="9.99"))
        self.assertEqual(r, Reading("bucket", 1797196800, None, 12.40, None, None))

    def test_all_values_bad_drops_line(self):
        self.assertIsNone(parse_line(line(temperature="nan", humidity="nan",
                                          battery_pct="nan", battery_voltage="nan")))

    def test_range_boundaries(self):
        cases = {
            "humidity": ("0", "100", "-0.01", "100.01"),
            "temperature": ("-40", "85", "-40.01", "85.01"),
            "battery_pct": ("0", "120", "-0.1", "120.1"),
            "battery_voltage": ("0", "5", "-0.01", "5.01"),
        }
        for field, (lo, hi, below, above) in cases.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(parse_line(line(**{field: lo})), field), float(lo))
                self.assertEqual(getattr(parse_line(line(**{field: hi})), field), float(hi))
                self.assertIsNone(getattr(parse_line(line(**{field: below})), field))
                self.assertIsNone(getattr(parse_line(line(**{field: above})), field))

    def test_location(self):
        self.assertIsNotNone(parse_line(line(location="A")))
        self.assertIsNotNone(parse_line(line(location="x" * 32)))
        self.assertIsNotNone(parse_line(line(location="Shelf_2-b")))
        for bad in ("", "x" * 33, "a/b", "a.b", "é"):
            with self.subTest(location=bad):
                self.assertIsNone(parse_line(line(location=bad)))

    def test_location_missing(self):
        self.assertIsNone(parse_line(
            "environment temperature=21,humidity=12,battery_pct=71,battery_voltage=3.9 1797196800"))

    def test_wrong_measurement(self):
        self.assertIsNone(parse_line(FIRMWARE_LINE.replace("environment", "weather")))

    def test_missing_field_stored_as_none(self):
        r = parse_line(
            "environment,location=bucket temperature=21.30,humidity=12.40,battery_pct=71.0 1797196800")
        self.assertEqual(r, Reading("bucket", 1797196800, 21.30, 12.40, 71.0, None))

    def test_no_battery_fields_is_normal(self):
        # CircuitPython without a battery monitor leaves both battery fields out.
        r, problems = parse_line_reason(
            "environment,location=bucket temperature=21.30,humidity=12.40 1797196800")
        self.assertEqual(r, Reading("bucket", 1797196800, 21.30, 12.40, None, None))
        self.assertEqual(problems, [])

    def test_missing_humidity_or_temperature_reported(self):
        _, problems = parse_line_reason(
            "environment,location=bucket temperature=21.30 1797196800")
        self.assertEqual(problems, ["missing humidity"])
        _, problems = parse_line_reason(
            "environment,location=bucket humidity=12.40 1797196800")
        self.assertEqual(problems, ["missing temperature"])

    def test_bad_battery_still_reported(self):
        r, problems = parse_line_reason(line(battery_pct="120.1", battery_voltage="abc"))
        self.assertIsNone(r.battery_pct)
        self.assertIsNone(r.battery_voltage)
        self.assertEqual(problems, ["battery_pct out of range", "unreadable battery_voltage"])

    def test_extra_field_ignored(self):
        r = parse_line(line(battery_voltage="3.89,rssi=-60"))
        self.assertEqual(r.battery_voltage, 3.89)

    def test_timestamp(self):
        self.assertIsNone(parse_line(FIRMWARE_LINE.rsplit(" ", 1)[0]))  # missing
        for bad in ("0", "-5", "1.5", "abc", "17971968000000000"):
            with self.subTest(ts=bad):
                self.assertIsNone(parse_line(line(ts=bad)))

    def test_integer_suffix_accepted(self):
        r = parse_line(line(humidity="12i", battery_pct="71i"))
        self.assertEqual((r.humidity, r.battery_pct), (12.0, 71.0))

    def test_garbage(self):
        for bad in ("", "hello", "a b c d", "environment,location=bucket", '\x00\xff'):
            with self.subTest(text=bad):
                self.assertIsNone(parse_line(bad))

    def test_non_numeric_values_dropped(self):
        for bad in ('"12"', "true", "1_0", ""):
            with self.subTest(value=bad):
                r = parse_line(line(humidity=bad))
                self.assertIsNone(r.humidity)
                self.assertEqual(r.temperature, 21.30)


if __name__ == "__main__":
    unittest.main()
