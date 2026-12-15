// Tests for the pure helpers in static/helpers.mjs. Run from server/: node --test tests/
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as app from "../static/helpers.mjs";

// As served in /api/status humidity_levels (readings.HUMIDITY_LEVELS).
const LEVELS = [
  { key: "dry", label: "Dry", from: 0 },
  { key: "watch", label: "Watch", from: 15 },
  { key: "warning", label: "Warning", from: 18 },
  { key: "critical", label: "Critical", from: 20 },
];

// As served in /api/status battery_levels (readings.BATTERY_LEVELS).
const BATTERY_LEVELS = [
  { key: "warning", at_most: 30 },
  { key: "critical", at_most: 15 },
  { key: "emergency", at_most: 5 },
];

test("levelFor uses the levels it is given", () => {
  const cases = [[null, "none"], [undefined, "none"], [0, "dry"], [14.9, "dry"], [15, "watch"],
    [17.9, "watch"], [18, "warning"], [19.9, "warning"], [20, "critical"], [45, "critical"]];
  for (const [h, key] of cases) assert.equal(app.levelFor(h, LEVELS).key, key, String(h));
  assert.equal(app.levelFor(12.4, LEVELS).label, "Dry");
  assert.equal(app.levelFor(null, LEVELS).label, "No reading");
  const shifted = LEVELS.map((l) => Object.assign({}, l, { from: l.from && l.from + 5 }));
  assert.equal(app.levelFor(19, shifted).key, "dry");
  assert.equal(app.levelFor(21, shifted).key, "watch");
});

test("gaugeBands runs each level up to the next, the last up to max", () => {
  assert.deepEqual(app.gaugeBands(LEVELS, 30), [
    { key: "dry", from: 0, to: 15 },
    { key: "watch", from: 15, to: 18 },
    { key: "warning", from: 18, to: 20 },
    { key: "critical", from: 20, to: 30 },
  ]);
});

// age_cases.json is shared with notify.format_age's test, so both stay in step.
test("formatAge", () => {
  const cases = JSON.parse(readFileSync(new URL("./age_cases.json", import.meta.url), "utf8"));
  for (const [seconds, text] of cases) {
    assert.equal(app.formatAge(seconds), text === "just now" ? text : text + " ago", String(seconds));
  }
});

test("arcPath runs left to right over the top and pins values above max", () => {
  assert.equal(app.arcPath(150, 144, 100, 0, 30, 30), "M 50 144 A 100 100 0 0 1 250 144");
  assert.equal(app.arcPath(150, 144, 100, 0, 15, 30), "M 50 144 A 100 100 0 0 1 150 44");
  assert.equal(app.arcPath(150, 144, 100, 0, 99, 30), app.arcPath(150, 144, 100, 0, 30, 30));
  assert.equal(app.arcPath(150, 144, 100, -5, 30, 30), app.arcPath(150, 144, 100, 0, 30, 30));
});

// As /api/readings returns them; the helpers must follow `columns`, not fixed positions.
const COLUMNS = ["ts", "temperature", "humidity", "battery_pct", "battery_voltage"];
const col = app.columnIndex(COLUMNS);

test("columnIndex maps names to positions", () => {
  assert.deepEqual(col, { ts: 0, temperature: 1, humidity: 2, battery_pct: 3, battery_voltage: 4 });
  assert.deepEqual(app.columnIndex(["humidity", "ts"]), { humidity: 0, ts: 1 });
});

test("seriesData skips missing values and breaks lines across gaps", () => {
  const points = [[100, 20, 11, 70, 3.9], [200, 20, null, 70, 3.9], [300, 20, 12, 130, 3.9], [1000, 20, 13, 70, 3.9]];
  assert.deepEqual(app.seriesData(points, col, "humidity", 500 * 1000),
    [[100000, 11], [300000, 12], [650000, null], [1000000, 13]]);
  assert.deepEqual(app.seriesData(points, col, "battery_pct", 1e9, (x) => Math.min(x, 100)),
    [[100000, 70], [200000, 70], [300000, 100], [1000000, 70]]);
  // Reordered columns give the same series.
  const swapped = points.map((p) => [p[2], p[0]]);
  assert.deepEqual(app.seriesData(swapped, app.columnIndex(["humidity", "ts"]), "humidity", 500 * 1000),
    app.seriesData(points, col, "humidity", 500 * 1000));
});

