// Tests for the pure helpers in static/app.js. Run: node --test tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const app = require(path.join(__dirname, "..", "static", "app.js"));

test("levelFor uses the device thresholds", () => {
  const cases = [[null, "none"], [0, "dry"], [14.9, "dry"], [15, "watch"], [17.9, "watch"],
    [18, "warning"], [19.9, "warning"], [20, "critical"], [45, "critical"]];
  for (const [h, key] of cases) assert.equal(app.levelFor(h).key, key, String(h));
  assert.equal(app.levelFor(12.4).label, "Dry");
});

test("formatAge", () => {
  assert.equal(app.formatAge(-5), "just now");
  assert.equal(app.formatAge(59), "just now");
  assert.equal(app.formatAge(60), "1 min ago");
  assert.equal(app.formatAge(3599), "59 min ago");
  assert.equal(app.formatAge(2 * 3600 + 5), "2 h ago");
  assert.equal(app.formatAge(47 * 3600), "47 h ago");
  assert.equal(app.formatAge(3 * 86400), "3 d ago");
});

test("arcPath runs left to right over the top and pins values above max", () => {
  assert.equal(app.arcPath(150, 144, 100, 0, 30, 30), "M 50 144 A 100 100 0 0 1 250 144");
  assert.equal(app.arcPath(150, 144, 100, 0, 15, 30), "M 50 144 A 100 100 0 0 1 150 44");
  assert.equal(app.arcPath(150, 144, 100, 0, 99, 30), app.arcPath(150, 144, 100, 0, 30, 30));
  assert.equal(app.arcPath(150, 144, 100, -5, 30, 30), app.arcPath(150, 144, 100, 0, 30, 30));
});

const entry = (lastSeen, values) => ({ location: "bucket", last_seen: lastSeen, values });
const v = (value) => ({ value, ts: 0 });

test("statusSummary formats a normal reading", () => {
  const s = app.statusSummary(entry(1000, {
    humidity: v(12.44), temperature: v(21.26), battery_pct: v(71.4), battery_voltage: v(3.891),
  }), 1000 + 2 * 3600, 24);
  assert.equal(s.humidityText, "12.4%");
  assert.equal(s.level.key, "dry");
  assert.equal(s.stale, false);
  assert.equal(s.ageText, "Last reading 2 h ago");
  assert.equal(s.batteryText, "71%");
  assert.equal(s.voltageText, "3.89 V");
  assert.equal(s.temperatureText, "21.3 °C");
  assert.equal(s.batteryLow, false);
});

test("statusSummary flags old readings after NO_DATA_HOURS", () => {
  const values = { humidity: v(16) };
  assert.equal(app.statusSummary(entry(0, values), 24 * 3600, 24).stale, false);
  assert.equal(app.statusSummary(entry(0, values), 24 * 3600 + 1, 24).stale, true);
  assert.equal(app.statusSummary(entry(0, values), 7 * 3600, 6).stale, true);
});

test("statusSummary caps battery at 100 and handles missing values", () => {
  const s = app.statusSummary(entry(0, {
    humidity: null, temperature: null, battery_pct: v(108), battery_voltage: null,
  }), 0, 24);
  assert.equal(s.batteryText, "100%");
  assert.equal(s.battery, 100);
  assert.equal(s.humidityText, "–");
  assert.equal(s.level.key, "none");
  assert.equal(s.voltageText, "–");
  assert.equal(s.temperatureText, "–");
  assert.equal(app.statusSummary(entry(0, { battery_pct: v(12) }), 0, 24).batteryLow, true);
});
