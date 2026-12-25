const ICON = { exec: '💻', logs: '📋', web: '🌐', metrics: '📊' };
const LABEL = { exec: 'exec', logs: 'logs', web: 'web', metrics: 'metrics' };
const VERSION = '65';

// Capture JS errors for test detection
window.__js_errors = [];
window.onerror = function(msg, url, line, col, err) {
  window.__js_errors.push({msg: String(msg), url: String(url), line: line, col: col});
  return false;
};
window.onunhandledrejection = function(e) {
  window.__js_errors.push({msg: 'Unhandled rejection: ' + String(e.reason), url: '', line: 0, col: 0});
};

let containers = [];
let tabs = [];
let activeTabId = null;
let uplots = [];
let chartInstances = [];  // {u, wrap} pairs for resize
let terms = {};       // tabId -> {term, ws, containerName, socket}
let tabViews = new Map();  // tabId -> HTMLDivElement (built once, never wiped)
let xtermScreenHeight = 0;  // cached xterm-screen height for logs-body sync
// Stats cache for non-destructive refresh + delta tracking
// Key: "socket|container" -> {cpu, mem, memPerc, netRx, netTx, ts}
let lastStats = new Map();
let prevStats = new Map();
// Table sort state
let sortKey = null;   // 'name', 'image', 'state', 'socket', 'cron', 'memLimit', 'cpuLim', 'cpuPerc', 'mem', 'netRx', 'netTx', 'ports', 'uptime'
let sortDir = 1;      // 1 = asc, -1 = desc

const tabsFlex = document.getElementById('tabs-flex');
const viewsEl = document.getElementById('views');

const PERSISTENT_TAB_ID = '__all__';

function nextTabId() { return 't' + Date.now() + '-' + Math.floor(Math.random() * 1000); }

function fmtBytes(n) {
  if (!n) return '—';
  const u = ['B','KB','MB','GB','TB'];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(1) + ' ' + u[i];
}

function fmtAge(ts) {
  if (!ts) return '—';
  const sec = Math.floor((Date.now() / 1000) - ts);
  if (sec < 60) return sec + 's ago';
  const m = Math.floor(sec / 60);
  if (m < 60) return m + 'm ago';
  const h = Math.floor(m / 60);
  return h + 'h ago';
}

function fmtUptime(startedAt) {
  if (!startedAt) return '—';
  try {
    const ts = startedAt.replace(/\.\d{7,}\d*Z$/, (m) => {
      const ms = m.slice(1, -1).slice(0, 3);
      return '.' + ms + 'Z';
    });
    const t = new Date(ts).getTime() / 1000;
    if (isNaN(t)) return '—';
    const sec = Math.floor((Date.now() / 1000) - t);
    if (sec < 0) return '—';
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return d + 'd ' + h + 'h';
    if (h > 0) return h + 'h ' + m + 'm';
    return sec + 's';
  } catch (e) { return '—'; }
}

function slug(s) { return String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, ''); }

// Sort the all-containers table by column key and re-render
function sortTable(key) {
  if (sortKey === key) {
    sortDir = -sortDir;
  } else {
    sortKey = key;
    sortDir = 1;
  }
  const view = document.getElementById('view-' + PERSISTENT_TAB_ID);
  if (view) {
    view.innerHTML = '';
    buildAllView(view);
  }
}

// Format a stat value with delta indicator vs previous reading
function fmtStat(key, value, prev) {
  let direction = '';
  let title = '';
  if (value && value !== '—' && prev && prev !== '—') {
    const current = key === 'cpu' ? parsePerc(value) : parseBytes(value);
    const previous = key === 'cpu' ? parsePerc(prev) : parseBytes(prev);
    if (current !== previous) {
      direction = current > previous ? 'stat-up' : 'stat-down';
      title = ' title="' + escapeHtml(prev + ' → ' + value) + '"';
    }
  }
  const arrow = direction === 'stat-up' ? '↑' : direction === 'stat-down' ? '↓' : '';
  return '<span class="stat-value"><span class="stat-delta ' + direction + '"' + title +
    ' aria-hidden="true">' + arrow + '</span><span class="stat-number">' +
    escapeHtml(value || '—') + '</span></span>';
}

