// Talks to the local service (python -m tradenexus serve). The page carries a
// per-session token in a meta tag; without it we're in static backtest mode.

const token = document.querySelector('meta[name="tnx-token"]')?.content || '';
export const live = Boolean(token);

export async function api(path, { method = 'GET', body } = {}) {
  const res = await fetch('/api/' + path, {
    method,
    cache: 'no-store',
    headers: { 'X-TNX-Token': token, ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error(data?.error || `Request failed (${res.status})`);
  return data;
}