test("nearestPoint picks the closest time", () => {
  const points = [[100], [200], [400]].map((p) => p.concat([20, 11, 70, 3.9]));
  assert.equal(app.nearestPoint([], col, 0), null);
  assert.equal(app.nearestPoint(points, col, 149 * 1000)[0], 100);
  assert.equal(app.nearestPoint(points, col, 150 * 1000)[0], 100);
  assert.equal(app.nearestPoint(points, col, 310 * 1000)[0], 400);
  assert.equal(app.nearestPoint(points, col, 9999 * 1000)[0], 400);
});

test("tooltipLines formats a point and caps battery at 100", () => {
  assert.deepEqual(app.tooltipLines([0, 21.26, 12.44, 108, 3.891], col),
    ["Humidity 12.4 %", "Temperature 21.3 °C", "Battery 100 % (3.89 V)"]);
  assert.deepEqual(app.tooltipLines([0, null, null, null, null], col),
    ["Humidity –", "Temperature –", "Battery – (–)"]);
});

const entry = (lastSeen, values) => ({ location: "bucket", last_seen: lastSeen, values });
const v = (value) => ({ value, ts: 0 });

test("statusSummary formats a normal reading", () => {
  const s = app.statusSummary(entry(1000, {
    humidity: v(12.44), temperature: v(21.26), battery_pct: v(71.4), battery_voltage: v(3.891),
  }), 1000 + 2 * 3600, 24, LEVELS, BATTERY_LEVELS);
  assert.equal(s.humidityText, "12.4%");
  assert.equal(s.level.key, "dry");
  assert.equal(s.stale, false);
  assert.equal(s.ageText, "Last reading 2 h ago");
  assert.equal(s.batteryText, "71%");
  assert.equal(s.voltageText, "3.89 V");
  assert.equal(s.temperatureText, "21.3 °C");
  assert.equal(s.batteryLevel, "ok");
});

test("statusSummary flags old readings after NO_DATA_HOURS", () => {
  const values = { humidity: v(16) };
  assert.equal(app.statusSummary(entry(0, values), 24 * 3600, 24, LEVELS).stale, false);
  assert.equal(app.statusSummary(entry(0, values), 24 * 3600 + 1, 24, LEVELS).stale, true);
  assert.equal(app.statusSummary(entry(0, values), 7 * 3600, 6, LEVELS).stale, true);
});

test("statusSummary caps battery at 100 and handles missing values", () => {
  const s = app.statusSummary(entry(0, {
    humidity: null, temperature: null, battery_pct: v(108), battery_voltage: null,
  }), 0, 24, LEVELS);
  assert.equal(s.batteryText, "100%");
  assert.equal(s.battery, 100);
  assert.equal(s.humidityText, "–");
  assert.equal(s.level.key, "none");
  assert.equal(s.voltageText, "–");
  assert.equal(s.temperatureText, "–");
});

test("statusSummary picks the battery level at or below each limit", () => {
  const level = (pct) =>
    app.statusSummary(entry(0, { battery_pct: v(pct) }), 0, 24, LEVELS, BATTERY_LEVELS).batteryLevel;
  const cases = [[93, "ok"], [30.5, "ok"], [30, "warning"], [15.5, "warning"], [15, "critical"],
    [5.5, "critical"], [5, "emergency"], [0, "emergency"]];
  for (const [pct, key] of cases) assert.equal(level(pct), key, String(pct));
  assert.equal(app.statusSummary(entry(0, {}), 0, 24, LEVELS, BATTERY_LEVELS).batteryLevel, "none");
});

test("removedViews returns the views whose location is gone", () => {
  const views = [{ location: "Lid A" }, { location: "Lid B" }, { location: "Lid C" }];
  assert.deepEqual(app.removedViews(views, [{ location: "Lid B" }]), [views[0], views[2]]);
  assert.deepEqual(app.removedViews(views, views.map((v) => ({ location: v.location }))), []);
  assert.deepEqual(app.removedViews(views, []), views);
  assert.deepEqual(app.removedViews([], [{ location: "Lid A" }]), []);
});
