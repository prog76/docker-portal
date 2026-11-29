// Capture JS errors for test detection — installed before any chart code runs
window.__js_errors = window.__js_errors || [];
var _prevOnError = window.onerror;
window.onerror = function(msg, url, line, col, err) {
  window.__js_errors.push({msg: String(msg), url: String(url), line: line, col: col});
  if (_prevOnError) _prevOnError(msg, url, line, col, err);
  return false;
};

// ---------------- Prometheus text parser ----------------
// Parses the Prometheus text exposition format into {metrics, help, type}.
// metrics: {metricName: [{labels, value, timestamp}], ...}

// Format bytes to human readable (MB/GB)
function formatBytes(bytes) {
  if (bytes == null || !Number.isFinite(bytes)) return '--';
  if (bytes < 1024) return bytes.toFixed(0) + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  if (bytes < 1024 * 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  return (bytes / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}

// Format timestamp as HH:MM:SS
function formatTime(ms) {
  const d = new Date(ms);
  const h = String(d.getHours()).padStart(2, '0');
  const m = String(d.getMinutes()).padStart(2, '0');
  const s = String(d.getSeconds()).padStart(2, '0');
  return h + ':' + m + ':' + s;
}


function parsePrometheusText(text) {
  const metrics = {};
  const help = {};
  const type = {};
  const lines = text.split('\n');
  const labelRe = /([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"/g;
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith('# HELP ')) {
      const m = trimmed.match(/^# HELP (\S+)\s+(.*)$/);
      if (m) help[m[1]] = m[2];
      continue;
    }
    if (trimmed.startsWith('# TYPE ')) {
      const m = trimmed.match(/^# TYPE (\S+)\s+(\w+)$/);
      if (m) type[m[1]] = m[2];
      continue;
    }
    if (trimmed.startsWith('#')) continue;
    const m = trimmed.match(/^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+)(\s+\d+)?$/);
    if (!m) continue;
    const metricName = m[1];
    const labelsStr = m[2] || '{}';
    const value = parseFloat(m[3]);
    const timestamp = Date.now();
    const labels = {};
    if (labelsStr !== '{}') {
      const inner = labelsStr.slice(1, -1);
      let lm;
      while ((lm = labelRe.exec(inner)) !== null) {
        labels[lm[1]] = lm[2];
      }
    }
    if (!metrics[metricName]) metrics[metricName] = [];
    metrics[metricName].push({labels, value, timestamp});
  }
  return {metrics, help, type};
}

// Build uPlot charts from already-parsed Prometheus metrics data.
// metricsByName: {metricName: [{labels, value, timestamp}], ...}
function buildChartsFromParsed(metricsByName, cname, socket, port, path, root, tabId) {
  const seriesStrokes = ['#2563eb', '#059669', '#7c3aed', '#d97706', '#64748b', '#0ea5e9', '#10b981', '#f43f5e', '#a855f7', '#fb923c', '#84cc16', '#ec4899'];
  const metricNames = Object.keys(metricsByName).filter(metric => metricsByName[metric] && metricsByName[metric].length).sort();

  metricNames.forEach((metric, i) => {
    const samples = metricsByName[metric];
    const seriesMap = new Map();
    samples.forEach(s => {
      const sig = JSON.stringify(s.labels);
      if (!seriesMap.has(sig)) seriesMap.set(sig, {labels: s.labels, points: []});
      seriesMap.get(sig).points.push([s.timestamp, s.value]);
    });
    const series = Array.from(seriesMap.values());

    const allTs = new Set();
    series.forEach(s => s.points.forEach(p => allTs.add(p[0])));
    const timeCol = Array.from(allTs).sort((a, b) => a - b);
    const cols = [timeCol];
    const labels = [metric];
    series.forEach(s => {
      const pointMap = new Map(s.points);
      const dataCol = timeCol.map(t => pointMap.get(t) ?? null);
      cols.push(dataCol);
      const lbl = Object.keys(s.labels).length > 0
        ? Object.values(s.labels).join(', ')
        : socket + '-' + cname;
      labels.push(lbl);
    });

    const metricType = metric.includes('memory') ? 'bytes' : (metric.includes('cpu') ? 'percent' : (metric.includes('network') ? 'bytes' : 'raw'));
    const wrap = document.createElement('div');
    wrap.className = 'chart-wrap';
    wrap.id = 'up-' + tabId + '-' + i;
    wrap.innerHTML = `<div class="chart-title">${escapeHtml(metric)}</div>`;
    root.appendChild(wrap);

    createUPlotChart(wrap, tabId, i, metric, cols, labels, cname, socket, 'proxy', port, path, seriesStrokes, series.map(s => JSON.stringify(s.labels)), metricType);
  });
}

// Build resource metric charts (CPU, memory) from unified proxy /metrics endpoint.
// The proxy /metrics returns resource metrics for ALL containers — uniform backend response.
async function buildResourceCharts(container, root, tabId) {
  const cname = container.name;
  const seriesStrokes = ['#2563eb', '#059669', '#7c3aed', '#d97706', '#64748b', '#0ea5e9', '#10b981', '#f43f5e', '#a855f7', '#fb923c', '#84cc16', '#ec4899'];
  const RESOURCE_METRICS = ['cpu_usage_percent', 'memory_usage_bytes', 'network_receive_bytes_total', 'network_transmit_bytes_total'];

  // Unified proxy endpoint: /metrics for docker-portal includes ALL containers' resource metrics
  const proxyUrl = '/proxy/socket/private/docker-portal/9099/metrics';

  try {
    const r = await fetch(proxyUrl);
    if (!r.ok) return;
    const text = await r.text();
    const parsed = parsePrometheusText(text);

    for (let mi = 0; mi < RESOURCE_METRICS.length; mi++) {
      const metric = RESOURCE_METRICS[mi];
      const samples = (parsed.metrics[metric] || []).filter(s =>
        s.labels.container === cname && s.labels.socket === container.socket
      );
      if (!samples.length) continue;

      const seriesMap = new Map();
      samples.forEach(s => {
        const sig = JSON.stringify(s.labels);
        if (!seriesMap.has(sig)) seriesMap.set(sig, {labels: s.labels, points: []});
        seriesMap.get(sig).points.push([s.timestamp, s.value]);
      });

      const allTs = new Set();
      seriesMap.forEach(s => s.points.forEach(p => allTs.add(p[0])));
      const timeCol = Array.from(allTs).sort((a, b) => a - b);
      const cols = [timeCol];
      const labels = [metric];
      const seriesSigs = [];

      seriesMap.forEach(s => {
        const pointMap = new Map(s.points);
        const dataCol = timeCol.map(t => pointMap.get(t) ?? null);
        cols.push(dataCol);
        const lbl = Object.keys(s.labels || {}).length > 0
          ? Object.values(s.labels).join(', ')
          : container.socket + '-' + cname;
        labels.push(lbl);
        seriesSigs.push(JSON.stringify(s.labels || {}));
      });

      const metricType = metric.includes('memory') ? 'bytes' : (metric.includes('cpu') ? 'percent' : (metric.includes('network') ? 'bytes' : 'raw'));
      const wrap = document.createElement('div');
      wrap.className = 'chart-wrap';
      wrap.id = 'up-res-' + tabId + '-' + mi;
      wrap.innerHTML = `<div class="chart-title">${escapeHtml(metric)}</div>`;
      root.appendChild(wrap);

      createUPlotChart(wrap, tabId, 'res-' + mi, metric, cols, labels, 'docker-portal', 'private', 'proxy', 9099, '/metrics', seriesStrokes, seriesSigs, metricType);
    }
  } catch (e) {
    // ignore resource chart errors
  }
}

// Shared chart creation: uPlot instance following the stream-data demo pattern.
// Legend shows last values via manual val spans (uPlot native value callback unreliable)
// Hides uPlot's .u-value column via CSS to avoid duplicate values
// Stores accumulated cols in chartRefs so refreshCharts can append/stream.
// metricType: 'percent' | 'bytes' | 'raw' — controls value formatting
function createUPlotChart(wrap, tabId, idx, metricName, cols, labels, cname, socket, source, port, path, seriesStrokes, seriesSigs, metricType) {
  window.__cupl = window.__cupl || [];
  window.__cupl.push('start: ' + metricName);
  const seriesStrokesLocal = seriesStrokes;
  const w = wrap.clientWidth || 600;
  const isBytes = metricType === 'bytes';
  let updateHoveredLegendValues = () => {};
  const u = (() => {
    try {
      return new uPlot({
        id: 'up-' + tabId + '-' + idx,
        width: w,
        height: 200,
        ms: 1, // timestamps are in milliseconds
        cursor: { show: true, x: true, y: true, drag: { setScale: false } },
        hooks: { setCursor: [u => updateHoveredLegendValues(u.cursor.idx)] },
        select: { show: false },
        legend: { show: true, isolate: false },
        axes: [{
          stroke: () => '#ffffff',
          grid: { stroke: () => '#555555' },
          fontSize: '10px',
          time: true,
        }, {
          stroke: () => '#ffffff',
          grid: { stroke: () => '#555555' },
          fontSize: '10px',
          size: 100,
          values: (u, vals, space) => vals.map(v => isBytes ? formatBytes(v) : (v == null ? '--' : v.toFixed(0))),
        }],
        series: labels.map((lb, ci) => {
          const cfg = {
            label: ci === 0 ? 'time' : lb,
          };
          if (ci > 0) {
            cfg.stroke = seriesStrokes[(ci - 1) % seriesStrokes.length];
            cfg.show = true;
            cfg.value = (u, v) => v == null ? null : isBytes ? formatBytes(v) : v.toFixed(1);
          }
          return cfg;
        })
      }, cols, wrap);
    } catch(e) {
      window.__js_errors = window.__js_errors || [];
      window.__js_errors.push({msg: 'uPlot constructor threw: ' + e.message, url: location.href, line: 179, col: 0});
      return null;
    }
  })();
  // Defensive: if uPlot creation failed, u may be undefined or u.root missing
  if (!u || !u.root) {
    window.__cupl = window.__cupl || [];
    window.__cupl.push('uplot-null: ' + metricName);
    window.__js_errors = window.__js_errors || [];
    window.__js_errors.push({msg: 'uPlot creation failed (null root) for ' + metricName, url: location.href, line: 179, col: 0});
    return;
  }
  window.__cupl.push('uplot-created: ' + metricName + ' status=' + u.status);
  // uPlot's setSize() ignores args; directly size canvas and set u.width/u.height
  try {
    const canvasEl = u.root.querySelector('canvas');
    const dpr = window.devicePixelRatio || 1;
    canvasEl.width = w * dpr;
    canvasEl.height = 200 * dpr;
    canvasEl.style.width = w + 'px';
    canvasEl.style.height = '200px';
    u.width = w;
    u.height = 200;
  } catch(e) {
    window.__cupl = window.__cupl || [];
    window.__cupl.push('canvas-error: ' + metricName + ' ' + e.message);
  }
  chartRefs.push({ u, cname, metric: metricName, socket, port, path, seriesStrokes, cols, labels, source, seriesSigs, tabId });
  window.__cupl.push('appended: ' + metricName);
  const seriesGroups = new Map();
  (seriesSigs || []).forEach((sig, seriesOffset) => {
    try {
      const seriesLabels = JSON.parse(sig || '{}');
      const keys = Object.keys(seriesLabels);
      if (keys.length < 2) return;
      const groupName = keys.slice(0, -1).map(key => seriesLabels[key]).join(', ');
      if (!seriesGroups.has(groupName)) seriesGroups.set(groupName, []);
      seriesGroups.get(groupName).push(seriesOffset + 1);
    } catch (e) {}
  });
  const groupToggles = new Map();
  const multiSeriesGroups = Array.from(seriesGroups.entries()).filter(([, indices]) => indices.length > 1);
  const title = wrap.querySelector('.chart-title');
  const controls = document.createElement('div');
  controls.className = 'series-groups';
  const showHiddenButton = document.createElement('button');
  showHiddenButton.type = 'button';
  showHiddenButton.className = 'series-show-hidden';
  showHiddenButton.textContent = 'Show hidden series';
  showHiddenButton.style.display = 'none';
  showHiddenButton.addEventListener('click', () => {
    for (let seriesIdx = 1; seriesIdx < u.series.length; seriesIdx++) {
      if (!u.series[seriesIdx].show) u.setSeries(seriesIdx, { show: true }, true);
    }
    if (u.__syncLegendState) u.__syncLegendState();
    if (u.__updateLegendValues) u.__updateLegendValues();
  });
  multiSeriesGroups.forEach(([groupName, indices]) => {
      const label = document.createElement('label');
      label.className = 'series-group-toggle';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = true;
      checkbox.addEventListener('change', () => {
        indices.forEach(seriesIdx => u.setSeries(seriesIdx, { show: checkbox.checked }, true));
        checkbox.indeterminate = false;
        if (u.__syncLegendState) u.__syncLegendState();
        if (u.__updateLegendValues) u.__updateLegendValues();
      });
      label.appendChild(checkbox);
      label.appendChild(document.createTextNode(groupName));
      controls.appendChild(label);
      groupToggles.set(groupName, { checkbox, indices });
  });
  controls.appendChild(showHiddenButton);
  if (title && (multiSeriesGroups.length || labels.length > 1)) title.appendChild(controls);
  u.__seriesGroupToggles = groupToggles;
  // Add manual value spans to legend labels (uPlot 1.6.22 value callback unreliable for streaming)
  // Hides uPlot's .u-value column via CSS to avoid duplicate values
  (function attachValSpans() {
    const legendEl = wrap.querySelector('.u-legend');
    if (!legendEl) return;
    const labelDivs = legendEl.querySelectorAll('.u-label');
    const valSpans = [];
    const legendRows = [];
    labelDivs.forEach((div, idx) => {
      if (idx === 0) return;
      const span = document.createElement('span');
      span.className = 'u-val';
      span.style.marginLeft = '6px';
      span.style.fontSize = '11px';
      span.style.opacity = '0.8';
      div.appendChild(span);
      valSpans.push(span);
      // Hide uPlot's native .u-value column
      const th = div.closest('th, tr');
      const row = div.closest('.u-series') || th;
      legendRows[idx] = row;
      const uValCell = th ? th.querySelector('td.u-value') : null;
      if (uValCell) uValCell.style.setProperty('display', 'none', 'important');

      // Legend click toggles series visibility with visual feedback (like uPlot demo)
      const marker = th ? th.querySelector('.u-marker') : null;
      div.style.cursor = 'pointer';
      div.onclick = (e) => {
        e.stopPropagation();
        const wasHidden = !u.series[idx].show;
        u.setSeries(idx, { show: wasHidden }, true);
        if (wasHidden) {
          if (marker) marker.style.opacity = '1';
          div.style.opacity = '1';
        } else {
          if (marker) marker.style.opacity = '0.35';
          div.style.opacity = '0.35';
        }
        groupToggles.forEach(({ checkbox, indices }) => {
          const visibleCount = indices.filter(seriesIdx => u.series[seriesIdx].show).length;
          checkbox.checked = visibleCount === indices.length;
          checkbox.indeterminate = visibleCount > 0 && visibleCount < indices.length;
        });
        if (u.__syncLegendState) u.__syncLegendState();
        if (u.__updateLegendValues) u.__updateLegendValues();
      };
    });
    u.__syncLegendState = function() {
      let hiddenCount = 0;
      for (let si = 1; si < u.series.length; si++) {
        const visible = !!u.series[si].show;
        if (!visible) hiddenCount++;
        const row = legendRows[si];
        if (row) row.style.setProperty('display', visible ? '' : 'none', 'important');
      }
      showHiddenButton.style.display = hiddenCount ? '' : 'none';
      showHiddenButton.textContent = hiddenCount ? `Show hidden series (${hiddenCount})` : 'Show hidden series';
      groupToggles.forEach(({ checkbox, indices }) => {
        const visibleCount = indices.filter(seriesIdx => u.series[seriesIdx].show).length;
        checkbox.checked = visibleCount === indices.length;
        checkbox.indeterminate = visibleCount > 0 && visibleCount < indices.length;
      });
    };
    u.__syncLegendState();
    legendEl.querySelectorAll('td.u-value').forEach(v => v.style.setProperty('display', 'none', 'important'));
    u.__valSpans = valSpans;

    // Time span appended to the time column header (first th in legend), not far right
    const timeSpan = document.createElement('span');
    timeSpan.style.marginLeft = '6px';
    timeSpan.style.fontSize = '11px';
    timeSpan.style.opacity = '0.7';
    timeSpan.textContent = '--';
    const firstTh = legendEl.querySelector('tr:first-child th:first-child');
    if (firstTh) {
      firstTh.appendChild(timeSpan);
    } else {
      legendEl.appendChild(timeSpan);
    }
    u.__timeSpan = timeSpan;

    function updateLegendValues() {
      if (!u._data || !u._data[0] || u._data[0].length === 0) return;
      for (let si = 1; si < u.series.length; si++) {
        const span = valSpans[si - 1];
        if (!span) continue;
        let v = null;
        const d = u._data[si];
        for (let i = d.length - 1; i >= 0; i--) {
          if (d[i] != null) { v = d[i]; break; }
        }
        if (v == null) { span.textContent = '--'; continue; }
        span.textContent = isBytes ? formatBytes(v) : v.toFixed(1);
      }
      // Show latest timestamp
      const ts = u._data[0] && u._data[0][u._data[0].length - 1];
      if (u.__timeSpan && ts != null) {
        try { u.__timeSpan.textContent = new Date(ts).toLocaleTimeString(); } catch(e) {}
      }
    }
    u.__updateLegendValues = updateLegendValues;
    updateLegendValues();

    // Read the active point from uPlot's cursor state; uPlot owns pointer tracking.
    updateHoveredLegendValues = function(idx) {
      try {
          if (!u._data || !u._data[0]) return;
          if (idx == null || idx < 0 || idx >= u._data[0].length) {
            updateLegendValues();
            return;
          }
          for (let si = 1; si < u.series.length; si++) {
            const span = u.__valSpans && u.__valSpans[si - 1];
            if (!span) continue;
            let v = u._data[si] && u._data[si][idx];
            if (v == null) { span.textContent = '--'; continue; }
            span.textContent = isBytes ? formatBytes(v) : v.toFixed(1);
          }
          // Update legend time to hovered timestamp
          const ts = u._data[0] && u._data[0][idx];
          if (u.__timeSpan && ts != null) {
            try { u.__timeSpan.textContent = new Date(ts).toLocaleTimeString(); } catch(e) {}
          }
      } catch(e) {
          window.__js_errors = window.__js_errors || [];
          window.__js_errors.push({msg: 'hover legend update error: ' + e.message, url: location.href, line: 305, col: 0});
      }
    };

  })();

  chartInstances.push({u, wrap, tabId});
  chartRefs.push({ u, cname, metric: metricName, socket, port, path, seriesStrokes, cols, labels, source, seriesSigs, tabId });
}

let chartRefs = []; // {u, cname, metric, socket, port, path} for periodic refresh
let uplogs = []; // uPlot instances for refresh
let refreshingCharts = false; // prevent overlapping refresh cycles

// Refresh chart data with streaming accumulation — only when metrics tab is active
// Appends new points to existing columns (uPlot stream-data / increasing-length pattern)
// x-scale auto-expands as new data arrives, so points never disappear off-range
const MAX_STREAM_POINTS = 500;

async function refreshCharts() {
  if (activeTabId === null) return;
  if (refreshingCharts) return;
  refreshingCharts = true;
  const metricsResponses = new Map();
  try {
    for (const ref of chartRefs) {
    try {
      if (ref.tabId !== activeTabId) continue;
      let samples;
      if (ref.source === 'proxy') {
        const key = [ref.socket, ref.cname, ref.port, ref.path].join('|');
        if (!metricsResponses.has(key)) {
          const url = '/proxy/socket/' + encodeURIComponent(ref.socket) + '/' + encodeURIComponent(ref.cname) + '/' + ref.port + ref.path;
          metricsResponses.set(key, fetch(url).then(async r => {
            if (!r.ok) return null;
            return parsePrometheusText(await r.text());
          }));
        }
        const parsed = await metricsResponses.get(key);
        if (!parsed) continue;
        samples = parsed.metrics[ref.metric];
        // The portal appends aggregate resource metrics to proxied /metrics
        // responses. Keep refresh samples scoped to this chart's container.
        if (['cpu_usage_percent', 'memory_usage_bytes', 'network_receive_bytes_total',
             'network_transmit_bytes_total', 'container_uptime_seconds'].includes(ref.metric)) {
          samples = (samples || []).filter(s =>
            s.labels.container === ref.cname && s.labels.socket === ref.socket
          );
        }
      }
      if (!samples || !samples.length) continue;

      const seriesMap = new Map();
      samples.forEach(s => {
        const sig = JSON.stringify(s.labels);
        if (!seriesMap.has(sig)) seriesMap.set(sig, {labels: s.labels, points: []});
        seriesMap.get(sig).points.push([s.timestamp, s.value]);
      });

      let latestTs = 0;
      seriesMap.forEach(s => {
        if (s.points.length > 0) {
          const last = s.points[s.points.length - 1];
          if (last[0] > latestTs) latestTs = last[0];
        }
      });
      if (latestTs === 0) continue;

      ref.cols[0].push(latestTs);
      ref.seriesSigs.forEach((sig, colIdx) => {
        const dataCol = ref.cols[colIdx + 1];
        const series = seriesMap.get(sig);
        let val = null;
        if (series) {
          const pts = series.points;
          for (let i = pts.length - 1; i >= 0; i--) {
            if (pts[i][0] <= latestTs) { val = pts[i][1]; break; }
          }
        }
        if (val === null && dataCol.length > 0) {
          val = dataCol[dataCol.length - 1];
        }
        dataCol.push(val);
      });

      if (ref.cols[0].length > 500) {
        ref.cols.forEach(c => c.shift());
      }

      const hiddenIdx = [];
      for (let si = 1; si < ref.u.series.length; si++) {
        if (!ref.u.series[si].show) hiddenIdx.push(si);
      }

      // Validate all cols have same length before setData (mismatched lengths cause firstChild is null)
      const colLen = ref.cols[0] ? ref.cols[0].length : 0;
      let colsValid = true;
      for (let ci = 1; ci < ref.cols.length; ci++) {
        if (ref.cols[ci].length !== colLen) { colsValid = false; break; }
      }
      if (!colsValid) {
        window.__cupl = window.__cupl || [];
        window.__cupl.push('cols-mismatch: ' + ref.metric);
        continue;
      }
      try {
        ref.u.setData(ref.cols, true);
      } catch(e) {
        window.__cupl = window.__cupl || [];
        window.__cupl.push('setdata-error: ' + ref.metric + ' ' + e.message);
        window.__js_errors = window.__js_errors || [];
        window.__js_errors.push({msg: 'setData error: ' + e.message, url: location.href, line: 385, col: 0});
      }

      if (ref.u.__updateLegendValues) {
        ref.u.__updateLegendValues();
      }

      // Hide uPlot's native .u-value column after setData
      const legendEl = ref.wrap.querySelector('.u-legend');
      if (legendEl) legendEl.querySelectorAll('td.u-value').forEach(v => v.style.setProperty('display', 'none', 'important'));

      hiddenIdx.forEach(si => {
        if (si < ref.u.series.length) {
          ref.u.setSeries(si, { show: false }, true);
        }
      });
      if (ref.u.__syncLegendState) ref.u.__syncLegendState();
    } catch (e) { }
    }
  } finally {
    refreshingCharts = false;
  }
}