function wsUrl(socket, container) {
  const host = window.location.hostname;
  const port = window.WS_PORT || 9100;
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${host}:${port}/terminal/${encodeURIComponent(socket)}/${encodeURIComponent(container)}`;
}

let inventoryRequest = null;
let resourcePolling = false;
function renderInventory() {
  const view = document.getElementById('view-' + PERSISTENT_TAB_ID);
  if (view) { view.replaceChildren(); buildAllView(view); }
}
async function loadData() {
  if (inventoryRequest) return inventoryRequest;
  inventoryRequest = (async () => {
    try {
      const r = await fetch('/api/containers', {signal: AbortSignal.timeout(15000)});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const data = await r.json();
      if (!Array.isArray(data.containers)) throw new Error('Invalid inventory');
      buildContainers(data.containers, {});
      document.getElementById('version-badge').textContent = 'v' + VERSION;
      renderInventory();
      return data.containers;
    } catch (e) {
      console.error('Inventory refresh failed', e);
      throw e;
    } finally { inventoryRequest = null; }
  })();
  return inventoryRequest;
}

function buildContainers(containersList, snapshot) {
  const byName = new Map();
  containersList.forEach(c => {
    byName.set(c.name, {
      name: c.name,
      image: c.image || '—',
      state: c.state || '—',
      socket: c.socket || 'local',
      prometheus_port: c.prometheus_port || null,
      prometheus_path: c.prometheus_path || '/metrics',
      has_metrics: !!c.has_metrics,
      has_web: !!c.has_web || !!c.web_endpoints?.length,
      web_endpoints: c.web_endpoints || [],
      published_ports: c.published_ports || [],
      ingress_host: c.ingress_host || '',
      targets: c.targets || [],
      cron_schedule: c.cron_schedule || '',
      compose_files: c.compose_files || [],
      mem_limit: c.mem_limit,
      mem_reservation: c.mem_reservation,
      cpu_shares: c.cpu_shares,
      cpu_period: c.cpu_period,
      cpu_quota: c.cpu_quota,
      started_at: c.started_at || '',
    });
  });
  containers = Array.from(byName.values()).sort((a, b) => a.name.localeCompare(b.name));

  // Build per-container metrics from snapshot using meta.container (robust to key format)
  const byContainer = new Map();
  for (const [key, s] of Object.entries(snapshot)) {
    const meta = s.meta || {};
    const cname = (meta.labels && meta.labels.container) || meta.container;
    if (!cname) continue;
    const metric = meta.metric || 'metric';
    const pts = s.points || [];
    const cur = pts.length ? pts[pts.length - 1][1] : null;
    const m = byContainer.get(cname) || {};
    if (!m[metric] || (pts.length && pts[pts.length - 1][0] > (m[metric]._ts || 0))) {
      m[metric] = { value: cur, labels: meta.labels || {}, _ts: pts.length ? pts[pts.length - 1][0] : 0 };
    }
    byContainer.set(cname, m);
  }
  containers.forEach(c => { c.metrics = byContainer.get(c.name) || {}; });

  renderTabs();
  renderViews();
}

function ensurePersistentTab() {
  if (!tabs.find(t => t.id === PERSISTENT_TAB_ID)) {
    tabs.unshift({ id: PERSISTENT_TAB_ID, containerName: null, viewKey: 'all', label: 'All containers', displayName: 'All containers', persistent: true });
  }
  if (!activeTabId) {
    activeTabId = PERSISTENT_TAB_ID;
  }
}

function renderTabs() {
  ensurePersistentTab();
  tabsFlex.innerHTML = '';
  tabs.forEach(tab => {
    const tabEl = document.createElement('button');
    tabEl.className = 'tab' + (tab.id === activeTabId ? ' active' : '') + (tab.persistent ? ' persistent' : '');
    tabEl.textContent = tab.displayName + (tab.label && tab.viewKey !== 'all' ? ' · ' + tab.label : '');
    tabEl.onclick = () => {
      activeTabId = tab.id;
      renderTabs();
      renderViews();
    };
    tabsFlex.appendChild(tabEl);

    if (!tab.persistent) {
      const closeBtn = document.createElement('button');
      closeBtn.className = 'tab close';
      closeBtn.textContent = '×';
      closeBtn.onclick = (e) => { e.stopPropagation(); e.preventDefault(); closeTab(tab.id); };
      tabsFlex.appendChild(closeBtn);
    }
  });
}

function renderViews(c, tab) {
  document.querySelectorAll('#views > .view').forEach(v => { v.style.display = 'none'; v.classList.remove('active'); });

  if (!activeTabId) {
    viewsEl.innerHTML = '';
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    empty.innerHTML = `<div style="font-size: 44px; margin-bottom: 14px;">📦</div><div style="font-size: 15px; font-weight: 600; color: var(--text);">Select a container</div>`;
    viewsEl.appendChild(empty);
    return;
  }

  tab = tab || tabs.find(t => t.id === activeTabId);
  if (!tab) return;

  const container = c || (tab.containerName ? containers.find(x => x.name === tab.containerName) : null);

  let view = tabViews.get(tab.id);
  const isFirstBuild = !view;
  if (isFirstBuild) {
    view = document.createElement('div');
    view.className = 'view';
    view.id = 'view-' + tab.id;
    viewsEl.appendChild(view);
    tabViews.set(tab.id, view);
    if (!container && tab.viewKey !== 'all') return;
  }

  if (tab.viewKey === 'all') {
    if (isFirstBuild) buildAllView(view);
  } else if (tab.viewKey === 'metrics') {
    if (isFirstBuild) buildMetricsView(container, tab.id, view);
    refreshCharts();
    // Restore chart canvas sizes when tab becomes active (was hidden → width was 0)
    // Defer until after view is displayed so wrap.clientWidth is measurable
    setTimeout(() => restoreChartSizes(tab.id), 100);
  } else if (tab.viewKey === 'exec') {
    if (isFirstBuild) buildTerminalView(container, tab.id, view);
  } else if (tab.viewKey === 'logs') {
    if (isFirstBuild) buildLogsView(container, tab.id, view);
  } else if (tab.viewKey === 'web') {
    if (isFirstBuild) buildWebView(container, tab.id, view);
  } else {
    if (isFirstBuild) buildPlaceholderView(container, tab.viewKey, tab.id, view);
  }

  view.style.display = 'flex';
  view.classList.add('active');
  layoutViews();
}

function closeTab(tabId) {
  if (tabId === PERSISTENT_TAB_ID) return;
  destroyTerm(tabId);
  chartInstances.forEach(ci => {
    if (ci.tabId === tabId) {
      try { ci.u.destroy(); } catch (e) {}
      try { ci.wrap.remove(); } catch (e) {}
    }
  });
  chartInstances = chartInstances.filter(ci => ci.tabId !== tabId);
  chartRefs = chartRefs.filter(cr => cr.tabId !== tabId);
  tabs = tabs.filter(t => t.id !== tabId);
  tabViews.delete(tabId);
  if (activeTabId === tabId) {
    activeTabId = tabs.length > 0 ? tabs[tabs.length - 1].id : null;
  }
  renderTabs();
  renderViews();
}

function buildPlaceholderView(container, key, tabId, parent) {
  const card = document.createElement('div');
  card.className = 'card';
  const header = document.createElement('div');
  header.className = 'card-header';
  header.innerHTML = `<div>${container.name} <span class="chip ${container.state}">${container.state}</span> <span class="mono-small">${container.socket}</span> <span class="mono-small">${escapeHtml(container.image)}</span></div>`;
  card.appendChild(header);
  const body = document.createElement('div');
  body.className = 'placeholder';
  body.innerHTML = `<div style="font-weight:600;margin-bottom:6px;">${ICON[key]} ${key}</div>Coming soon for <b>${escapeHtml(container.name)}</b>.`;
  card.appendChild(body);
  if (parent) parent.appendChild(card);
  return card;
}

function buildAllView(parent) {
  const card = document.createElement('div');
  card.className = 'card';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';

  const header = document.createElement('div');
  header.className = 'card-header';
  header.innerHTML = `<div>All containers (${containers.length})</div>
    <div class="btn-toolbar"><label>Sort <select id="table-sort" aria-label="Sort containers">
      <option value="name">Name</option><option value="controls">Controls · running/stopped</option>
      <option value="actions">Actions · web/metrics</option><option value="web">Web available</option>
      <option value="metrics">Metrics available</option></select></label>
      <button class="btn btn-sm" id="sort-direction" title="Reverse sort direction">↕</button>
      <label><input id="resource-polling" type="checkbox"> Resource polling</label><button class="btn primary btn-sm" id="inventory-refresh">↻ refresh</button></div>`;
  const sortSelect = header.querySelector('#table-sort');
  sortSelect.value = ['name','controls','actions','web','metrics'].includes(sortKey) ? sortKey : (sortKey ? '' : 'name');
  sortSelect.onchange = () => { sortKey = null; sortTable(sortSelect.value); };
  header.querySelector('#sort-direction').textContent = sortDir > 0 ? '↑' : '↓';
  header.querySelector('#sort-direction').onclick = () => {
    if (!sortKey) { sortKey = 'name'; sortDir = 1; }
    sortTable(sortKey);
  };
  header.querySelector('#resource-polling').checked = resourcePolling;
  header.querySelector('#resource-polling').onchange = e => {
    resourcePolling = e.target.checked;
    if (resourcePolling) fetchStats();
  };
  header.querySelector('#inventory-refresh').onclick = () => loadData().catch(e => lifecycleNotice(e.message, true));
  card.appendChild(header);

  const wrap = document.createElement('div');
  wrap.style.overflow = 'auto';
  wrap.style.flex = '1';

  const table = document.createElement('table');
  table.className = 'container-table';
  const thead = document.createElement('thead');
  const sortIcon = (k) => {
    if (sortKey !== k) return '<span class="sort-dir">⇅</span>';
    return sortDir > 0 ? '<span class="sort-dir">▲</span>' : '<span class="sort-dir">▼</span>';
  };
  thead.innerHTML = `<tr>
    <th onclick="sortTable('name')" class="sortable">Container ${sortIcon('name')}</th>
    <th onclick="sortTable('image')" class="sortable">Image ${sortIcon('image')}</th>
    <th onclick="sortTable('socket')" class="sortable">Socket ${sortIcon('socket')}</th>
    <th onclick="sortTable('cron')" class="sortable">Cron ${sortIcon('cron')}</th>
    <th onclick="sortTable('memLimit')" class="sortable">Mem limit ${sortIcon('memLimit')}</th>
    <th onclick="sortTable('cpuLim')" class="sortable">CPU lim ${sortIcon('cpuLim')}</th>
    <th onclick="sortTable('cpuPerc')" class="sortable">CPU % ${sortIcon('cpuPerc')}</th>
    <th onclick="sortTable('mem')" class="sortable">Mem ${sortIcon('mem')}</th>
    <th onclick="sortTable('netRx')" class="sortable">Net RX ${sortIcon('netRx')}</th>
    <th onclick="sortTable('netTx')" class="sortable">Net TX ${sortIcon('netTx')}</th>
    <th onclick="sortTable('ports')" class="sortable">Ports ${sortIcon('ports')}</th>
    <th onclick="sortTable('uptime')" class="sortable">Uptime ${sortIcon('uptime')}</th>
    <th onclick="sortTable('compose')" class="sortable">Compose ${sortIcon('compose')}</th>
    <th onclick="sortTable('controls')" class="sortable">Controls ${sortIcon('controls')}</th>
    <th onclick="sortTable('actions')" class="sortable">Actions ${sortIcon('actions')}</th>
  </tr>`;
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  const sorted = [...containers].sort((a, b) => {
    if (!sortKey) return a.name.localeCompare(b.name);
    let av, bv;
    switch (sortKey) {
      case 'name': av = a.name; bv = b.name; break;
      case 'controls': av = a.state === 'running' ? 0 : 1; bv = b.state === 'running' ? 0 : 1; break;
      case 'actions': av = (a.has_web ? 0 : 2) + (a.has_metrics ? 0 : 1);
        bv = (b.has_web ? 0 : 2) + (b.has_metrics ? 0 : 1); break;
      case 'web': av = a.has_web ? 0 : 1; bv = b.has_web ? 0 : 1; break;
      case 'metrics': av = a.has_metrics ? 0 : 1; bv = b.has_metrics ? 0 : 1; break;
      case 'image': av = a.image; bv = b.image; break;
      case 'socket': av = a.socket; bv = b.socket; break;
      case 'cron': av = a.cron_schedule || ''; bv = b.cron_schedule || ''; break;
      case 'memLimit': av = a.mem_limit || 0; bv = b.mem_limit || 0; break;
      case 'cpuLim': av = (a.cpu_quota && a.cpu_period) ? (a.cpu_quota / a.cpu_period) : 0; bv = (b.cpu_quota && b.cpu_period) ? (b.cpu_quota / b.cpu_period) : 0; break;
      case 'cpuPerc': {
        const sa = lastStats.get(a.socket + '|' + a.name);
        const sb = lastStats.get(b.socket + '|' + b.name);
        av = sa ? sa.cpuNum : 0; bv = sb ? sb.cpuNum : 0; break;
      }
      case 'mem': {
        const sa = lastStats.get(a.socket + '|' + a.name);
        const sb = lastStats.get(b.socket + '|' + b.name);
        av = sa ? sa.memNum : 0; bv = sb ? sb.memNum : 0; break;
      }
      case 'netRx': {
        const sa = lastStats.get(a.socket + '|' + a.name);
        const sb = lastStats.get(b.socket + '|' + b.name);
        av = sa ? sa.netRxNum : 0; bv = sb ? sb.netRxNum : 0; break;
      }
      case 'netTx': {
        const sa = lastStats.get(a.socket + '|' + a.name);
        const sb = lastStats.get(b.socket + '|' + b.name);
        av = sa ? sa.netTxNum : 0; bv = sb ? sb.netTxNum : 0; break;
      }
      case 'ports': av = (a.published_ports && a.published_ports.length) ? a.published_ports.join(',') : ''; bv = (b.published_ports && b.published_ports.length) ? b.published_ports.join(',') : ''; break;
      case 'uptime': av = a.started_at || ''; bv = b.started_at || ''; break;
      case 'compose': av = (a.compose_files && a.compose_files.length) ? a.compose_files.join(',') : ''; bv = (b.compose_files && b.compose_files.length) ? b.compose_files.join(',') : ''; break;
    }
    if (av < bv) return -1 * sortDir;
    if (av > bv) return 1 * sortDir;
    return a.name.localeCompare(b.name) || a.socket.localeCompare(b.socket);
  });
  sorted.forEach(c => {
    const tr = document.createElement('tr');
    const cronChip = c.cron_schedule ? `<span class="chip cron">cron: ${escapeHtml(c.cron_schedule)}</span>` : '<span class="chip unk">—</span>';
    const memTxt = c.mem_limit ? fmtBytes(c.mem_limit) : '—';
    const cpuTxt = c.cpu_quota && c.cpu_period ? ((c.cpu_quota / c.cpu_period).toFixed(2) + ' vCPU') : '—';
    const portsTxt = c.published_ports && c.published_ports.length ? c.published_ports.join(', ') : '—';
    const uptimeTxt = fmtUptime(c.started_at);

    const lifeCell = document.createElement('td');
    lifeCell.className = 'life-controls';
    const startBtn = document.createElement('button');
    startBtn.className = 'action-btn';
    startBtn.title = 'start';
    startBtn.textContent = '▶️';
    startBtn.disabled = pendingLifecycle.has(lifecycleKey(c.socket, c.name)) || c.state === 'running';
    startBtn.onclick = (e) => { e.stopPropagation(); e.preventDefault(); doLifecycle(c.socket, c.name, 'start', startBtn); };
    const stopBtn = document.createElement('button');
    stopBtn.className = 'action-btn';
    stopBtn.title = 'stop';
    stopBtn.textContent = '⏹️';
    stopBtn.disabled = pendingLifecycle.has(lifecycleKey(c.socket, c.name)) || c.state !== 'running';
    stopBtn.onclick = (e) => { e.stopPropagation(); e.preventDefault(); doLifecycle(c.socket, c.name, 'stop', stopBtn); };
    const restartBtn = document.createElement('button');
    restartBtn.className = 'action-btn';
    restartBtn.title = 'restart';
    restartBtn.textContent = '🔄';
    restartBtn.disabled = pendingLifecycle.has(lifecycleKey(c.socket, c.name)) || c.state !== 'running';
    restartBtn.onclick = (e) => { e.stopPropagation(); e.preventDefault(); doLifecycle(c.socket, c.name, 'restart', restartBtn); };
    lifeCell.appendChild(startBtn);
    lifeCell.appendChild(stopBtn);
    lifeCell.appendChild(restartBtn);

    const actCell = document.createElement('td');
    actCell.className = 'row-actions';
    const makeBtn = (key, title, handler) => {
      const btn = document.createElement('button');
      btn.className = 'action-btn ' + key;
      btn.title = title;
      btn.textContent = ICON[key];
      btn.disabled = !handler;
      if (handler) btn.onclick = (e) => { e.stopPropagation(); e.preventDefault(); handler(c); };
      return btn;
    };
    actCell.appendChild(makeBtn('exec', 'exec', c => openSubtab(c.name, 'exec', 'exec', c.name, c)));
    actCell.appendChild(makeBtn('logs', 'logs', c => openSubtab(c.name, 'logs', 'logs', c.name, c)));
    actCell.appendChild(makeBtn('web', 'web', c.has_web ? (c => openSubtab(c.name, 'web', 'web', c.name, c)) : null));
    if (c.has_metrics) actCell.appendChild(makeBtn('metrics', 'metrics', c => openSubtab(c.name, 'metrics', 'metrics', c.name, c)));

    tr.innerHTML = `<td><b>${escapeHtml(c.name)}</b></td>
      <td class="mono-small">${escapeHtml(c.image)}</td>
      <td class="mono-small">${escapeHtml(c.socket)}</td>
      <td>${cronChip}</td>
      <td class="mono-small">${memTxt}</td>
      <td class="mono-small">${cpuTxt}</td>
      <td class="mono-small stat-cpu" data-socket="${escapeHtml(c.socket)}" data-container="${escapeHtml(c.name)}">${fmtStat('cpu', '—')}</td>
      <td class="mono-small stat-mem" data-socket="${escapeHtml(c.socket)}" data-container="${escapeHtml(c.name)}">${fmtStat('mem', '—')}</td>
      <td class="mono-small stat-netrx" data-socket="${escapeHtml(c.socket)}" data-container="${escapeHtml(c.name)}">${fmtStat('netrx', '—')}</td>
      <td class="mono-small stat-nettx" data-socket="${escapeHtml(c.socket)}" data-container="${escapeHtml(c.name)}">${fmtStat('nettx', '—')}</td>
      <td class="mono-small">${portsTxt}</td>
      <td class="mono-small">${uptimeTxt}</td>
      <td class="mono-small">${c.compose_files && c.compose_files.length ? c.compose_files.map(f => escapeHtml(f)).join('<br>') : '—'}</td>`;
    tr.appendChild(lifeCell);
    tr.appendChild(actCell);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  card.appendChild(wrap);

  // Non-destructive refresh: re-apply cached stats to new cells
  containers.forEach(c => {
    const key = c.socket + '|' + c.name;
    const cached = lastStats.get(key);
    if (cached) {
      const cpuCell = card.querySelector(`.stat-cpu[data-socket="${escapeCss(c.socket)}"][data-container="${escapeCss(c.name)}"]`);
      const memCell = card.querySelector(`.stat-mem[data-socket="${escapeCss(c.socket)}"][data-container="${escapeCss(c.name)}"]`);
      const rxCell = card.querySelector(`.stat-netrx[data-socket="${escapeCss(c.socket)}"][data-container="${escapeCss(c.name)}"]`);
      const txCell = card.querySelector(`.stat-nettx[data-socket="${escapeCss(c.socket)}"][data-container="${escapeCss(c.name)}"]`);
      const prev = prevStats.get(key);
      if (cpuCell) cpuCell.innerHTML = fmtStat('cpu', cached.cpu, prev && prev.cpu);
      if (memCell) memCell.innerHTML = fmtStat('mem', cached.mem, prev && prev.mem);
      if (rxCell) rxCell.innerHTML = fmtStat('netrx', cached.netRx, prev && prev.netRx);
      if (txCell) txCell.innerHTML = fmtStat('nettx', cached.netTx, prev && prev.netTx);
    }
  });

  if (parent) parent.appendChild(card);
  return card;
}

function buildWebView(container, tabId, parent) {
  const loading = document.createElement('div');
  loading.className = 'placeholder';
  loading.textContent = 'Loading web view…';
  parent.appendChild(loading);
  import('/static/portal-web.js').then(m => {
    loading.remove();
    m.mountWebView(container, tabId, parent);
  }).catch(e => { loading.textContent = 'Web view failed: ' + e.message; });
}

function buildLogsView(container, tabId, parent) {
  const card = document.createElement('div');
  card.className = 'card logs-card';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';

  const header = document.createElement('div');
  header.className = 'card-header';
  header.innerHTML = `<div>${ICON.logs} ${escapeHtml(container.name)} <span class="chip ${container.state}">${container.state}</span> <span class="mono-small">${escapeHtml(container.socket)}</span> <span class="mono-small">${escapeHtml(container.image)}</span></div>
    <div class="btn-toolbar"><button class="btn primary" style="padding:3px 8px;font-size:12px;" onclick="refreshLogs('${tabId}', '${escapeHtml(container.socket)}', '${escapeHtml(container.name)}')">↻ refresh</button> <button class="btn" style="padding:3px 8px;font-size:12px;" id="logs-follow-${tabId}" onclick="toggleFollow('${tabId}', '${escapeHtml(container.socket)}', '${escapeHtml(container.name)}')">⏵ follow</button> <span id="logs-follow-indicator-${tabId}" class="logs-follow-indicator">off</span></div>`;
  card.appendChild(header);

  const body = document.createElement('div');
  body.className = 'logs-body';
  body.id = 'logs-body-' + tabId;
  body.innerHTML = '<div class="logs-loading">Loading logs…</div>';
  card.appendChild(body);

  if (parent) parent.appendChild(card);
  refreshLogs(tabId, container.socket, container.name);
  return card;
}

let logStreams = {};

function appendLogLine(body, rawLine) {
  if (!rawLine) return;
  const match = rawLine.match(/^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\s?(.*)$/);
  const line = document.createElement('div');
  line.className = 'logs-line';
  if (match) {
    const stamp = document.createElement('span');
    stamp.className = 'logs-ts';
    stamp.textContent = match[1].slice(11, 19);
    line.appendChild(stamp);
    line.appendChild(document.createTextNode(match[2]));
  } else {
    line.textContent = rawLine;
  }
  body.appendChild(line);
  while (body.children.length > 1000) body.removeChild(body.firstChild);
}

async function refreshLogs(tabId, socket, container) {
  const body = document.getElementById('logs-body-' + tabId);
  if (!body) return;
  try {
    const r = await fetch(`/api/logs/${encodeURIComponent(socket)}/${encodeURIComponent(container)}`);
    const text = await r.text();
    const lines = text.split('\n').filter(l => l.length > 0);
    body.replaceChildren();
    if (lines.length === 0) body.innerHTML = '<div class="logs-line">(no log output)</div>';
    else lines.forEach(line => appendLogLine(body, line));
    body.scrollTop = body.scrollHeight;
  } catch (e) {
    body.innerHTML = '<div class="logs-line logs-err">Error loading logs: ' + escapeHtml(String(e)) + '</div>';
  }
}

async function toggleFollow(tabId, socket, container) {
  const btn = document.getElementById('logs-follow-' + tabId);
  const ind = document.getElementById('logs-follow-indicator-' + tabId);
  if (logStreams[tabId]) {
    logStreams[tabId].abort();
    delete logStreams[tabId];
    btn.textContent = '⏵ follow';
    btn.className = 'btn';
    ind.textContent = 'off';
    ind.className = 'logs-follow-indicator';
  } else {
    const body = document.getElementById('logs-body-' + tabId);
    const controller = new AbortController();
    logStreams[tabId] = controller;
    btn.textContent = '⏹ stop';
    btn.className = 'btn primary';
    ind.textContent = 'following';
    ind.className = 'logs-follow-indicator following';
    try {
      const r = await fetch(`/api/logs/${encodeURIComponent(socket)}/${encodeURIComponent(container)}?follow=1`, {signal: controller.signal});
      if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
      const reader = r.body.getReader();
      const decoder = new TextDecoder();
      let pending = '';
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        pending += decoder.decode(value, {stream: true});
        const lines = pending.split('\n');
        pending = lines.pop();
        lines.forEach(line => appendLogLine(body, line));
        body.scrollTop = body.scrollHeight;
      }
    } catch (e) {
      if (e.name !== 'AbortError') appendLogLine(body, 'Log stream ended: ' + String(e));
    } finally {
      if (logStreams[tabId] === controller) {
        delete logStreams[tabId];
        btn.textContent = '⏵ follow';
        btn.className = 'btn';
        ind.textContent = 'off';
        ind.className = 'logs-follow-indicator';
      }
    }
  }
}

function escapeCss(s) {
  return String(s).replace(/[!"#$%&'()*+,./:;<=>?@[\\]^`{|}~]/g, '\\$&');
}

