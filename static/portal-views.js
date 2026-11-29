// View builders: metrics, web, logs, terminal, all, placeholder

function buildMetricsView(container, tabId, parent) {
  if (window.__buildingMetrics) return;
  window.__buildingMetrics = true;
  const card = document.createElement('div');
  card.className = 'card metrics-card';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';
  card.style.flex = '1';
  card.style.minHeight = '0';
  card.style.overflow = 'hidden';
  const header = document.createElement('div');
  header.className = 'card-header';
  header.innerHTML = `<div>${container.name} <span class="chip ${container.state}">${container.state}</span> <span class="mono-small">${escapeHtml(container.socket)}</span> <span class="mono-small">${escapeHtml(container.image)}</span></div>
    <div class="btn-toolbar"><button class="btn primary" style="padding:3px 8px;font-size:12px;" onclick="loadData()">↻ refresh</button></div>`;
  card.appendChild(header);

  const root = document.createElement('div');
  root.id = 'uplot-root';
  root.style.flex = '1';
  root.style.minHeight = '0';
  root.style.overflow = 'auto';
  card.appendChild(root);

  const socket = container.socket || 'private';
  const cname = container.name;
  const isScout = cname === 'docker-portal';
  const port = isScout ? 9099 : container.prometheus_port;
  const path = isScout ? '/metrics' : (container.prometheus_path || '/metrics');

  (async () => {
    try {
      if (!port) throw new Error('Metrics port is not configured');
      const url = `/proxy/socket/${encodeURIComponent(socket)}/${encodeURIComponent(cname)}/${encodeURIComponent(port)}${path}`;
      const response = await fetch(url);
      if (!response.ok) throw new Error(`Metrics request failed: ${response.status}`);
      const parsed = parsePrometheusText(await response.text());
      const metrics = {};
      const resourceMetrics = new Set([
        'cpu_usage_percent', 'memory_usage_bytes',
        'network_receive_bytes_total', 'network_transmit_bytes_total',
        'container_uptime_seconds',
      ]);

      for (const [metricName, samples] of Object.entries(parsed.metrics)) {
        // Scout's aggregate resource samples carry container/socket labels. Scope
        // those to the selected row while preserving application metrics as-is.
        const selected = resourceMetrics.has(metricName)
          ? samples.filter(sample => sample.labels.container === cname && sample.labels.socket === socket)
          : samples;
        if (selected.length) metrics[metricName] = selected;
      }

      if (Object.keys(metrics).length) {
        buildChartsFromParsed(metrics, cname, socket, port, path, root, tabId);
        // Seed each chart immediately instead of waiting for the global poll timer.
        refreshCharts();
      } else {
        root.innerHTML = '<div style="color:var(--muted);padding:20px 0;text-align:center;">No metrics available for this container.</div>';
      }
    } catch (e) {
      root.innerHTML = `<div class="note">${escapeHtml(e.message || 'No metrics available')}</div>`;
    }
  })();

  window.__buildingMetrics = false;
  if (parent) parent.appendChild(card);
  return card;
}

function buildTerminalView(container, tabId, parent) {
  const card = document.createElement('div');
  card.className = 'term-card';

  const header = document.createElement('div');
  header.className = 'term-header';
  const existing = terms[tabId];
  const statusText = existing && existing.ws && existing.ws.readyState === WebSocket.OPEN ? 'connected' : 'connecting…';
  const statusColor = existing && existing.ws && existing.ws.readyState === WebSocket.OPEN ? 'var(--chip-run-txt)' : 'var(--muted)';
  header.innerHTML = `<div style="display:flex;align-items:center;gap:8px;">${ICON.exec} ${escapeHtml(container.name)} <span class="mono-small">${escapeHtml(container.socket)}</span></div>
    <div class="term-status" id="term-status-${tabId}" style="color:${statusColor}">${statusText}</div>`;
  card.appendChild(header);

  const body = document.createElement('div');
  body.className = 'term-body';
  const termDiv = document.createElement('div');
  termDiv.id = 'terminal-' + tabId;
  body.appendChild(termDiv);
  card.appendChild(body);

  if (parent) parent.appendChild(card);

  const status = document.getElementById('term-status-' + tabId);

  if (existing && existing.term) {
    const term = existing.term;
    try { term.open(termDiv); } catch (e) {}
    term.focus();
    requestAnimationFrame(() => fitTerminal(termDiv, term));
    if (existing.ws && existing.ws.readyState === WebSocket.OPEN) {
      status.textContent = 'connected';
      status.style.color = 'var(--chip-run-txt)';
    } else {
      status.textContent = 'reconnecting…';
      status.style.color = 'var(--muted)';
      reconnectTerminal(container, tabId, term, status);
    }
  } else {
    initTerminal(container, tabId, termDiv, status);
  }

  return card;
}

function initTerminal(container, tabId, termDiv, status) {
  if (typeof Terminal === 'undefined') {
    setTimeout(() => initTerminal(container, tabId, termDiv, status), 100);
    return;
  }
  const term = new Terminal({ cursorBlink: true, fontSize: 13, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', theme: { background: '#000000' } });
  term.open(termDiv);
  term.focus();
  requestAnimationFrame(() => fitTerminal(termDiv, term));

  terms[tabId] = { term, ws: null, containerName: container.name, socket: container.socket };

  const url = wsUrl(container.socket, container.name);
  const ws = new WebSocket(url);
  ws.binaryType = 'arraybuffer';
  terms[tabId].ws = ws;
  ws.onopen = () => { status.textContent = 'connected'; status.style.color = 'var(--chip-run-txt)'; term.write('\r\n[connected to ' + escapeHtml(container.name) + ' shell on ' + escapeHtml(container.socket) + ']\r\n\r\n'); fitTerminal(termDiv, term); };
  ws.onclose = () => { status.textContent = 'disconnected'; status.style.color = 'var(--chip-stop-txt)'; term.write('\n[disconnected]\n'); };
  ws.onerror = () => { status.textContent = 'connection failed'; status.style.color = 'var(--chip-stop-txt)'; term.write('\n[connection failed — is websockets enabled on the server?]\n'); };
  ws.onmessage = (ev) => {
    let data = ev.data;
    if (data instanceof ArrayBuffer) data = new Uint8Array(data);
    else if (typeof data === 'string') data = new TextEncoder().encode(data);
    term.write(new TextDecoder().decode(data));
  };
  term.onData((d) => {
    if (terms[tabId] && terms[tabId].ws && terms[tabId].ws.readyState === WebSocket.OPEN) terms[tabId].ws.send(d);
  });
  window.addEventListener('resize', () => { if (terms[tabId]) fitTerminal(termDiv, terms[tabId].term); });
}
