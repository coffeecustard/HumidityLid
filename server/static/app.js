/* HumidityLid Lite Dashboard. Plain JavaScript; Apache ECharts is the only library. */
"use strict";

(function () {
  const DEFAULT_RANGE = "30d";
  const GAP_MS = 24 * 3600 * 1000; // break lines across gaps longer than this
  const PLOT_LEFT = 40;  // px, grid left edge (both panels and the slider)
  const PLOT_RIGHT = 12; // px, grid right margin
  const MIN_ZOOM_SPAN = 3600 * 1000; // do not zoom in past one hour
  const REFRESH_MS = 5 * 60 * 1000;
  const AGE_TICK_MS = 60 * 1000; // re-draw "x min ago" between refreshes
  // Half-circle gauge in the status card's SVG (viewBox 0 0 300 172).
  const GAUGE = { cx: 150, cy: 144, bandR: 138, trackR: 113, max: 30 };
  const BATTERY_FILL_WIDTH = 26; // px inside the battery icon at 100 %
  const BATTERY_LOW_PCT = 20;

  // ---------- pure helpers (no DOM) ----------

  /** { name: position } for the `columns` list that /api/readings returns. */
  function columnIndex(columns) {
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
  function seriesData(points, col, name, gapMs, transform) {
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
  function nearestPoint(points, col, timeMs) {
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
  function pinchWindow(start, end, anchorFrac, scale, bounds, minSpan) {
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
  function levelFor(humidity, levels) {
    if (humidity === null || humidity === undefined) return { key: "none", label: "No reading" };
    let level = levels[0];
    for (const l of levels) if (humidity >= l.from) level = l;
    return level;
  }

  /** Gauge bands as [{ key, from, to }]: each level up to the next one, the last up to max. */
  function gaugeBands(levels, max) {
    return levels.map((l, i) => ({
      key: l.key,
      from: l.from,
      to: i + 1 < levels.length ? levels[i + 1].from : max,
    }));
  }

  /** "just now", "12 min ago", "5 h ago", "3 d ago". */
  function formatAge(seconds) {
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
  function arcPath(cx, cy, r, from, to, max) {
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

  function fmt(value, digits, unit) {
    return value === null || value === undefined ? "–" : value.toFixed(digits) + unit;
  }

  /** Tooltip lines (after the date) for one API point. */
  function tooltipLines(p, col) {
    const battery = p[col.battery_pct];
    return [
      "Humidity " + fmt(p[col.humidity], 1, " %"),
      "Temperature " + fmt(p[col.temperature], 1, " °C"),
      "Battery " + fmt(battery === null ? null : Math.min(battery, 100), 0, " %") +
        " (" + fmt(p[col.battery_voltage], 2, " V") + ")",
    ];
  }

  /**
   * Everything the status card shows for one /api/status location entry.
   * now: server time in seconds; noDataHours: when the last reading counts as old;
   * levels: status.humidity_levels.
   */
  function statusSummary(entry, now, noDataHours, levels) {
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
      batteryLow: battery !== null && battery < BATTERY_LOW_PCT,
      voltageText: fmt(value("battery_voltage"), 2, " V"),
      temperatureText: fmt(value("temperature"), 1, " °C"),
    };
  }

  /** The views whose location is not in `locations` (the /api/status entries). */
  function removedViews(views, locations) {
    const present = new Set(locations.map((entry) => entry.location));
    return views.filter((view) => !present.has(view.location));
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      columnIndex, seriesData, nearestPoint, pinchWindow, levelFor, gaugeBands, formatAge, arcPath, fmt,
      tooltipLines, statusSummary, removedViews,
    };
    return; // loaded by a test runner, not a browser
  }

  // ---------- chart ----------

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  /** levels: status.humidity_levels, drawn as dashed lines where each one starts. */
  function chartOption(data, rangeName, levels) {
    const c = {
      text: cssVar("--text"),
      muted: cssVar("--muted"),
      grid: cssVar("--grid"),
      humidity: cssVar("--humidity"),
      battery: cssVar("--battery"),
      slider: cssVar("--slider"),
      handle: cssVar("--slider-handle"),
      card: cssVar("--card"),
    };
    const points = data.points;
    const col = columnIndex(data.columns);
    const boundaries = levels.filter((l) => l.from > 0);
    const xMin = rangeName === "all"
      ? (points.length ? points[0][col.ts] * 1000 : data.to * 1000 - GAP_MS)
      : data.from * 1000;
    const xMax = data.to * 1000;

    const xAxisBase = {
      type: "time",
      min: xMin,
      max: xMax,
      axisLine: { lineStyle: { color: c.grid } },
      axisTick: { show: false },
      splitLine: { show: false },
    };
    const label = { color: c.muted, fontSize: 13 };

    return {
      animation: false,
      backgroundColor: "transparent",
      textStyle: { fontFamily: getComputedStyle(document.body).fontFamily },
      title: [
        { text: "Humidity %", left: 0, top: 0, textStyle: { color: c.muted, fontSize: 14, fontWeight: "normal" } },
        { text: "Battery %", left: 0, top: 300, textStyle: { color: c.muted, fontSize: 14, fontWeight: "normal" } },
      ],
      grid: [
        { left: PLOT_LEFT, right: PLOT_RIGHT, top: 36, height: 240 },
        { left: PLOT_LEFT, right: PLOT_RIGHT, top: 330, height: 60 },
      ],
      xAxis: [
        Object.assign({}, xAxisBase, { gridIndex: 0, axisLabel: { show: false } }),
        Object.assign({}, xAxisBase, { gridIndex: 1, axisLabel: Object.assign({ hideOverlap: true }, label) }),
      ],
      yAxis: [
        {
          type: "value",
          gridIndex: 0,
          min: 0,
          max: (v) => Math.max(22, Math.ceil((v.max + 1) / 5) * 5),
          interval: 5,
          splitLine: { show: false },
          // Level boundaries are labelled by their dashed lines; show the rest every 10.
          axisLabel: Object.assign({
            formatter: (v) => (v % 10 === 0 && !boundaries.some((b) => b.from === v) ? String(v) : ""),
          }, label),
        },
        {
          type: "value",
          gridIndex: 1,
          min: 0,
          max: 100,
          interval: 100,
          splitLine: { show: false },
          axisLabel: label,
        },
      ],
      axisPointer: { link: [{ xAxisIndex: "all" }], snap: true },
      tooltip: {
        trigger: "axis",
        confine: true,
        backgroundColor: c.card,
        borderColor: c.grid,
        textStyle: { color: c.text },
        formatter: (params) => {
          const list = Array.isArray(params) ? params : [params];
          if (!list.length) return "";
          const p = nearestPoint(points, col, list[0].axisValue);
          if (!p) return "";
          const when = new Date(p[col.ts] * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
          return ["<strong>" + when + "</strong>"].concat(tooltipLines(p, col)).join("<br>");
        },
      },
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: [0, 1],
          filterMode: "none",
          zoomOnMouseWheel: true,
          moveOnMouseMove: true,
          moveOnMouseWheel: false,
          // Let vertical swipes scroll the page (CSS touch-action: pan-y on .chart).
          preventDefaultMouseMove: false,
        },
        {
          type: "slider",
          xAxisIndex: [0, 1],
          filterMode: "none",
          left: PLOT_LEFT,
          right: PLOT_RIGHT,
          bottom: 6,
          height: 30,
          showDetail: false,
          showDataShadow: false,
          brushSelect: false,
          borderColor: c.handle,
          backgroundColor: c.slider,
          fillerColor: "rgba(128,128,128,0.15)",
          handleStyle: { color: c.handle, borderColor: c.handle },
          moveHandleSize: 0,
        },
      ],
      series: [
        {
          name: "Humidity",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          connectNulls: false,
          lineStyle: { width: 2, color: c.humidity },
          itemStyle: { color: c.humidity },
          data: seriesData(points, col, "humidity", GAP_MS),
          markLine: {
            silent: true,
            symbol: "none",
            animation: false,
            label: { position: "start", formatter: "{c}", color: c.muted, fontSize: 13 },
            data: boundaries.map((l) => ({
              yAxis: l.from,
              lineStyle: { type: "dashed", width: 1.5, color: cssVar("--" + l.key) },
            })),
          },
        },
        {
          name: "Battery",
          type: "line",
          xAxisIndex: 1,
          yAxisIndex: 1,
          showSymbol: false,
          connectNulls: false,
          lineStyle: { width: 2, color: c.battery },
          itemStyle: { color: c.battery },
          data: seriesData(points, col, "battery_pct", GAP_MS, (v) => Math.min(v, 100)),
        },
      ],
    };
  }

  // ---------- page ----------

  const views = []; // { location, el, chart, range, data, bounds, entry }
  let status = null; // last /api/status answer
  let statusFetchedAt = 0; // Date.now() when it arrived

  async function getJSON(url) {
    const response = await fetch(url, { cache: "no-store" });
    if (!response.ok) throw new Error(url + " returned HTTP " + response.status);
    return response.json();
  }

  /** The zoomed-in window as [startMs, endMs], or null when showing the whole range. */
  function currentZoom(view) {
    const option = view.chart.getOption();
    const dz = option && option.dataZoom && option.dataZoom[0];
    if (!dz || (dz.start <= 0 && dz.end >= 100)) return null;
    return [dz.startValue, dz.endValue];
  }

  /** Draw the chart. keepZoom keeps a zoomed-in window (refresh, theme change). */
  function render(view, keepZoom) {
    if (!view.data) return;
    const zoom = keepZoom ? currentZoom(view) : null;
    const option = chartOption(view.data, view.range, status.humidity_levels);
    view.bounds = [option.xAxis[0].min, option.xAxis[0].max];
    view.chart.setOption(option, { notMerge: true });
    if (zoom) {
      view.chart.dispatchAction({ type: "dataZoom", dataZoomIndex: 0, startValue: zoom[0], endValue: zoom[1] });
    }
    view.el.querySelector(".chart-empty").hidden = view.data.points.length > 0;
  }

  async function loadRange(view, rangeName, keepZoom) {
    view.range = rangeName;
    for (const b of view.el.querySelectorAll(".range-buttons button")) {
      b.setAttribute("aria-pressed", String(b.dataset.range === rangeName));
    }
    const url = "api/readings?location=" + encodeURIComponent(view.location) +
      "&range=" + encodeURIComponent(rangeName);
    try {
      const data = await getJSON(url);
      if (view.range !== rangeName) return; // a newer click won
      if (!views.includes(view)) return; // its location was removed meanwhile
      view.data = data;
      render(view, keepZoom);
    } catch (err) {
      console.error(err);
      const empty = view.el.querySelector(".chart-empty");
      empty.textContent = "Could not load readings. Try again.";
      empty.hidden = false;
    }
  }

  /**
   * Two-finger pinch zoom that follows the fingers. ECharts' own pinch zooms a
   * fixed step per touch event, which is far too fast on phones, so two-finger
   * gestures are handled here and kept away from ECharts. One-finger pans, the
   * wheel and the slider stay with ECharts.
   */
  function attachPinch(view, chartEl) {
    let pinch = null;
    const distance = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);

    function visibleWindow() {
      const width = chartEl.clientWidth;
      // x pixel -> time on the shared x axis; needs no y, so panel layout is irrelevant.
      return [
        view.chart.convertFromPixel({ xAxisIndex: 1 }, PLOT_LEFT),
        view.chart.convertFromPixel({ xAxisIndex: 1 }, width - PLOT_RIGHT),
      ];
    }

    chartEl.addEventListener("touchstart", (e) => {
      if (e.touches.length !== 2 || !view.bounds) return;
      e.stopPropagation();
      e.preventDefault();
      const r = chartEl.getBoundingClientRect();
      const plotWidth = r.width - PLOT_LEFT - PLOT_RIGHT;
      const centreX = (e.touches[0].clientX + e.touches[1].clientX) / 2 - r.left;
      const [start, end] = visibleWindow();
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
      pinch = {
        start, end,
        dist: distance(e.touches),
        anchor: Math.min(1, Math.max(0, (centreX - PLOT_LEFT) / plotWidth)),
      };
    }, { capture: true, passive: false });

    chartEl.addEventListener("touchmove", (e) => {
      if (!pinch || e.touches.length !== 2) return;
      e.stopPropagation();
      e.preventDefault();
      const scale = distance(e.touches) / pinch.dist;
      const [startValue, endValue] = pinchWindow(pinch.start, pinch.end, pinch.anchor, scale,
        view.bounds, MIN_ZOOM_SPAN);
      view.chart.dispatchAction({ type: "dataZoom", dataZoomIndex: 0, startValue, endValue });
    }, { capture: true, passive: false });

    const end = (e) => { if (e.touches.length < 2) pinch = null; };
    chartEl.addEventListener("touchend", end, { capture: true });
    chartEl.addEventListener("touchcancel", end, { capture: true });
  }

  function setText(el, selector, text) {
    el.querySelector(selector).textContent = text;
  }

  function drawStatus(view, now) {
    const s = statusSummary(view.entry, now, status.no_data_hours, status.humidity_levels);
    const card = view.el.querySelector(".status-card");
    card.classList.toggle("stale", s.stale);

    const age = card.querySelector(".age");
    age.textContent = s.ageText;
    age.classList.toggle("stale", s.stale);
    age.title = new Date(view.entry.last_seen * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

    const gauge = card.querySelector(".gauge");
    gauge.setAttribute("class", "gauge level-" + s.level.key);
    gauge.setAttribute("aria-label", "Humidity " + s.humidityText + ", " + s.level.label +
      (s.stale ? ". This reading is old." : ""));
    card.querySelector(".gauge-fill").setAttribute("d", s.humidity === null || s.humidity <= 0
      ? ""
      : arcPath(GAUGE.cx, GAUGE.cy, GAUGE.trackR, 0, s.humidity, GAUGE.max));
    setText(card, ".gauge-value", s.humidityText);
    setText(card, ".gauge-level", s.level.label);

    const level = card.querySelector(".battery-level");
    level.setAttribute("width", s.battery === null ? 0 : (BATTERY_FILL_WIDTH * s.battery) / 100);
    level.classList.toggle("low", s.batteryLow);
    setText(card, ".battery-pct", s.batteryText);
    setText(card, ".battery-voltage", s.voltageText);
    setText(card, ".temperature", s.temperatureText);
  }

  /** Server time now, estimated from the last status answer. */
  function serverNow() {
    return status.now + (Date.now() - statusFetchedAt) / 1000;
  }

  function addLocation(container, location) {
    const tpl = document.getElementById("location-template");
    const el = tpl.content.firstElementChild.cloneNode(true);
    el.querySelector(".location-name").textContent = location;
    const bands = el.querySelector(".gauge-bands");
    for (const band of gaugeBands(status.humidity_levels, GAUGE.max)) {
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("class", "band band-" + band.key);
      path.setAttribute("d", arcPath(GAUGE.cx, GAUGE.cy, GAUGE.bandR, band.from, band.to, GAUGE.max));
      bands.appendChild(path);
    }
    el.querySelector(".gauge-track").setAttribute("d",
      arcPath(GAUGE.cx, GAUGE.cy, GAUGE.trackR, 0, GAUGE.max, GAUGE.max));
    container.appendChild(el);

    const chartEl = el.querySelector(".chart");
    chartEl.setAttribute("aria-label", "Humidity and battery over time, " + location);
    const chart = echarts.init(chartEl, null, { renderer: "canvas" });
    const view = { location, el, chart, range: DEFAULT_RANGE, data: null, bounds: null, entry: null };
    views.push(view);
    attachPinch(view, chartEl);

    el.querySelector(".range-buttons").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-range]");
      if (button) loadRange(view, button.dataset.range, false);
    });
    view.resizeObserver = new ResizeObserver(() => chart.resize());
    view.resizeObserver.observe(chartEl);
    loadRange(view, DEFAULT_RANGE, false);
    return view;
  }

  function showMessage(container, text) {
    container.replaceChildren();
    const p = document.createElement("p");
    p.className = "message";
    p.textContent = text;
    container.appendChild(p);
  }

  function timeText(ms) {
    return new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  let refreshing = false;

  /** Fetch /api/status, update every status card and reload every chart. */
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    const container = document.getElementById("locations");
    const updated = document.getElementById("updated");
    try {
      let answer;
      try {
        answer = await getJSON("api/status");
      } catch (err) {
        console.error(err);
        updated.classList.add("failed");
        if (views.length) {
          updated.textContent = "Could not reach the server. Last update " + timeText(statusFetchedAt);
        } else {
          updated.textContent = "";
          showMessage(container, "Could not reach the dashboard server. Trying again in 5 minutes.");
        }
        return;
      }
      status = answer;
      statusFetchedAt = Date.now();
      updated.classList.remove("failed");
      updated.textContent = "Updated " + timeText(statusFetchedAt);

      // Drop cards for locations the server no longer returns (e.g. an older backup restored).
      for (const view of removedViews(views, status.locations)) {
        view.resizeObserver.disconnect();
        view.chart.dispose();
        view.el.remove();
        views.splice(views.indexOf(view), 1);
      }

      if (!status.locations.length) {
        container.replaceChildren(document.getElementById("empty-template").content.cloneNode(true));
        return;
      }
      if (!views.length) container.replaceChildren();
      for (const entry of status.locations) {
        let view = views.find((v) => v.location === entry.location);
        if (view) {
          view.entry = entry;
          drawStatus(view, status.now);
          loadRange(view, view.range, true);
        } else {
          view = addLocation(container, entry.location);
          view.entry = entry;
          drawStatus(view, status.now);
        }
      }
    } finally {
      refreshing = false;
    }
  }

  // Follow the system light/dark setting.
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    for (const view of views) render(view, true);
  });

  // Every 5 minutes while visible, and at once when the page is shown again.
  setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && Date.now() - statusFetchedAt > AGE_TICK_MS) refresh();
  });
  setInterval(() => {
    if (document.hidden || !status) return;
    const now = serverNow();
    for (const view of views) if (view.entry) drawStatus(view, now);
  }, AGE_TICK_MS);

  refresh();
})();
