// Shared helpers: DOM building, formatting, tooltip, toasts and dialogs.

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const NS = 'http://www.w3.org/2000/svg';
export const MINUS = '−';
export const INK = '#16181B';
export const SPY = '#8F8C86';

// Eight series colours, validated as an adjacent categorical set. A strategy
// keeps its slot for life, so its colour never changes when others are added
// or removed.
export const PALETTE = ['#2A78D6', '#EB6834', '#1BAF7A', '#EDA100', '#E87BA4', '#008300', '#4A3AA7', '#E34948'];
export const slotColor = (slot) => PALETTE[((slot ?? 0) % 8 + 8) % 8];

export function el(tag, attrs = {}, ...kids) {
  const n = tag.startsWith('svg:') ? document.createElementNS(NS, tag.slice(4)) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'text') n.textContent = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
    else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
    else if (v === true) n.setAttribute(k, '');
    else n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) n.append(kid);
  return n;
}
export const svgEl = (tag, attrs) => el('svg:' + tag, attrs);

// ---------- formatting ----------
export const sign = (v) => (v < 0 ? MINUS : '');
export const pct = (v, d = 1, plus = false) => (v == null || !isFinite(v) ? '—' : (plus && v > 0 ? '+' : sign(v)) + Math.abs(v * 100).toFixed(d) + '%');
export const num = (v, d = 2) => (v == null || !isFinite(v) ? '—' : sign(v) + Math.abs(v).toFixed(d));
export const money = (v, d = 0) => (v == null || !isFinite(v) ? '—' : sign(v) + '$' + Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d }));
export const signedMoney = (v, d = 0) => (v == null || !isFinite(v) ? '—' : (v > 0 ? '+' : '') + money(v, d));
export const price = (v) => (v == null || !isFinite(v) ? '—' : '$' + v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: v < 1 ? 4 : 2 }));
export const moneyK = (v) => '$' + (v / 1000).toFixed(v >= 1e6 ? 0 : 1) + 'k';
export const asDate = (s) => new Date(s + 'T00:00:00');
export const fmtDate = (s, o = {}) => asDate(s).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', ...o });
export const fmtMonth = (s) => asDate(s).toLocaleDateString('en-US', { month: 'short', year: 'numeric' });
export const fmtTime = (iso, o = {}) => (iso ? new Date(iso).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', ...o }) : '—');
export const fmtET = (iso, o = {}) => (iso ? new Date(iso).toLocaleString('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', ...o }) + ' ET' : '—');
export function duration(ms) {
  if (ms == null) return '—';
  const s = Math.max(0, Math.round(ms / 1000));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${String(r).padStart(2, '0')}s`;
  return `${r}s`;
}
export function ago(iso) {
  if (!iso) return '—';
  const ms = Date.now() - new Date(iso).getTime();
  return ms < 45_000 ? 'just now' : duration(ms) + ' ago';
}

// ---------- tooltip ----------
let tipEl;
export function showTip(html, x, y) {
  tipEl ??= $('#tip');
  tipEl.innerHTML = html;
  tipEl.hidden = false;
  const r = tipEl.getBoundingClientRect();
  let left = x + 16;
  if (left + r.width > window.innerWidth - 8) left = x - r.width - 16;
  const top = Math.min(Math.max(8, y - r.height / 2), window.innerHeight - r.height - 8);
  tipEl.style.left = left + 'px';
  tipEl.style.top = top + 'px';
}
export const hideTip = () => { if (tipEl) tipEl.hidden = true; };

// ---------- toasts ----------
export function toast(message, level = 'info') {
  let box = $('#toasts');
  if (!box) { box = el('div', { id: 'toasts', 'aria-live': 'polite' }); document.body.append(box); }
  const t = el('div', { class: `toast ${level}` }, el('i', { class: `sdot ${level}` }), el('span', { text: message }));
  box.append(t);
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 300); }, level === 'error' ? 7000 : 3500);
}

// ---------- dialogs ----------
// Resolves with the form's values (an object) on confirm, or null on cancel.
export function dialog({ title, body = [], confirm = 'Confirm', danger = false, wide = false, onOpen } = {}) {
  return new Promise((resolve) => {
    const form = el('form', { method: 'dialog', class: 'dlg-form' },
      el('h2', { text: title }),
      el('div', { class: 'dlg-body' }, body),
      el('div', { class: 'dlg-actions' },
        el('button', { type: 'button', class: 'btn ghost', value: 'cancel', text: 'Cancel', onclick: () => d.close('cancel') }),
        el('button', { type: 'submit', class: `btn ${danger ? 'danger' : 'primary'}`, value: 'ok', text: confirm })));
    const d = el('dialog', { class: `glass dlg${wide ? ' wide' : ''}` }, form);
    document.body.append(d);
    d.addEventListener('close', () => {
      const ok = d.returnValue === 'ok';
      const values = {};
      if (ok) for (const inp of form.querySelectorAll('[name]')) {
        if (inp.type === 'checkbox') values[inp.name] = inp.checked;
        else if (inp.type === 'number') values[inp.name] = inp.value === '' ? null : Number(inp.value);
        else values[inp.name] = inp.value;
      }
      d.remove();
      resolve(ok ? values : null);
    });
    form.addEventListener('submit', (e) => {
      if (!form.checkValidity()) { e.preventDefault(); form.reportValidity(); }
    });
    d.showModal();
    onOpen?.(d);
  });
}

export function field(label, input, help) {
  return el('label', { class: 'field' }, el('span', { class: 'fl', text: label }), input, help ? el('span', { class: 'fh', text: help }) : null);
}

export function statusChip(level, text) {
  // Status colours always come with a label, never colour alone.
  return el('span', { class: `chip ${level}` }, el('i', { class: `sdot ${level}` }), text);
}