let fetchingStats = false;

async function fetchStats() {
  if (activeTabId !== PERSISTENT_TAB_ID) return;
  if (fetchingStats) return;
  fetchingStats = true;
  try {
    const sockets = {};
    document.querySelectorAll('.stat-cpu').forEach(cell => {
      const sock = cell.getAttribute('data-socket');
      const cont = cell.getAttribute('data-container');
      if (!sockets[sock]) sockets[sock] = [];
      sockets[sock].push(cont);
    });
    for (const [sock, containers] of Object.entries(sockets)) {
      try {
        // Single proxy endpoint per socket returns ALL containers' resource metrics
        const proxyUrl = `/proxy/socket/${encodeURIComponent(sock)}/docker-portal/9099/metrics`;
        const r = await fetch(proxyUrl);
        if (!r.ok) continue;
        const text = await r.text();
        const parsed = parsePrometheusTextLocal(text);

        // Build per-container metric map from parsed Prometheus samples
        const containerMetrics = new Map();
        for (const [metricName, samples] of Object.entries(parsed.metrics || {})) {
          samples.forEach(s => {
            const cname = s.labels.container;
            if (!cname) return;
            if (!containerMetrics.has(cname)) containerMetrics.set(cname, {});
            const m = containerMetrics.get(cname);
            if (metricName === 'cpu_usage_percent') m.cpu = s.value;
            if (metricName === 'memory_usage_bytes') m.memBytes = s.value;
            if (metricName === 'network_receive_bytes_total') m.netRx = s.value;
            if (metricName === 'network_transmit_bytes_total') m.netTx = s.value;
            if (metricName === 'container_uptime_seconds') m.uptime = s.value;
          });
        }

        for (const cont of containers) {
          try {
            const key = sock + '|' + cont;
            const prev = lastStats.get(key);
            if (prev) prevStats.set(key, prev);
            const m = containerMetrics.get(cont) || {};

            const cpu = (m.cpu != null ? m.cpu.toFixed(1) + '%' : '—');
            const memBytes = m.memBytes != null ? m.memBytes : 0;
            const mem = formatBytes(memBytes);
            const netRx = formatBytes(m.netRx != null ? m.netRx : 0);
            const netTx = formatBytes(m.netTx != null ? m.netTx : 0);
            const uptimeSec = m.uptime != null ? m.uptime : 0;

            const cached = {
              cpu, mem, memPerc: '—', netRx, netTx, uptime: uptimeSec,
              cpuNum: m.cpu != null ? m.cpu : 0,
              memNum: memBytes,
              netRxNum: m.netRx != null ? m.netRx : 0,
              netTxNum: m.netTx != null ? m.netTx : 0,
              ts: Date.now(),
            };
            lastStats.set(key, cached);

            const cpuCell = document.querySelector(`.stat-cpu[data-socket="${escapeCss(sock)}"][data-container="${escapeCss(cont)}"]`);
            const memCell = document.querySelector(`.stat-mem[data-socket="${escapeCss(sock)}"][data-container="${escapeCss(cont)}"]`);
            const rxCell = document.querySelector(`.stat-netrx[data-socket="${escapeCss(sock)}"][data-container="${escapeCss(cont)}"]`);
            const txCell = document.querySelector(`.stat-nettx[data-socket="${escapeCss(sock)}"][data-container="${escapeCss(cont)}"]`);
            const prevData = prevStats.get(key);
            if (cpuCell) cpuCell.innerHTML = fmtStat('cpu', cached.cpu, prevData && prevData.cpu);
            if (memCell) memCell.innerHTML = fmtStat('mem', cached.mem, prevData && prevData.mem);
            if (rxCell) rxCell.innerHTML = fmtStat('netrx', cached.netRx, prevData && prevData.netRx);
            if (txCell) txCell.innerHTML = fmtStat('nettx', cached.netTx, prevData && prevData.netTx);

          } catch (e) {
            // ignore per-container errors
          }
        }
      } catch (e) {
        // ignore per-socket errors
      }
    }
  } finally {
    fetchingStats = false;
  }
}

