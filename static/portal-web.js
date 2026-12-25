// Web endpoints are explicit when available. Legacy ingress fields remain supported.
export function resolveWebEndpoints(container) {
  const fallbackHost = container.ingress_host ||
    (container.socket === 'public' ? 'vdi-ls' : 'vdi-docker');
  const explicit = Array.isArray(container.web_endpoints) ? container.web_endpoints : [];
  const entries = explicit.length ? explicit :
    (container.has_web ? (container.published_ports || []).map(port => ({port})) : []);
  const seen = new Set();
  return entries.flatMap(entry => {
    try {
      const port = Number(entry.port);
      if (!Number.isInteger(port) || port < 1 || port > 65535) return [];
      const host = entry.host || fallbackHost;
      const path = entry.path || '/';
      if (!path.startsWith('/') || path.startsWith('//')) return [];
      const url = new URL('http://' + host + ':' + port + path);
      if (url.username || url.password || seen.has(url.href)) return [];
      seen.add(url.href);
      return [{label: entry.name || (container.name + ' · ' + port), url: url.href}];
    } catch { return []; }
  });
}

export function mountWebView(container, tabId, parent) {
  const endpoints = resolveWebEndpoints(container);
  const card = document.createElement('div');
  card.className = 'web-card';
  card.style.cssText = 'height:100%;display:flex;flex-direction:column;min-height:0';
  parent.appendChild(card);
  const toolbar = document.createElement('div');
  toolbar.className = 'card-header';
  const title = document.createElement('span');
  title.textContent = container.name;
  toolbar.appendChild(title);
  card.appendChild(toolbar);
  if (!endpoints.length) {
    const msg = document.createElement('div');
    msg.className = 'placeholder';
    msg.textContent = 'No web endpoint configured.';
    card.appendChild(msg);
    return;
  }
  const actions = document.createElement('div');
  actions.className = 'btn-toolbar';
  const select = document.createElement('select');
  select.setAttribute('aria-label', 'Web endpoint');
  endpoints.forEach((endpoint, i) => {
    const option = document.createElement('option');
    option.value = String(i);
    option.textContent = endpoint.label;
    select.appendChild(option);
  });
  if (endpoints.length > 1) actions.appendChild(select);
  const frame = document.createElement('iframe');
  frame.className = 'web-frame';
  frame.id = 'web-frame-' + tabId;
  frame.title = container.name;
  frame.setAttribute('sandbox', 'allow-same-origin allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals');
  const current = () => endpoints[Number(select.value) || 0].url;
  const button = (label, fn) => {
    const b = document.createElement('button');
    b.className = 'btn btn-sm';
    b.textContent = label;
    b.onclick = fn;
    actions.appendChild(b);
  };
  button('↻ Reload', () => { frame.src = current(); });
  button('↗ Open', () => window.open(current(), '_blank', 'noopener'));
  select.onchange = () => { frame.src = current(); };
  toolbar.appendChild(actions);
  frame.src = current();
  card.appendChild(frame);
}
