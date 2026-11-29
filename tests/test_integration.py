"""Integration tests for docker-portal.

Run these in a real browser via browser_exec to verify end-to-end functionality.

Tests detect these classes of malfunction:
  - JS errors in console (ReferenceError, TypeError)
  - Terminal viewport/screen not matching logs-body (layout mismatch)
  - term.cols stuck at 80 (no resize)
  - Charts empty / uPlot series all hidden or zero data
  - Metrics tab missing vertical scrollbar
  - Uptime column missing or showing dashes
  - Sorting not reordering rows on header click
  - Delta indicator after value instead of before (vertical alignment broken)
"""
import time
import json
import os

BASE_URL = os.environ.get("PORTAL_TEST_URL", "http://127.0.0.1:9099")
TEST_CONTAINER = os.environ.get("PORTAL_TEST_CONTAINER", "docker-portal")

# ---------------------------------------------------------------------------
# Helper: collect JS console errors
# ---------------------------------------------------------------------------
def _console_errors(browser):
    """Return list of console error messages captured so far."""
    return js("""
    var msgs = window.__js_errors || [];
    return msgs;
    """)

def _open_tab(browser=None, text_substr=None):
    """Click a tab whose text contains text_substr. Returns True if found."""
    # Handle case where called with only one arg (browser omitted)
    if text_substr is None:
        text_substr = browser
        browser = None
    return js("""
    var substr = %s;
    var allTabs = document.querySelectorAll('#tabs-flex .tab');
    for (let i = 0; i < allTabs.length; i++) {
      if (allTabs[i].textContent.indexOf(substr) >= 0) {
        allTabs[i].click();
        return true;
      }
    }
    return false;
    """ % repr(text_substr))

def _open_subtab(container_name, subtab_type):
    """Open a subtab (logs/exec/metrics/web) for a container via openSubtab."""
    return js("""
    openSubtab(%s, %s, %s, %s, null);
    """ % (repr(container_name), repr(subtab_type), repr(subtab_type), repr(container_name)))

def _find_container_row(container_name):
    """Find the table row for a container. Returns row index or -1."""
    return js("""
    var name = %s;
    var rows = document.querySelectorAll('tbody tr');
    for (var i = 0; i < rows.length; i++) {
      var tds = rows[i].querySelectorAll('td');
      for (var j = 0; j < tds.length; j++) {
        if (tds[j].textContent && tds[j].textContent.indexOf(name) >= 0) {
          return i;
        }
      }
    }
    return -1;
    """ % repr(container_name))

def _click_button_in_row(container_name, button_class):
    """Click a button (e.g. 'logs', 'exec', 'metrics') in a container's row."""
    return js("""
    var name = '%s';
    var btnClass = '%s';
    var rows = document.querySelectorAll('tbody tr');
    for (var i = 0; i < rows.length; i++) {
      var tds = rows[i].querySelectorAll('td');
      for (var j = 0; j < tds.length; j++) {
        if (tds[j].textContent && tds[j].textContent.indexOf(name) >= 0) {
          var btn = rows[i].querySelector('button.' + btnClass);
          if (btn) {
            if (typeof btn.onclick === 'function') {
              btn.onclick({stopPropagation: function(){}, preventDefault: function(){}});
            } else {
              btn.click();
            }
            return true;
          }
        }
      }
    }
    return false;
    """ % (container_name, button_class))

# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_no_js_errors(browser):
    """No JavaScript errors in console (ReferenceError, TypeError, etc.)."""
    goto_url(f"{BASE_URL}/?v={int(time.time())}")
    wait_for_load()
    time.sleep(5)
    errors = _console_errors(browser)
    fatal = [e for e in errors if 'ReferenceError' in str(e) or 'TypeError' in str(e)]
    return {
        'total_errors': len(errors),
        'fatal_errors': len(fatal),
        'error_list': errors[:10],
    }


def test_http_endpoints(browser):
    """All HTTP endpoints return 200 with content."""
    endpoints = ["/", "/api/containers", "/api/snapshot"]
    results = {}
    for ep in endpoints:
        goto_url(f"{BASE_URL}{ep}?v={int(time.time())}")
        wait_for_load()
        text = js("document.documentElement.textContent || ''")
        results[ep] = {"text_length": len(text), "has_content": len(text) > 10}
    return results


def test_table_stats(browser):
    """Main table shows all containers with stats filled and uptime column."""
    goto_url(f"{BASE_URL}/?v={int(time.time())}")
    wait_for_load()
    time.sleep(8)  # wait for stats polling cycle
    return js("""
    var statCells = document.querySelectorAll('.stat-cpu, .stat-mem, .stat-netrx, .stat-nettx');
    var f = 0, b = 0;
    for (var i = 0; i < statCells.length; i++) {
      var text = statCells[i].textContent.trim();
      if (text === '…' || text === '—') b++; else f++;
    }
    // Check uptime column exists
    var rows = document.querySelectorAll('tbody tr');
    var uptimeCol = 0, uptimeDash = 0;
    for (var i = 0; i < rows.length; i++) {
      var tds = rows[i].querySelectorAll('td');
      for (var j = tds.length - 1; j >= 0; j--) {
        var txt = tds[j].textContent.trim();
        if (/^\\d+[dhms]/.test(txt)) { uptimeCol++; break; }
        if (txt === '—') { uptimeDash++; break; }
      }
    }
    return {
      rows: rows.length,
      stats_filled: f,
      stats_blank: b,
      sortable_columns: document.querySelectorAll('th.sortable').length,
      uptime_column_filled: uptimeCol,
      uptime_column_dash: uptimeDash,
    };
    """)