function parsePrometheusTextLocal(text) {
  const metrics = {};
  const lines = text.split('\n');
  const labelRe = /([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"/g;
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith('#')) continue;
    const m = trimmed.match(/^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+)(\s+\d+)?$/);
    if (!m) continue;
    const metricName = m[1];
    const labelsStr = m[2] || '{}';
    const value = parseFloat(m[3]);
    const labels = {};
    if (labelsStr !== '{}') {
      const inner = labelsStr.slice(1, -1);
      let lm;
      while ((lm = labelRe.exec(inner)) !== null) {
        labels[lm[1]] = lm[2];
      }
    }
    if (!metrics[metricName]) metrics[metricName] = [];
    metrics[metricName].push({ labels, value, timestamp: Date.now() });
  }
  return { metrics };
}

function formatBytes(bytes) {
  if (bytes == null || bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}

function escapeJs(s) {
  return String(s).replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\n/g, '\\n').replace(/\r/g, '\\r');
}

function parseBytes(s) {
  if (!s || s === '—') return 0;
  const m = String(s).match(/^([\d.]+)\s*(B|KiB|MiB|GiB|TiB|KB|MB|GB|TB)?$/i);
  if (!m) return 0;
  const val = parseFloat(m[1]);
  const unit = (m[2] || 'B').toUpperCase();
  const mult = { B: 1, KB: 1e3, MB: 1e6, GB: 1e9, TB: 1e12, KIB: 1024, MIB: 1024 * 1024, GIB: 1024 ** 3, TIB: 1024 ** 4 }[unit] || 1;
  return val * mult;
}

