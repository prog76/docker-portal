// Lifecycle mutations use POST and are never automatically retried.
export function containerKey(socket, name) {
  return JSON.stringify([socket, name]);
}

export function expectedState(action, current, previous) {
  if (!current) return false;
  if (action === 'start') return current.state === 'running';
  if (action === 'stop') return current.state === 'exited' || current.state === 'stopped';
  if (action === 'restart') {
    return current.state === 'running' && !!current.started_at &&
      !!previous?.started_at && current.started_at !== previous.started_at;
  }
  return false;
}

export async function performLifecycle({socket, container, action, before, refresh,
  request = globalThis.fetch, pause = ms => new Promise(resolve => setTimeout(resolve, ms)),
  attempts = 12}) {
  if (!['start', 'stop', 'restart'].includes(action)) throw new Error('Invalid action');
  const path = '/api/container/' + encodeURIComponent(socket) + '/' +
    encodeURIComponent(container) + '/' + action;
  let response;
  try {
    response = await request(path, {method: 'POST', signal: AbortSignal.timeout(35000)});
  } catch (e) {
    throw new Error('Request interrupted; outcome unknown. Refresh before retrying. ' + e.message);
  }
  if (!response.ok) throw new Error('HTTP ' + response.status + ': ' + (await response.text()).slice(0, 300));
  for (let i = 0; i < attempts; i++) {
    if (i) await pause(1000);
    const list = await refresh();
    const current = list.find(c => c.socket === socket && c.name === container);
    if (expectedState(action, current, before)) return current;
    // Older inventories may omit timestamps. Do not claim a restart was verified.
  }
  throw new Error('Action accepted, but the resulting state could not be verified. Refresh before retrying.');
}