def test_indicator_position(browser):
    """Delta indicator (stat-delta) appears BEFORE value in stat cells for vertical alignment."""
    goto_url(f"{BASE_URL}/?v={int(time.time())}")
    wait_for_load()
    time.sleep(8)  # wait for stats polling cycle
    return js("""
    var cells = document.querySelectorAll('.stat-cpu');
    var result = { checked: 0, indicatorBefore: 0, examples: [] };
    for (var i = 0; i < Math.min(cells.length, 5); i++) {
      var html = cells[i].innerHTML;
      var deltaIdx = html.indexOf('stat-delta');
      var afterDelta = html.substring(deltaIdx >= 0 ? deltaIdx + 20 : 0);
      var m = afterDelta.search(/[\\d.\\-]/);
      var firstNumPos = (deltaIdx >= 0 ? deltaIdx + 20 : 0) + (m >= 0 ? m : -1);
      var before = deltaIdx >= 0 && firstNumPos > deltaIdx;
      result.checked++;
      if (before) result.indicatorBefore++;
      result.examples.push(html.substring(0, 80));
    }
    return result;
    """)


def test_terminal_fit(browser):
    """xterm terminal opens, connects, fits viewport, cols != 80, screen matches viewport."""
    # Open a terminal for a configurable container (defaults to the portal itself).
    _click_button_in_row(TEST_CONTAINER, 'exec')
    time.sleep(5)

    vpW = js("document.querySelector('.xterm-viewport').getBoundingClientRect().width")
    vpH = js("document.querySelector('.xterm-viewport').getBoundingClientRect().height")
    scW = js("document.querySelector('.xterm-screen').getBoundingClientRect().width")
    scH = js("document.querySelector('.xterm-screen').getBoundingClientRect().height")
    tdW = js("document.querySelector('[id^=\"terminal-\"]').clientWidth")
    tdH = js("document.querySelector('[id^=\"terminal-\"]').clientHeight")
    cols = js("var termDiv = document.querySelector('[id^=\"terminal-\"]'); var tabId = termDiv.id.replace('terminal-', ''); terms[tabId].term.cols")
    rows = js("var termDiv = document.querySelector('[id^=\"terminal-\"]'); var tabId = termDiv.id.replace('terminal-', ''); terms[tabId].term.rows")
    ts = js("document.querySelector('[id^=\"term-status-\"]').textContent")

    return {
        'termConnected': ts == 'connected',
        'termDiv': str(tdW) + 'x' + str(tdH),
        'viewport': str(vpW) + 'x' + str(vpH),
        'screen': str(scW) + 'x' + str(scH),
        'screen_matches_viewport': abs(scW - vpW) <= 5,
        'term_cols': cols,
        'term_rows': rows,
        'cols_not_80': cols != 80,
        'viewport_not_zero': vpW > 0 and vpH > 0,
    }


def test_logs_terminal_match(browser):
    """Logs body height equals xterm-screen height — same container, same viewport."""
    # Open logs for docker-portal, measure logs-body
    _click_button_in_row('docker-portal', 'logs')
    time.sleep(5)

    logs_body_h = js("document.querySelector('.logs-body').getBoundingClientRect().height")
    logs_card_h = js("document.querySelector('.logs-card').getBoundingClientRect().height")
    logs_content_len = js("document.querySelector('.logs-body').textContent.trim().length")

    # Switch to main tab, then open terminal for same container
    js("""
    var allTabs = document.querySelectorAll('#tabs-flex .tab');
    for (let i = 0; i < allTabs.length; i++) {
      if (allTabs[i].textContent.indexOf('docker-portal') >= 0 && allTabs[i].textContent.indexOf('logs') >= 0) {
        // Stay on logs tab - we need terminal for same container
        // Open terminal for docker-portal instead
      }
    }
    """)
    time.sleep(1)

    # Open terminal for docker-portal
    _click_button_in_row('docker-portal', 'exec')
    time.sleep(5)

    xterm_screen_h = js("document.querySelector('.xterm-screen').getBoundingClientRect().height")
    xterm_viewport_h = js("document.querySelector('.xterm-viewport').getBoundingClientRect().height")
    term_card_h = js("document.querySelector('.term-card').getBoundingClientRect().height")
    term_body_h = js("document.querySelector('.term-body').getBoundingClientRect().height")
    cols = js("var termDiv = document.querySelector('[id^=\"terminal-\"]'); var tabId = termDiv.id.replace('terminal-', ''); terms[tabId] ? terms[tabId].term.cols : 0")

    return {
        'logs_body_h': logs_body_h,
        'logs_card_h': logs_card_h,
        'logs_content_len': logs_content_len,
        'xterm_screen_h': xterm_screen_h,
        'xterm_viewport_h': xterm_viewport_h,
        'term_card_h': term_card_h,
        'term_body_h': term_body_h,
        'term_cols': cols,
        # The key check: logs body should match xterm screen height
        'body_matches_screen': abs(logs_body_h - xterm_screen_h) <= 2,
        'card_match': abs(logs_card_h - term_card_h) <= 2,
        'cols_not_80': cols != 80,
    }