function parsePerc(s) {
  if (!s || s === '—') return 0;
  const m = String(s).match(/([\d.]+)/);
  return m ? parseFloat(m[1]) : 0;
}

function findTab(containerName, viewKey) {
  return tabs.find(t => t.containerName === containerName && t.viewKey === viewKey);
}

function openSubtab(containerName, viewKey, label, displayName, c) {
  let tab = findTab(containerName, viewKey);
  if (!tab) {
    tab = { id: nextTabId(), containerName, viewKey, label, displayName };
    tabs.push(tab);
  }
  activeTabId = tab.id;
  renderTabs();
  renderViews(c, tab);
  if (viewKey === 'logs' && xtermScreenHeight > 0) {
    setTimeout(syncLogsBodyHeight, 100);
  }
}

const pendingLifecycle = new Set();
function lifecycleKey(socket, name) { return JSON.stringify([socket, name]); }
function lifecycleNotice(message, error = false) {
  let el = document.getElementById('lifecycle-notice');
  if (!el) {
    el = document.createElement('div'); el.id = 'lifecycle-notice';
    el.setAttribute('role', 'status');
    Object.assign(el.style, {position:'fixed', bottom:'12px', right:'12px', zIndex:1000,
      padding:'10px 14px', borderRadius:'6px', maxWidth:'460px', color:'white'});
    document.body.appendChild(el);
  }
  el.textContent = message;
  el.style.background = error ? '#991b1b' : '#166534';
  clearTimeout(el.dismissTimer);
  if (!error) el.dismissTimer = setTimeout(() => el.remove(), 3500);
}
async function doLifecycle(socket, container, action, btn) {
  const key = lifecycleKey(socket, container);
  if (pendingLifecycle.has(key)) return;
  pendingLifecycle.add(key);
  if (btn) Array.from(btn.parentElement.querySelectorAll('.action-btn')).forEach(b => b.disabled = true);
  lifecycleNotice(action + ' requested for ' + container + '…');
  try {
    const m = await import('/static/portal-lifecycle.js');
    const before = containers.find(c => c.socket === socket && c.name === container);
    await m.performLifecycle({socket, container, action, before, refresh: loadData});
    lifecycleNotice(action + ' completed for ' + container);
  } catch (e) {
    lifecycleNotice(action + ' for ' + container + ': ' + e.message, true);
  } finally {
    pendingLifecycle.delete(key);
    try { await loadData(); } catch (e) { lifecycleNotice('Inventory refresh failed: ' + e.message, true); }
    renderInventory();
  }
}

