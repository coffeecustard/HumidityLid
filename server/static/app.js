/* HumidityLid Lite Dashboard. Plain JavaScript; Apache ECharts is the only library. */
"use strict";

(function () {
  const DEFAULT_RANGE = "30d";
  const GAP_MS = 24 * 3600 * 1000; // break lines across gaps longer than this
  const THRESHOLDS = [
    { value: 15, color: "--watch" },
    { value: 18, color: "--warning" },
    { value: 20, color: "--critical" },
  ];
  // Column positions in /api/readings points: [ts, temperature, humidity, battery_pct, battery_voltage]
  const COL = { ts: 0, temperature: 1, humidity: 2, battery_pct: 3, battery_voltage: 4 };
  const PLOT_LEFT = 40;  // px, grid left edge (both panels and the slider)
  const PLOT_RIGHT = 12; // px, grid right margin
  const MIN_ZOOM_SPAN = 3600 * 1000; // do not zoom in past one hour

  // ---------- pure helpers (no DOM) ----------

  /**
   * Turn API points into ECharts [timeMs, value] pairs for one column.
   * Missing values are skipped; a null point is inserted where consecutive
   * values are more than gapMs apart, so the line breaks there.
   */
  function seriesData(points, col, gapMs, transform) {
    const out = [];
    let prev = null;
    for (const p of points) {
      const v = p[col];
      if (v === null || v === undefined) continue;
      const t = p[COL.ts] * 1000;
      if (prev !== null && t - prev > gapMs) out.push([prev + (t - prev) / 2, null]);
      out.push([t, transform ? transform(v) : v]);
      prev = t;
    }
    return out;
  }

  /** The point whose time is closest to timeMs (points sorted by time), or null. */
  function nearestPoint(points, timeMs) {
    if (!points.length) return null;
    let lo = 0;
    let hi = points.length - 1;
    const t = timeMs / 1000;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (points[mid][COL.ts] < t) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(points[lo - 1][COL.ts] - t) <= Math.abs(points[lo][COL.ts] - t)) lo -= 1;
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

  function fmt(value, digits, unit) {
    return value === null || value === undefined ? "–" : value.toFixed(digits) + unit;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { seriesData, nearestPoint, pinchWindow, fmt };
    return; // loaded by a test runner, not a browser
  }

  // ---------- chart ----------

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function chartOption(data, rangeName) {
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
    const xMin = rangeName === "all"
      ? (points.length ? points[0][COL.ts] * 1000 : data.to * 1000 - GAP_MS)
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
          // 15, 18 and 20 are labelled by the threshold lines; show the rest every 10.
          axisLabel: Object.assign({
            formatter: (v) => (v % 10 === 0 && v !== 20 ? String(v) : ""),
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
          const p = nearestPoint(points, list[0].axisValue);
          if (!p) return "";
          const when = new Date(p[COL.ts] * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
          return [
            "<strong>" + when + "</strong>",
            "Humidity " + fmt(p[COL.humidity], 1, " %"),
            "Temperature " + fmt(p[COL.temperature], 1, " °C"),
            "Battery " + fmt(p[COL.battery_pct] === null ? null : Math.min(p[COL.battery_pct], 100), 0, " %") +
              " (" + fmt(p[COL.battery_voltage], 2, " V") + ")",
          ].join("<br>");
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
          data: seriesData(points, COL.humidity, GAP_MS),
          markLine: {
            silent: true,
            symbol: "none",
            animation: false,
            label: { position: "start", formatter: "{c}", color: c.muted, fontSize: 13 },
            data: THRESHOLDS.map((t) => ({
              yAxis: t.value,
              lineStyle: { type: "dashed", width: 1.5, color: cssVar(t.color) },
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
          data: seriesData(points, COL.battery_pct, GAP_MS, (v) => Math.min(v, 100)),
        },
      ],
    };
  }

  // ---------- page ----------

  const views = []; // { location, el, chart, range, data }

  async function getJSON(url) {
    const response = await fetch(url, { cache: "no-store" });
    if (!response.ok) throw new Error(url + " returned HTTP " + response.status);
    return response.json();
  }

  function render(view) {
    if (!view.data) return;
    const option = chartOption(view.data, view.range);
    view.bounds = [option.xAxis[0].min, option.xAxis[0].max];
    view.chart.setOption(option, { notMerge: true });
    view.el.querySelector(".chart-empty").hidden = view.data.points.length > 0;
  }

  async function loadRange(view, rangeName) {
    view.range = rangeName;
    for (const b of view.el.querySelectorAll(".range-buttons button")) {
      b.setAttribute("aria-pressed", String(b.dataset.range === rangeName));
    }
    const url = "api/readings?location=" + encodeURIComponent(view.location) +
      "&range=" + encodeURIComponent(rangeName);
    try {
      const data = await getJSON(url);
      if (view.range !== rangeName) return; // a newer click won
      view.data = data;
      render(view);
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
      const y = 360; // inside the lower panel
      const a = view.chart.convertFromPixel({ gridIndex: 1 }, [PLOT_LEFT, y]);
      const b = view.chart.convertFromPixel({ gridIndex: 1 }, [width - PLOT_RIGHT, y]);
      return [a[0], b[0]];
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

  function addLocation(container, location) {
    const tpl = document.getElementById("location-template");
    const el = tpl.content.firstElementChild.cloneNode(true);
    el.querySelector(".location-name").textContent = location;
    container.appendChild(el);

    const chartEl = el.querySelector(".chart");
    const chart = echarts.init(chartEl, null, { renderer: "canvas" });
    const view = { location, el, chart, range: DEFAULT_RANGE, data: null, bounds: null };
    views.push(view);
    attachPinch(view, chartEl);

    el.querySelector(".range-buttons").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-range]");
      if (button) loadRange(view, button.dataset.range);
    });
    new ResizeObserver(() => chart.resize()).observe(chartEl);
    loadRange(view, DEFAULT_RANGE);
  }

  async function start() {
    const container = document.getElementById("locations");
    let status;
    try {
      status = await getJSON("api/status");
    } catch (err) {
      console.error(err);
      container.innerHTML = "";
      const p = document.createElement("p");
      p.className = "message";
      p.textContent = "Could not reach the dashboard server.";
      container.appendChild(p);
      return;
    }
    container.innerHTML = "";
    if (!status.locations.length) {
      const p = document.createElement("p");
      p.className = "message";
      p.textContent = "No readings yet. The page fills in after the first reading from the sensor.";
      container.appendChild(p);
      return;
    }
    for (const loc of status.locations) addLocation(container, loc.location);
  }

  // Follow the system light/dark setting.
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    for (const view of views) render(view);
  });

  start();
})();