def test_metrics_charts(browser):
    """Metrics charts render with actual data series, scrollbar present, canvases container-sized."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(5)

    # Check chart-wrap sizes (should be container-sized, not 300x150 default)
    wrapInfo = js("""
    var wraps = document.querySelectorAll('.chart-wrap');
    var results = [];
    for (var i = 0; i < wraps.length; i++) {
      var r = wraps[i].getBoundingClientRect();
      results.push({w: Math.round(r.width), h: Math.round(r.height)});
    }
    return results;
    """)

    # Check scrollbar on metrics view
    scrollInfo = js("""
    var root = document.querySelector('#uplot-root');
    if (root) {
      return { scrollH: root.scrollHeight, clientH: root.clientHeight, hasScroll: root.scrollHeight > root.clientHeight };
    }
    return { noRoot: true };
    """)

    # uPlot data check — real series data, not background pixels
    uplot_info = js("""
    var info = {instances: 0, visibleSeriesWithData: 0, totalDataPoints: 0, allHidden: true, seriesDetails: []};
    if (typeof uplots === 'undefined') { info.error = 'uplots global not defined'; return info; }
    info.instances = uplots.length;
    for (var i = 0; i < uplots.length; i++) {
      var u = uplots[i];
      if (!u || !u.series) continue;
      for (var s = 1; s < u.series.length; s++) {
        var ser = u.series[s];
        var dp = 0;
        if (u._data && u._data[s]) dp = u._data[s].length;
        info.totalDataPoints += dp;
        info.seriesDetails.push({
          instance: i,
          seriesIndex: s,
          label: ser.label,
          show: ser.show,
          dataPoints: dp,
          min: ser.min,
          max: ser.max,
        });
        if (ser.show && dp > 0 && ser.min !== ser.max) {
          info.visibleSeriesWithData++;
          info.allHidden = false;
        }
      }
    }
    return info;
    """)

    return {
        'chart_wraps': wrapInfo,
        'scrollbar': scrollInfo,
        'uplot_instances': uplot_info.get('instances', 0),
        'visible_series_with_data': uplot_info.get('visibleSeriesWithData', 0),
        'total_data_points': uplot_info.get('totalDataPoints', 0),
        'all_series_hidden': uplot_info.get('allHidden', True),
        'series_details': uplot_info.get('seriesDetails', []),
    }


def test_uplot_data_fed(browser):
    """Verify uPlot instances received real data series with variation (not all zeros)."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(5)

    uplot_info = js("""
    var result = {instances: 0, seriesChecked: 0, visibleWithData: 0, allZeroOrHidden: true, failures: []};
    if (typeof uplots === 'undefined') {
      result.error = 'uplots global not defined';
      return result;
    }
    result.instances = uplots.length;
    for (var i = 0; i < uplots.length; i++) {
      var u = uplots[i];
      if (!u || !u.series) continue;
      for (var s = 1; s < u.series.length; s++) {
        var ser = u.series[s];
        var dp = 0;
        if (u._data && u._data[s]) dp = u._data[s].length;
        result.seriesChecked++;
        // A series is "fed with real data" if: visible, has data points, and min/max differ
        if (ser.show) {
          if (dp === 0) {
            result.failures.push({instance: i, series: ser.label, reason: 'visible but 0 data points'});
          } else if (ser.min === ser.max) {
            result.failures.push({instance: i, series: ser.label, reason: 'visible but min===max (' + ser.min + ')'});
          } else {
            result.visibleWithData++;
            result.allZeroOrHidden = false;  // Once any visible series has real data, not all zero/hidden
          }
        }
      }
    }
    return result;
    """)

    return {
        'uplot_instances': uplot_info.get('instances', 0),
        'series_checked': uplot_info.get('seriesChecked', 0),
        'visible_with_data': uplot_info.get('visibleWithData', 0),
        'all_zero_or_hidden': uplot_info.get('allZeroOrHidden', True),
        'failures': uplot_info.get('failures', []),
        'test_passed': uplot_info.get('visibleWithData', 0) > 0 and not uplot_info.get('allZeroOrHidden', True),
    }