function destroyUplots() {
  uplots.forEach(u => { try { u.destroy(); } catch (e) {} });
  uplots = [];
}

// Restore chart canvas sizes when a view becomes visible again.
// uPlot sizes canvas at creation using wrap.clientWidth; if the view was
// hidden (display:none), width was 0 → canvas is 0x0. Re-size on reactivation.
function restoreChartSizes(tabId) {
  chartInstances.forEach(ci => {
    if (ci.tabId !== tabId || !ci.u || !ci.u.root) return;
    const wrap = ci.wrap;
    const w = wrap.clientWidth || 600;
    if (typeof ci.u.setSize === 'function') ci.u.setSize({ width: w, height: 200 });
  });
}

function destroyTerm(tabId) {
  const t = terms[tabId];
  if (t) {
    if (t.ws) { try { t.ws.close(); } catch (e) {} }
    if (t.term) { try { t.term.clear(); t.term.dispose(); } catch (e) {} }
    delete terms[tabId];
  }
}

function fitTerminal(termDiv, term) {
  if (!term.element) return;
  const rect = termDiv.getBoundingClientRect();
  if (rect.width === 0 || rect.height === 0) {
    setTimeout(() => fitTerminal(termDiv, term), 50);
    return;
  }
  const cellW = 13 * 0.55;
  const cellH = 13 * 1.2;
  let cols = Math.max(10, Math.floor(rect.width / cellW));
  let rows = Math.max(5, Math.floor(rect.height / cellH));
  term.resize(cols, rows);
  const screenRect = document.querySelector('.xterm-screen').getBoundingClientRect();
  if (screenRect.width > rect.width + 2) {
    const measuredCellW = screenRect.width / cols;
    cols = Math.max(10, Math.floor(rect.width / measuredCellW));
    term.resize(cols, rows);
  }
  const screenRect2 = document.querySelector('.xterm-screen').getBoundingClientRect();
  if (screenRect2.width > rect.width + 2) {
    cols = Math.max(10, cols - 1);
    term.resize(cols, rows);
  }
  const sr = document.querySelector('.xterm-screen');
  if (sr) xtermScreenHeight = sr.getBoundingClientRect().height;
}

