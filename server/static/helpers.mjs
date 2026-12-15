/* Pure helpers for the HumidityLid page (no DOM). Imported by app.js and by
   tests/helpers.test.mjs (run: node --test tests/). */

/** { name: position } for the `columns` list that /api/readings returns. */
export function columnIndex(columns) {
  const col = {};
  columns.forEach((name, i) => { col[name] = i; });
  return col;
}

/**
 * Turn API points into ECharts [timeMs, value] pairs for one column.
 * col: columnIndex() of the response; name: the column to plot.
 * Missing values are skipped; a null point is inserted where consecutive
 * values are more than gapMs apart, so the line breaks there.
 */
export function seriesData(points, col, name, gapMs, transform) {
  const out = [];
  let prev = null;
  for (const p of points) {
    const v = p[col[name]];
    if (v === null || v === undefined) continue;
    const t = p[col.ts] * 1000;
    if (prev !== null && t - prev > gapMs) out.push([prev + (t - prev) / 2, null]);
    out.push([t, transform ? transform(v) : v]);
    prev = t;
  }
  return out;
}

/** The point whose time is closest to timeMs (points sorted by time), or null. */
export function nearestPoint(points, col, timeMs) {
  if (!points.length) return null;
  let lo = 0;
  let hi = points.length - 1;
  const t = timeMs / 1000;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid][col.ts] < t) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(points[lo - 1][col.ts] - t) <= Math.abs(points[lo][col.ts] - t)) lo -= 1;
  return points[lo];
}

/**
 * New visible time window for a pinch.
 * start/end: window when the pinch began (ms); anchorFrac: pinch centre as a
 * fraction of the plot width; scale: current finger distance / starting distance.
 * Keeps the time under the fingers fixed, clamps to bounds and a minimum span.
 */
export function pinchWindow(start, end, anchorFrac, scale, bounds, minSpan) {
  const full = bounds[1] - bounds[0];
  let span = (end - start) / Math.max(scale, 1e-6);
  span = Math.min(full, Math.max(Math.min(minSpan, full), span));
  const anchor = start + anchorFrac * (end - start);
  let newStart = anchor - anchorFrac * span;
  newStart = Math.min(bounds[1] - span, Math.max(bounds[0], newStart));
  return [newStart, newStart + span];
}

/**
 * Humidity level for a reading: the highest of `levels` (status.humidity_levels,
 * lowest first, each { key, label, from }) whose `from` it reaches.
 */
export function levelFor(humidity, levels) {
  if (humidity === null || humidity === undefined) return { key: "none", label: "No reading" };
  let level = levels[0];
  for (const l of levels) if (humidity >= l.from) level = l;
  return level;
}

/** Gauge bands as [{ key, from, to }]: each level up to the next one, the last up to max. */
export function gaugeBands(levels, max) {
  return levels.map((l, i) => ({
    key: l.key,
    from: l.from,
    to: i + 1 < levels.length ? levels[i + 1].from : max,
  }));
}

/** "just now", "12 min ago", "5 h ago", "3 d ago". Same wording as notify.format_age;
    tests/age_cases.json holds the cases both must pass. */
export function formatAge(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 48 * 3600) return Math.floor(s / 3600) + " h ago";
  return Math.floor(s / 86400) + " d ago";
}

/**
 * SVG path for an arc of the half-circle gauge, from value `from` to `to`
 * on a 0..max scale (0 on the left, max on the right). Values are clamped,
 * so anything above max is pinned at the end.
 */
export function arcPath(cx, cy, r, from, to, max) {
  const clamp = (v) => Math.min(max, Math.max(0, v));
  const point = (v) => {
    const angle = Math.PI * (1 - clamp(v) / max);
    return [cx + r * Math.cos(angle), cy - r * Math.sin(angle)];
  };
  const [x1, y1] = point(from);
  const [x2, y2] = point(to);
  const f = (n) => Math.round(n * 100) / 100;
  return "M " + f(x1) + " " + f(y1) + " A " + r + " " + r + " 0 0 1 " + f(x2) + " " + f(y2);
}

export function fmt(value, digits, unit) {
  return value === null || value === undefined ? "–" : value.toFixed(digits) + unit;
}

/** Tooltip lines (after the date) for one API point. */
export function tooltipLines(p, col) {
  const battery = p[col.battery_pct];
  return [
    "Humidity " + fmt(p[col.humidity], 1, " %"),
    "Temperature " + fmt(p[col.temperature], 1, " °C"),
    "Battery " + fmt(battery === null ? null : Math.min(battery, 100), 0, " %") +
      " (" + fmt(p[col.battery_voltage], 2, " V") + ")",
  ];
}

/**
 * The battery level key for pct: "ok" above every level, "none" without a reading,
 * else the key of the lowest level pct is at or below (levels: status.battery_levels).
 */
export function batteryLevelFor(pct, levels) {
  if (pct === null || pct === undefined) return "none";
  let key = "ok";
  for (const l of levels) if (pct <= l.at_most) key = l.key;
  return key;
}

/**
 * Everything the status card shows for one /api/status location entry.
 * now: server time in seconds; noDataHours: when the last reading counts as old;
 * levels: status.humidity_levels; batteryLevels: status.battery_levels.
 */
export function statusSummary(entry, now, noDataHours, levels, batteryLevels) {
  const value = (name) => {
    const v = entry.values && entry.values[name];
    return v ? v.value : null;
  };
  const humidity = value("humidity");
  const batteryRaw = value("battery_pct");
  const battery = batteryRaw === null ? null : Math.min(100, Math.max(0, batteryRaw));
  const ageSeconds = now - entry.last_seen;
  const level = levelFor(humidity, levels);
  return {
    humidity,
    humidityText: fmt(humidity, 1, "%"),
    level,
    stale: ageSeconds > noDataHours * 3600,
    ageText: "Last reading " + formatAge(ageSeconds),
    battery,
    batteryText: fmt(battery, 0, "%"),
    batteryLevel: batteryLevelFor(battery, batteryLevels || []),
    voltageText: fmt(value("battery_voltage"), 2, " V"),
    temperatureText: fmt(value("temperature"), 1, " °C"),
  };
}

/** The views whose location is not in `locations` (the /api/status entries). */
export function removedViews(views, locations) {
  const present = new Set(locations.map((entry) => entry.location));
  return views.filter((view) => !present.has(view.location));
}