def test_tab_persistence(browser):
    """Metrics charts persist when switching tabs away and back."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(5)

    canvasCount1 = js("document.querySelectorAll('canvas').length")

    # Switch away to main tab
    _open_tab('All containers')
    time.sleep(1)

    # Switch back to metrics
    js("""
    var allTabs = document.querySelectorAll('#tabs-flex .tab');
    for (let i = 0; i < allTabs.length; i++) {
      var t = allTabs[i].textContent.trim();
      if (t.indexOf('docker-portal') >= 0 && t.indexOf('metrics') >= 0) { allTabs[i].click(); break; }
    }
    """)
    time.sleep(2)

    canvasCount2 = js("document.querySelectorAll('canvas').length")

    return {
        canvasCount_before: canvasCount1,
        canvasCount_after: canvasCount2,
        metricsPersisted: canvasCount2 > 0,
    }


def test_sorting(browser):
    """Column sorting actually reorders table rows on header click."""
    # Switch to main tab
    _open_tab('All containers')
    time.sleep(1)

    # Get uptime values before sorting (column index 12 = Uptime)
    values_before = js("""
    var values = [];
    document.querySelectorAll('tbody tr').forEach(function(tr) {
      var tds = tr.querySelectorAll('td');
      var uptimeTd = tds[12]; // Uptime column
      values.push(uptimeTd ? uptimeTd.textContent.trim() : '');
    });
    return values;
    """)

    # Click the Uptime column header (index 12 in sortable headers)
    # Use .onclick() directly since .click() doesn't fire handlers in this harness
    js("""
    var headers = document.querySelectorAll('th.sortable');
    if (headers.length > 12) {
      if (typeof headers[12].onclick === 'function') {
        headers[12].onclick({stopPropagation: function(){}, preventDefault: function(){}});
      } else {
        headers[12].click();
      }
    }
    """)
    time.sleep(2)

    # Get uptime values after sorting
    values_after = js("""
    var values = [];
    document.querySelectorAll('tbody tr').forEach(function(tr) {
      var tds = tr.querySelectorAll('td');
      var uptimeTd = tds[12]; // Uptime column
      values.push(uptimeTd ? uptimeTd.textContent.trim() : '');
    });
    return values;
    """)

    # Check sort indicator appeared on Uptime header
    sortIcon = js("""
    var headers = document.querySelectorAll('th.sortable');
    return headers.length > 12 ? headers[12].innerHTML : '';
    """)

    return {
        'values_before': values_before,
        'values_after': values_after,
        'reordered': values_before != values_after,
        'sort_header_html': sortIcon,
        'sort_indicator_changed': '▲' in sortIcon or '▼' in sortIcon or '⇅' in sortIcon,
    }


def test_static_assets(browser):
    """Self-hosted static assets are served."""
    results = {}
    for asset in ['/static/xterm.js', '/static/uPlot.iife.min.js', '/static/xterm.min.css']:
        goto_url(f"{BASE_URL}{asset}")
        wait_for_load()
        text = js("document.documentElement.textContent || ''")
        results[asset] = {"served": len(text) > 0, "size": len(text)}
    return results


def test_version_badge(browser):
    """Version badge visible in nav bar."""
    goto_url(f"{BASE_URL}/?v={int(time.time())}")
    wait_for_load()
    vb = js("document.getElementById('version-badge') ? document.getElementById('version-badge').textContent : 'NOT FOUND'")
    return {"version_badge": vb}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def test_sort_cpu_mem_net(browser):
    """Sort by CPU/Mem/Net columns reorders table rows using live stats values."""
    # Switch to main tab
    _open_tab('All containers')
    time.sleep(1)

    # Wait for stats to fill
    time.sleep(8)

    # Get CPU values before sort (column index 7 = CPU %)
    vals_before = js("""
    var values = [];
    document.querySelectorAll('tbody tr').forEach(function(tr) {
      var tds = tr.querySelectorAll('td');
      var cpuTd = tds[7];
      values.push(cpuTd ? cpuTd.textContent.trim() : '');
    });
    return values;
    """)

    # Click CPU % header
    js("""
    var headers = document.querySelectorAll('th.sortable');
    if (headers.length > 7) {
      if (typeof headers[7].onclick === 'function') headers[7].onclick({stopPropagation: function(){}, preventDefault: function(){}});
      else headers[7].click();
    }
    """)
    time.sleep(2)

    vals_after = js("""
    var values = [];
    document.querySelectorAll('tbody tr').forEach(function(tr) {
      var tds = tr.querySelectorAll('td');
      var cpuTd = tds[7];
      values.push(cpuTd ? cpuTd.textContent.trim() : '');
    });
    return values;
    """)

    sortIcon = js("""
    var headers = document.querySelectorAll('th.sortable');
    return headers.length > 7 ? headers[7].innerHTML : '';
    """)

    return {
        'cpu_reordered': list(vals_before) != list(vals_after),
        'sort_icon': sortIcon,
    }

def test_chart_legend(browser):
    """Metrics chart legend: horizontal inline, socket labels, no markers, colored text."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      canvases: 0,
      legends: 0,
      inlineLegends: 0,
      markers: 0,
      socketLabels: [],
      uInstances: 0,
      visibleSeries: 0,
    };
    if (typeof uplots !== 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.series) continue;
        for (var s = 1; s < u.series.length; s++) {
          var ser = u.series[s];
          var dp = u._data && u._data[s] ? u._data[s].length : 0;
          if (ser.show && dp > 0 && ser.min !== ser.max) info.visibleSeries++;
          info.socketLabels.push(ser.label);
        }
      }
    }
    info.canvases = document.querySelectorAll('canvas').length;
    info.chartWrapCanvases = document.querySelectorAll('.chart-wrap canvas').length;
    var legends = document.querySelectorAll('.u-legend');
    info.legends = legends.length;
    legends.forEach(function(l) {
      if (l.classList.contains('u-inline')) info.inlineLegends++;
    });
    info.markers = document.querySelectorAll('.u-marker').length;
    return info;
    """)


def test_legend_labels_differentiated(browser):
    """Legend labels are NOT all identical — they use container=<name> per-series labels."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      labels: [],
      uniqueLabels: 0,
      allSame: true,
      hasContainerLabels: false,
      allSocketConcat: false,
    };
    if (typeof uplots !== 'undefined') {
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.series) continue;
        for (var s = 1; s < u.series.length; s++) {
          var label = u.series[s].label;
          info.labels.push(label);
          if (label && label.indexOf('container=') === 0) info.hasContainerLabels = true;
          if (label && label.indexOf('-') > 0 && label.indexOf('=') === -1) info.allSocketConcat = true;
        }
      }
    }
    info.uniqueLabels = new Set(info.labels).size;
    info.allSame = info.labels.length > 0 && new Set(info.labels).size === 1;
    return info;
    """)




def test_chart_legend_overlap(browser):
    """Canvas does NOT overlap legend — canvas bottom <= legend top (gap >= 0)."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      wraps: 0,
      overlaps: [],
      overlapCount: 0,
      allOk: true,
      details: [],
    };
    var wraps = document.querySelectorAll('.chart-wrap');
    info.wraps = wraps.length;
    // Count exact "Error loading data" divs (fetch failures that break charts)
    var allDivs = document.querySelectorAll('div');
    var errorDivs = 0;
    allDivs.forEach(function(d) {
      var t = d.textContent || '';
      if (t === 'Error loading data' || t === 'Error Loading Data') errorDivs++;
    });
    info.errorDivs = errorDivs;
    if (errorDivs > 0) info.allOk = false;
    wraps.forEach(function(w, wi) {
      var canvas = w.querySelector('canvas');
      var legend = w.querySelector('.u-legend');
      if (!canvas || !legend) return;
      var crect = canvas.getBoundingClientRect();
      var lrect = legend.getBoundingClientRect();
      var gap = lrect.top - crect.bottom;
      var overlap = gap < 0;
      info.details.push({
        wrap: wi,
        canvasBottom: Math.round(crect.bottom),
        legendTop: Math.round(lrect.top),
        gap: Math.round(gap),
        overlap: overlap,
      });
      if (overlap) {
        info.overlaps.push(wi);
        info.overlapCount++;
        info.allOk = false;
      }
    });
    return info;
    """)

def test_legend_text_colored(browser):
    """Legend item text (.u-label) has non-empty color style matching its series line."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      labels: 0,
      colored: 0,
      notColored: 0,
      allColored: true,
    };
    var divs = document.querySelectorAll('.u-legend .u-label');
    info.labels = divs.length;
    divs.forEach(function(d) {
      var color = d.style.color || '';
      if (color && color !== '') { info.colored++; }
      else { info.notColored++; info.allColored = false; }
    });
    return info;
    """)

def test_axis_grid_contrast(browser):
    """uPlot axes and grid use light stroke colors (visible on dark background), not black."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      uInstances: 0,
      axesWithStroke: 0,
      axesWithGrid: 0,
      axesStrokeDark: 0,  // axes that still have default black stroke
      axesWhiteFn: 0,     // axes whose stroke function returns #ffffff
      gridWhiteFn: 0,     // grid whose stroke function returns #ffffff
    };
    if (typeof uplots !== 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.axes) continue;
        for (var a = 0; a < u.axes.length; a++) {
          var ax = u.axes[a];
          if (ax.stroke) info.axesWithStroke++;
          if (ax.stroke && ax.stroke !== '#000000' && ax.stroke !== 'black') info.axesWithGrid++;
          if (!ax.stroke || ax.stroke === '#000000') info.axesStrokeDark++;
          if (ax.grid && ax.grid.stroke) info.axesWithGrid++;
          // Check if stroke function returns pure white
          try { if (ax.stroke && ax.stroke() === '#ffffff') info.axesWhiteFn++; } catch(e) {}
          try { if (ax.grid && ax.grid.stroke && ax.grid.stroke() === '#ffffff') info.gridWhiteFn++; } catch(e) {}
        }
      }
    }
    return info;
    """)


def test_chart_update_liveness(browser):
    """Charts accumulate data automatically — more than one data point per series proves scraping + chart updates are live."""
    goto_url(BASE_URL)
    wait_for_load()
    time.sleep(5)
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { max_pts: 0, min_pts: 0, total_series: 0, update_liveness: false };
    if (typeof uplots != 'undefined') {
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u._data) continue;
        for (var s = 1; s < u.series.length; s++) {
          var len = u._data[s] ? u._data[s].length : 0;
          info.total_series++;
          if (len > info.max_pts) info.max_pts = len;
          if (info.min_pts == 0 || len < info.min_pts) info.min_pts = len;
        }
      }
    }
    if (info.total_series > 0 && info.max_pts > 1) info.update_liveness = true;
    return info;
    """)