function syncLogsBodyHeight() {
  if (xtermScreenHeight > 0) {
    const lb = document.querySelector('.logs-body');
    if (lb) {
      lb.style.flex = '0 0 auto';
      lb.style.height = xtermScreenHeight + 'px';
    }
  }
}

function reconnectTerminal(container, tabId, term, status) {
  const url = wsUrl(container.socket, container.name);
  const ws = new WebSocket(url);
  ws.binaryType = 'arraybuffer';
  terms[tabId].ws = ws;
  ws.onopen = () => { status.textContent = 'connected'; status.style.color = 'var(--chip-run-txt)'; term.write('\r\n[reconnected to ' + escapeHtml(container.name) + ' shell]\r\n\r\n'); fitTerminal(termDiv, term); };
  ws.onclose = () => { status.textContent = 'disconnected'; status.style.color = 'var(--chip-stop-txt)'; term.write('\n[disconnected]\n'); };
  ws.onerror = () => { status.textContent = 'connection failed'; status.style.color = 'var(--chip-stop-txt)'; term.write('\n[connection failed]\n'); };
  ws.onmessage = (ev) => {
    let data = ev.data;
    if (data instanceof ArrayBuffer) data = new Uint8Array(data);
    else if (typeof data === 'string') data = new TextEncoder().encode(data);
    term.write(new TextDecoder().decode(data));
  };
  term.onData((d) => {
    if (terms[tabId] && terms[tabId].ws && terms[tabId].ws.readyState === WebSocket.OPEN) terms[tabId].ws.send(d);
  });
}