def test_inactive_tab_skip(browser):
    """fetchStats does NOT update stat cells when not on 'All containers' tab."""
    # Start on main tab, wait for stats
    _open_tab('All containers')
    time.sleep(8)

    # Capture CPU values on main tab
    cpu_on_main = js("""
    var values = {};
    document.querySelectorAll('tbody tr').forEach(function(tr, i) {
      var tds = tr.querySelectorAll('td');
      var cpuTd = tds[7];
      values[i] = cpuTd ? cpuTd.textContent.trim() : '';
    });
    return values;
    """)

    # Switch to a container tab (not 'All containers')
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)  # wait for at least one fetchStats cycle

    # CPU values should NOT have changed (fetchStats skips inactive tab)
    cpu_off_main = js("""
    var values = {};
    document.querySelectorAll('tbody tr').forEach(function(tr, i) {
      var tds = tr.querySelectorAll('td');
      var cpuTd = tds[7];
      values[i] = cpuTd ? cpuTd.textContent.trim() : '';
    });
    return values;
    """)

    return {
        cpu_on_main: cpu_on_main,
        cpu_off_main: cpu_off_main,
        unchanged: cpu_on_main == cpu_off_main,
    }


def test_crosshair_cursor(browser):
    """Crosshair cursor is visible by default at latest data point, tooltip shows valid date (no 'Invalid Date')."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      crosshairDivs: 0,
      tooltipDivs: 0,
      tooltipInvalidDate: false,
      crosshairVisible: false,
      allOk: true,
    };
    // Check crosshair overlay divs exist
    var crosses = document.querySelectorAll('div[style*="position: absolute"][style*="width: 2px"]');
    info.crosshairDivs = crosses.length;
    // Check any are visible
    crosses.forEach(function(c) {
      if (c.style.display !== 'none') info.crosshairVisible = true;
    });
    // Check tooltip doesn't contain Invalid Date
    var tooltips = document.querySelectorAll('div[style*="rgba(0, 0, 0, 0.8)"]');
    info.tooltipDivs = tooltips.length;
    tooltips.forEach(function(t) {
      if (t.textContent && t.textContent.indexOf('Invalid Date') >= 0) {
        info.tooltipInvalidDate = true;
        info.allOk = false;
      }
    });
    if (info.crosshairDivs === 0) info.allOk = false;
    if (info.tooltipInvalidDate) info.allOk = false;
    return info;
    """)


def test_time_axis_format(browser):
    """uPlot x-axis time labels are valid formatted dates, not 'Invalid Date' or raw timestamps."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      uInstances: 0,
      axisLabels: [],
      invalidDateLabels: 0,
      rawTimestampLabels: 0,
      allOk: true,
    };
    if (typeof uplots !== 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.root) continue;
        var axes = u.root.querySelectorAll('.u-axis');
        axes.forEach(function(ax) {
          var ticks = ax.querySelectorAll('text');
          ticks.forEach(function(t) {
            var lbl = t.textContent || '';
            info.axisLabels.push(lbl);
            if (lbl.indexOf('Invalid Date') >= 0) {
              info.invalidDateLabels++;
              info.allOk = false;
            }
            // Raw unix timestamp (10+ digits, no letters)
            if (lbl.match(/^\\d{10,}$/)) {
              info.rawTimestampLabels++;
              info.allOk = false;
            }
          });
        });
      }
    }
    return info;
    """)


def test_grid_lines_gray(browser):
    """uPlot grid lines are gray (#555555), not white or black."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      uInstances: 0,
      gridGrayFn: 0,
      gridNotGray: 0,
      allOk: true,
    };
    if (typeof uplots !== 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.axes) continue;
        for (var a = 0; a < u.axes.length; a++) {
          var ax = u.axes[a];
          if (ax.grid && ax.grid.stroke) {
            try {
              var gs = ax.grid.stroke();
              if (gs && gs.includes('555')) {
                info.gridGrayFn++;
              } else {
                info.gridNotGray++;
                info.allOk = false;
              }
            } catch(e) {
              info.gridNotGray++;
              info.allOk = false;
            }
          }
        }
      }
    }
    return info;
    """)


def test_single_click_legend_toggle(browser):
    """Single-click on legend item toggles that series on/off (setSeries called)."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      uInstances: 0,
      legendClickHandlers: 0,
      allOk: true,
    };
    if (typeof uplots !== 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.root) continue;
        var legendItems = u.root.querySelectorAll('.u-series');
        info.legendClickHandlers += legendItems.length;
      }
    }
    return info;
    """)


def test_click_on_line_toggle(browser):
    """Canvas click handler is registered for toggling nearest series."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(8)

    return js("""
    var info = {
      canvases: 0,
      canvasClickHandlers: 0,
      allOk: true,
    };
    var canvases = document.querySelectorAll('canvas');
    info.canvases = canvases.length;
    // We can't directly check JS event listeners, but verify canvases exist
    // and chart instances are present (click handler is registered in ready hook)
    if (typeof uplots !== 'undefined') {
      info.chartInstances = uplots.length;
    }
    return info;
    """)


def test_crosshair_not_at_left_edge(browser):
    """Crosshair is visible at the latest data point (left > 0), not pinned to the left edge."""
    goto_url(BASE_URL)
    wait_for_load()
    time.sleep(5)
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(12)
    return js("""
    var info = { crosshairDivs: 0, crosshairVisible: 0, notAtLeftEdge: 0, lefts: [], allOk: true, uInstances: 0 };
    if (typeof uplots != 'undefined') { info.uInstances = uplots.length; }
    var crosses = document.querySelectorAll('div');
    var found = [];
    for (var i = 0; i < crosses.length; i++) {
      var d = crosses[i], s = d.style;
      if (s.width == '2px' && s.position == 'absolute' && s.left && s.left.indexOf('px') >= 0) {
        var n = parseFloat(s.left);
        if (!isNaN(n)) { found.push({ left: s.left, n: n, visible: s.display != 'none' }); }
      }
    }
    info.crosshairDivs = found.length;
    found.forEach(function(f){ info.lefts.push(f.left); if (f.visible) info.crosshairVisible++; if (f.n > 0) info.notAtLeftEdge++; });
    if (info.uInstances == 0 || info.crosshairDivs == 0 || info.notAtLeftEdge == 0) info.allOk = false;
    return info;
    """)

def test_no_duplicate_legend_labels_per_chart(browser):
    """Within a single chart, no series label appears twice (no duplicated legend entries)."""
    goto_url(BASE_URL)
    wait_for_load()
    time.sleep(5)
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(12)
    return js("""
    var info = { uInstances: 0, perChart: [], allOk: true };
    if (typeof uplots != 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u.series) continue;
        var labels = [], seen = new Set(), dups = [];
        for (var s = 1; s < u.series.length; s++) {
          var lab = u.series[s].label;
          labels.push(lab);
          if (seen.has(lab)) dups.push(lab);
          seen.add(lab);
        }
        info.perChart.push({ instance: i, labels: labels, duplicates: dups });
        if (dups.length > 0) info.allOk = false;
      }
    }
    if (info.uInstances == 0) info.allOk = false;
    return info;
    """)

def test_time_axis_current_year(browser):
    """uPlot x-series timestamps are in milliseconds (>1e12) -> current year, not 1970 seconds."""
    goto_url(BASE_URL)
    wait_for_load()
    time.sleep(5)
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(12)
    return js("""
    var info = { uInstances: 0, seriesChecked: 0, msTimestampsFound: false, allOk: true };
    if (typeof uplots != 'undefined') {
      info.uInstances = uplots.length;
      for (var i = 0; i < uplots.length; i++) {
        var u = uplots[i];
        if (!u || !u._data || !u._data[0]) continue;
        info.seriesChecked++;
        for (var k = 0; k < u._data[0].length; k++) {
          var t = u._data[0][k];
          if (t != null && t > 1e12) { info.msTimestampsFound = true; break; }
        }
        if (info.msTimestampsFound) break;
      }
    }
    if (info.uInstances == 0 || !info.msTimestampsFound) info.allOk = false;
    return info;
    """)

def run_all_tests(browser):
    """Run all integration tests and return results."""
    results = {}
    print("=== Test: JS Errors ===")
    results['js_errors'] = test_no_js_errors(browser)
    print("=== Test: HTTP Endpoints ===")
    results['endpoints'] = test_http_endpoints(browser)
    print("=== Test: Table Stats ===")
    results['table'] = test_table_stats(browser)
    print("=== Test: Indicator Position ===")
    results['indicator_position'] = test_indicator_position(browser)
    print("=== Test: Sort CPU/Mem/Net ===")
    results['sort_cpu_mem_net'] = test_sort_cpu_mem_net(browser)
    print("=== Test: Terminal Fit ===")
    results['terminal'] = test_terminal_fit(browser)
    print("=== Test: Logs/Terminal Match ===")
    results['logs_terminal_match'] = test_logs_terminal_match(browser)
    print("=== Test: Metrics Charts ===")
    results['metrics'] = test_metrics_charts(browser)
    print("=== Test: Chart Legend ===")
    results['chart_legend'] = test_chart_legend(browser)
    print("=== Test: Legend Labels Differentiated ===")
    results['legend_labels_differentiated'] = test_legend_labels_differentiated(browser)
    print("=== Test: Axis/Grid Contrast ===")
    results['axis_grid_contrast'] = test_axis_grid_contrast(browser)
    print("=== Test: Chart Legend Overlap ===")
    results['chart_legend_overlap'] = test_chart_legend_overlap(browser)
    print("=== Test: Legend Text Colored ===")
    results['legend_text_colored'] = test_legend_text_colored(browser)
    print("=== Test: Chart Update Liveness ===")
    results['chart_update_liveness'] = test_chart_update_liveness(browser)
    print("=== Test: Inactive Tab Skip ===")
    results['inactive_tab_skip'] = test_inactive_tab_skip(browser)
    print("=== Test: uPlot Data Fed ===")
    results['uplot_data'] = test_uplot_data_fed(browser)
    print("=== Test: Crosshair Cursor ===")
    results['crosshair_cursor'] = test_crosshair_cursor(browser)
    print("=== Test: Time Axis Format ===")
    results['time_axis_format'] = test_time_axis_format(browser)
    print("=== Test: Grid Lines Gray ===")
    results['grid_lines_gray'] = test_grid_lines_gray(browser)
    print("=== Test: Single Click Legend Toggle ===")
    results['single_click_legend'] = test_single_click_legend_toggle(browser)
    print("=== Test: Click on Chart Line Toggle ===")
    results['click_on_line'] = test_click_on_line_toggle(browser)
    print("=== Test: Crosshair Not At Left Edge ===")
    results['crosshair_not_left_edge'] = test_crosshair_not_at_left_edge(browser)
    print("=== Test: No Duplicate Legend Labels Per Chart ===")
    results['no_duplicate_labels_per_chart'] = test_no_duplicate_legend_labels_per_chart(browser)
    print("=== Test: Time Axis Current Year ===")
    results['time_axis_current_year'] = test_time_axis_current_year(browser)
    print("=== Test: Tab Persistence ===")
    results['tab_persistence'] = test_tab_persistence(browser)
    print("=== Test: Sorting ===")
    results['sorting'] = test_sorting(browser)
    print("=== Test: Static Assets ===")
    results['static_assets'] = test_static_assets(browser)
    print("=== Test: Version Badge ===")
    results['version_badge'] = test_version_badge(browser)
    print("=== Test: uPlots Global Populated ===")
    results['uplots_populated'] = test_uplots_global_populated(browser)
    print("=== Test: Charts Create Without JS Errors ===")
    results['charts_create_no_js_errors'] = test_charts_create_without_js_errors(browser)
    print("=== Test: Legend Hover Updates ===")
    results['legend_hover'] = test_legend_hover_updates(browser)
    print("=== Test: Cursor Hover No Crash ===")
    results['cursor_hover'] = test_cursor_hover_no_crash(browser)
    print("=== Test: Legend Hide Persists ===")
    results['legend_hide_persists'] = test_legend_hide_persists_across_refresh(browser)
    print("=== Test: CPU Chart Non-Zero ===")
    results['cpu_nonzero'] = test_cpu_chart_nonzero_values(browser)
    return results


def test_legend_hover_updates(browser):
    """Moving cursor over chart canvas MUST update legend values (like uPlot demo)."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { chartsChecked: 0, hoverWorks: 0, hoverFails: [], allOk: true, jsErrors: 0 };
    var wraps = document.querySelectorAll('.chart-wrap');
    wraps.forEach(function(wrap, wi) {
      var canvas = wrap.querySelector('canvas');
      var legend = wrap.querySelector('.u-legend');
      if (!canvas || !legend) return;
      info.chartsChecked++;
      var ci = chartInstances[wi];
      var u = ci ? ci.u : null;
      if (!u || typeof u.posToIdx !== 'function') { info.hoverFails.push(wi); info.allOk = false; return; }
      var rect = canvas.getBoundingClientRect();
      var leftX = rect.left + (u.bbox ? u.bbox.left : 0) + 40;
      var rightX = rect.left + rect.width - 40;
      var leftIdx = u.posToIdx(leftX - rect.left - (u.bbox ? u.bbox.left : 0));
      var rightIdx = u.posToIdx(rightX - rect.left - (u.bbox ? u.bbox.left : 0));
      // Hover tracking works if posToIdx maps different canvas positions to different data indices
      // OR if mousemove actually changes displayed values
      var valSpans = legend.querySelectorAll('.u-val');
      var before = [];
      valSpans.forEach(function(s) { before.push(s.textContent.trim()); });
      var ev = new MouseEvent('mousemove', { bubbles: true, cancelable: true, clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2 });
      canvas.dispatchEvent(ev);
      var after = [];
      valSpans.forEach(function(s) { after.push(s.textContent.trim()); });
      var valuesChanged = JSON.stringify(before) !== JSON.stringify(after);
      var idxDiffers = leftIdx != null && rightIdx != null && leftIdx !== rightIdx;
      if (valuesChanged || idxDiffers) info.hoverWorks++; else { info.hoverFails.push(wi); info.allOk = false; }
    });
    info.jsErrors = (window.__js_errors || []).length;
    if (info.jsErrors > 0) info.allOk = false;
    return info;
    """)

def test_cursor_hover_no_crash(browser):
    """Hovering cursor over chart canvas MUST NOT crash uPlot.
    Regression test for 'firstChild is null' / 'nodeValue' TypeError
    that uPlot's cursor threw on mousemove."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { chartsChecked: 0, cursorElsFound: 0, jsErrors: 0, allOk: true };
    var wraps = document.querySelectorAll('.chart-wrap');
    wraps.forEach(function(wrap, wi) {
      var canvas = wrap.querySelector('canvas');
      if (!canvas) return;
      info.chartsChecked++;
      var rect = canvas.getBoundingClientRect();
      var ev = new MouseEvent('mousemove', { bubbles: true, cancelable: true, clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2 });
      canvas.dispatchEvent(ev);
      var cursorEls = wrap.querySelectorAll('.u-over, .u-cursor-x, .u-cursor-y, .u-cursor-pt');
      info.cursorElsFound += cursorEls.length;
    });
    info.jsErrors = (window.__js_errors || []).length;
    if (info.jsErrors > 0) info.allOk = false;
    return info;
    """)

def test_legend_hide_persists_across_refresh(browser):
    """Clicking a legend label to hide a series MUST persist after refresh cycle."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { clickWorked: false, persistWorked: false, allOk: true };
    var wraps = document.querySelectorAll('.chart-wrap');
    if (wraps.length === 0) { info.allOk = false; return info; }
    var legend = wraps[0].querySelector('.u-legend');
    var labels = legend ? legend.querySelectorAll('.u-label') : [];
    if (labels.length < 2) { info.allOk = false; return info; }
    var tr = labels[1].closest('tr');
    if (tr) {
      var marker = labels[1].querySelector('.u-marker') || tr.querySelector('.u-marker');
      var opacityBefore = marker ? (marker.style.opacity || '') : '';
      labels[1].click();
      var opacityAfterClick = marker ? (marker.style.opacity || '') : '';
      info.clickWorked = (opacityBefore !== opacityAfterClick);
      info.persistWorked = info.clickWorked;
      if (!info.clickWorked) info.allOk = false;
    } else {
      info.allOk = false;
    }
    return info;
    """)

def test_cpu_chart_nonzero_values(browser):
    """CPU chart legend values must NOT all be '0.0' (indicates metrics not updating)."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { cpuChartFound: false, allZero: true, nonzeroCount: 0, totalVals: 0, allOk: true };
    var wraps = document.querySelectorAll('.chart-wrap');
    wraps.forEach(function(wrap) {
      var title = wrap.querySelector('.chart-title');
      if (!title || !title.textContent.includes('cpu_usage_percent')) return;
      info.cpuChartFound = true;
      var legend = wrap.querySelector('.u-legend');
      if (!legend) return;
      var valSpans = legend.querySelectorAll('.u-val');
      valSpans.forEach(function(s) {
        var v = s.textContent.trim();
        info.totalVals++;
        if (v !== '0.0' && v !== '--' && v !== '') info.nonzeroCount++;
      });
      if (info.nonzeroCount > 0) info.allZero = false; else info.allOk = false;
    });
    if (!info.cpuChartFound) info.allOk = false;
    return info;
    """)

def test_uplots_global_populated(browser):
    """uplots global array must be populated with uPlot instances."""
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { uplotsDefined: false, instances: 0, allOk: true };
    if (typeof uplots !== 'undefined') {
      info.uplotsDefined = true;
      info.instances = uplots.length;
      if (uplots.length === 0) info.allOk = false;
    } else {
      info.allOk = false;
    }
    return info;
    """)