function resizeCharts() {
  chartInstances.forEach(ci => {
    const w = ci.wrap.clientWidth || 600;
    if (ci.u && typeof ci.u.setSize === 'function') {
      ci.u.setSize({ width: w, height: 200 });
    }
  });
}

// Size views to fill viewport below nav (window.innerHeight - 44px nav)
function layoutViews() {
  const termDiv = document.querySelector('[id^="terminal-"]');
  if (termDiv) {
    termDiv.offsetHeight;
    const tabId = termDiv.id.replace('terminal-', '');
    const t = terms[tabId];
    if (t && t.term) fitTerminal(termDiv, t.term);
  }
}


function runSelfTests() {
  const results = [];
  function check(name, cond) { results.push({name, pass: !!cond}); }
  check('xterm loaded', typeof Terminal !== 'undefined');
  check('uPlot loaded', typeof uPlot !== 'undefined');

  // Verify logs endpoint responds
  fetch('/api/logs/private/docker-portal')
    .then(r => { check('logs endpoint 200', r.status === 200); return r.text(); })
    .then(t => { check('logs has content', t.length > 0); })
    .catch(() => { check('logs endpoint 200', false); });

  // Verify containers endpoint
  fetch('/api/containers')
    .then(r => r.json())
    .then(d => {
      check('containers endpoint', d.containers && d.containers.length > 0);
      if (d.containers.length > 0) {
        check('container has name', !!d.containers[0].name);
        check('container has socket', !!d.containers[0].socket);
        check('container has has_web field', 'has_web' in d.containers[0]);
        check('container has published_ports field', 'published_ports' in d.containers[0]);
        check('container has ingress_host field', 'ingress_host' in d.containers[0]);
      }
    })
    .catch(() => { check('containers endpoint', false); });

  // Print results to console
  console.group('Portal self-tests');
  results.forEach(r => console.log((r.pass ? 'OK' : 'FAIL') + ' ' + r.name));
  console.groupEnd();

  const failed = results.filter(r => !r.pass);
  if (failed.length > 0) {
    const msg = failed.map(r => 'FAIL ' + r.name).join('\n');
    console.error('Self-test failures:\n' + msg);
  }
}

function initApp() {
  layoutViews();
  window.addEventListener('resize', () => {
    layoutViews();
    resizeCharts();
    if (typeof xtermScreenHeight !== 'undefined' && xtermScreenHeight > 0) {
      syncLogsBodyHeight();
    }
  });

  loadData().catch(e => lifecycleNotice('Inventory failed: ' + e.message, true));
  // Periodic stats refresh (current CPU/mem usage) — only on All containers tab
  setInterval(() => { if (resourcePolling && !document.hidden) fetchStats(); }, 5000);
  // Periodic chart data refresh — only when metrics tab is active
  setInterval(refreshCharts, 10000);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initApp);
} else {
  initApp();
}