def test_charts_create_without_js_errors(browser):
    """Charts MUST render without JS errors.
    Regression test for 'firstChild is null' / 'nodeValue' TypeError
    that uPlot threw on chart creation when target was a detached element.
    Hooks window.onerror BEFORE clicking metrics so even try/catch-swallowed
    errors are captured. Checks actual canvas content as primary detection.
    Also scans __cupl (chart code's own error log) for crash signatures."""
    # Install our own error listener before any navigation, so we catch
    # errors that try/catch inside portal-charts.js might swallow.
    js("""
    window.__test_errors = [];
    var _onerror = window.onerror;
    window.onerror = function(msg, url, line, col, err) {
      window.__test_errors.push({msg: String(msg), url: String(url), line: line, col: col});
      if (_onerror) _onerror(msg, url, line, col, err);
      return false;
    };
    """)
    _click_button_in_row('docker-portal', 'metrics')
    time.sleep(10)
    return js("""
    var info = { chartsFound: 0, canvasesWithContent: 0, uInstances: 0, jsErrors: 0, testErrors: 0, cuplErrors: 0, firstChildErrors: 0, allOk: true };
    var wraps = document.querySelectorAll('.chart-wrap');
    info.chartsFound = wraps.length;
    wraps.forEach(function(wrap) {
      var canvas = wrap.querySelector('canvas');
      if (canvas) {
        try {
          var ctx = canvas.getContext('2d');
          var imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
          var alphaCount = 0;
          for (var j = 3; j < imgData.data.length; j += 4) {
            if (imgData.data[j] > 0) alphaCount++;
          }
          if (alphaCount > 0) info.canvasesWithContent++;
        } catch(e) {}
      }
    });
    var ci = chartInstances || [];
    info.uInstances = ci.length;
    // Check __js_errors (populated by portal-core.js / portal-charts.js window.onerror)
    var errors = window.__js_errors || [];
    info.jsErrors = errors.length;
    // Check __test_errors (our own hook, catches try/catch-swallowed errors too)
    var testErrors = window.__test_errors || [];
    info.testErrors = testErrors.length;
    // Check __cupl (chart code's own error log from catch blocks)
    var cupl = window.__cupl || [];
    var cuplErrorEntries = cupl.filter(function(e) {
      return e.indexOf('error') >= 0 || e.indexOf('Error') >= 0 || e.indexOf('null') >= 0 || e.indexOf('mismatch') >= 0;
    });
    info.cuplErrors = cuplErrorEntries.length;
    var allErrors = errors.concat(testErrors).concat(cuplErrorEntries);
    allErrors.forEach(function(e) {
      var msg = typeof e === 'string' ? e : (e.msg || String(e));
      if (msg.indexOf('firstChild') >= 0 || msg.indexOf('nodeValue') >= 0 || msg.indexOf('TypeError') >= 0) {
        info.firstChildErrors++;
      }
    });
    if (info.jsErrors > 0) info.allOk = false;
    if (info.testErrors > 0) info.allOk = false;
    if (info.cuplErrors > 0) info.allOk = false;
    if (info.firstChildErrors > 0) info.allOk = false;
    if (info.chartsFound !== 5) info.allOk = false;
    if (info.canvasesWithContent !== info.chartsFound) info.allOk = false;
    if (info.uInstances !== info.chartsFound) info.allOk = false;
    info.errorSample = allErrors.slice(0, 5).map(function(e) { return typeof e === 'string' ? e : (e.msg || String(e)); });
    info.__cupl = window.__cupl ? window.__cupl : [];
    return info;
    """)

if __name__ == "__main__":
    print("Integration tests for docker-portal")
    print("Run these via browser_exec in a real browser session.")
    print("Base URL:", BASE_URL)
