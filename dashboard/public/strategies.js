// The Strategies view when the live service is running: see, add, edit,
// switch off, reset and remove the strategies the bot uses.
import { api } from './api.js';
import { runBacktest, setStrategySlots } from './live.js';
import { $, dialog, el, field, slotColor, statusChip, toast } from './ui.js';

let info = null; // /api/strategies
let jobs = {};

const PARAM_HELP = {
  fast: 'Fast moving-average length (days)', slow: 'Slow moving-average length (days)',
  rsi_n: 'RSI length (days)', entry: 'Entry level / lookback', exit: 'Exit level / lookback',
  max_hold: 'Longest hold (days)', train_window: 'Training window (days)', retrain_every: 'Retrain every (days)',
  horizon: 'Prediction horizon (days)', threshold: 'Signal threshold', l2: 'Regularisation',
  signal: 'Signal-line length (days)', trend: 'Trend filter average (days)', n: 'Band length (days)',
  k: 'Band width (standard deviations)', lookback: 'Lookback (days)', skip: 'Skip most recent (days)',
};

function paramInputs(defaults, values, kinds = {}) {
  return el('div', { class: 'grid-fields' }, Object.entries(defaults).map(([k, d]) => {
    const isInt = kinds[k] === 'int';
    return field(k, el('input', { type: 'number', name: 'p:' + k, value: values[k] ?? d, step: isInt ? 1 : 'any', required: true }),
      `${PARAM_HELP[k] ?? ''}${PARAM_HELP[k] ? ' · ' : ''}default ${d}`);
  }));
}

function collectParams(values) {
  const params = {};
  for (const [k, v] of Object.entries(values)) if (k.startsWith('p:')) params[k.slice(2)] = v;
  return params;
}

async function addStrategy() {
  if (info.strategies.length >= info.max) return toast(`The bot supports up to ${info.max} strategies. Remove one first.`, 'error');
  const typeSel = el('select', { name: 'type' }, info.catalog.map((c) => el('option', { value: c.type, text: c.title + (c.builtin ? '' : ' (custom)') })));
  const desc = el('p', { class: 'sub' });
  const params = el('div');
  const sync = () => {
    const c = info.catalog.find((x) => x.type === typeSel.value);
    desc.textContent = c.description;
    params.replaceChildren(paramInputs(c.defaults, {}, c.kinds));
  };
  typeSel.addEventListener('change', sync);
  sync();
  const v = await dialog({
    title: 'Add a strategy', confirm: 'Add strategy', wide: true,
    body: [
      el('div', { class: 'grid-fields' }, field('Type', typeSel), field('Name (optional)', el('input', { name: 'label', maxlength: 40, placeholder: 'e.g. Fast trend' }))),
      desc,
      el('h3', { text: 'Settings' }), params,
      el('label', { class: 'check' }, el('input', { type: 'checkbox', name: 'enabled', checked: true }), el('span', { text: 'Switch it on now' })),
      el('p', { class: 'sub', text: 'It starts with a small weight and earns more only if its recent results are good. Backtest the new set before trading it.' }),
    ],
  });
  if (!v) return;
  try {
    const spec = await api('strategies', { method: 'POST', body: { type: v.type, label: v.label, enabled: v.enabled, params: collectParams(v) } });
    toast(`Added ${spec.label || spec.id}`);
    load();
  } catch (e) { toast(e.message, 'error'); }
}

async function edit(s) {
  const v = await dialog({
    title: `Edit ${s.title}`, confirm: 'Save', wide: true,
    body: [
      field('Name', el('input', { name: 'label', value: s.label, maxlength: 40, placeholder: s.type_title })),
      el('h3', { text: 'Settings' }), paramInputs(s.defaults, s.effective, s.kinds),
      Object.keys(s.tuned).length ? el('p', { class: 'sub', text: 'Saving replaces the values learning found; learning may tune them again later.' }) : null,
    ],
  });
  if (!v) return;
  const changed = {};
  const params = collectParams(v);
  for (const [k, val] of Object.entries(params)) if (val !== s.defaults[k]) changed[k] = val;
  try {
    await api(`strategies/${s.id}`, { method: 'PATCH', body: { label: v.label, params: changed } });
    toast('Saved');
    load();
  } catch (e) { toast(e.message, 'error'); }
}

async function call(path, method, body, ok) {
  try { await api(path, { method, body }); if (ok) toast(ok); load(); } catch (e) { toast(e.message, 'error'); }
}

function card(s) {
  const tunedKeys = Object.keys(s.tuned || {});
  const toggle = el('label', { class: 'switch', title: s.enabled ? 'Switch off' : 'Switch on' },
    el('input', { type: 'checkbox', checked: s.enabled, 'aria-label': `${s.title} on`, onchange: (e) => call(`strategies/${s.id}`, 'PATCH', { enabled: e.target.checked }, e.target.checked ? `${s.title} on` : `${s.title} off`) }),
    el('i'));
  const menu = el('details', { class: 'menu' }, el('summary', { class: 'btn ghost sm' }, 'Edit'),
    el('div', { class: 'menu-list glass' },
      el('button', { class: 'btn item', onclick: () => edit(s) }, 'Change settings…'),
      el('button', { class: 'btn item', onclick: () => call(`strategies/${s.id}/reset`, 'POST', {}, 'Back to defaults') }, 'Reset to defaults'),
      el('button', { class: 'btn item danger-text', onclick: async () => {
        const ok = await dialog({ title: `Remove ${s.title}?`, danger: true, confirm: 'Remove', body: [el('p', { text: 'Its settings and track record are dropped. Revert can bring the factory strategies back.' })] });
        if (ok) call(`strategies/${s.id}`, 'DELETE', undefined, 'Removed');
      } }, 'Remove…')));
  menu.addEventListener('click', (e) => { if (e.target.closest('.menu-list button')) menu.open = false; });
  return el('article', { class: `glass panel scard${s.enabled ? '' : ' off'}` },
    el('div', { class: 'top' }, el('i', { class: 'sw', style: { background: slotColor(s.slot) } }),
      el('div', {}, el('h2', { text: s.title }), s.label ? el('div', { class: 'sub', text: s.type_title }) : null),
      el('div', { class: 'top-actions' }, menu, toggle)),
    el('p', { class: 'desc', text: s.description }),
    el('table', { class: 'table' },
      el('thead', {}, el('tr', {}, el('th', { text: 'Setting' }), el('th', { class: 'num', text: 'Default' }), el('th', { class: 'num', text: 'Now' }))),
      el('tbody', {}, Object.keys(s.defaults).map((k) => el('tr', {},
        el('td', { class: 'mono', text: k }),
        el('td', { class: 'num', text: String(s.defaults[k]) }),
        el('td', { class: 'num', style: s.effective[k] !== s.defaults[k] ? { fontWeight: 500 } : {} },
          String(s.effective[k]), tunedKeys.includes(k) && s.tuned[k] !== s.defaults[k] ? el('span', { class: 'mini', text: ' tuned' }) : null))))),
    el('div', { class: 'chips' },
      s.enabled ? null : statusChip('neutral', 'Off'),
      s.paused_until ? statusChip('warning', `Paused by AI review until ${s.paused_until}`) : null,
      tunedKeys.length ? statusChip('good', 'Tuned by learning') : null));
}

async function switchPreset(p) {
  const ok = await dialog({
    title: `Switch to ${p.title}?`, confirm: 'Switch',
    body: [el('p', { text: p.description }),
      el('p', { class: 'sub', text: 'Your current strategies and sizing are saved as a snapshot first (More → Restore a snapshot on the Live tab undoes this). Positions are adjusted at the next check.' })],
  });
  if (ok) call(`presets/${p.name}`, 'POST', {}, `Switched to ${p.title}`);
}

function presetBar() {
  if (!info.presets?.length) return null;
  return el('div', { class: 'presets' },
    el('span', { class: 'sub', text: 'Setup' }),
    el('div', { class: 'seg', role: 'group', 'aria-label': 'Strategy setup' },
      info.presets.map((p) => el('button', {
        'aria-pressed': String(info.preset === p.name), title: p.description,
        onclick: () => (info.preset === p.name ? null : switchPreset(p)),
      }, p.title)),
      info.preset ? null : el('button', { 'aria-pressed': 'true', disabled: true }, 'Custom')));
}

function render() {
  const enabled = info.strategies.filter((s) => s.enabled).length;
  const bt = jobs.backtest;
  $('#strategies-head').replaceChildren(
    el('div', {}, el('h2', { text: 'Strategies' }),
      el('p', { class: 'sub', text: `${info.strategies.length} configured, ${enabled} on · up to ${info.max} · the ensemble moves money toward whichever are working` })),
    presetBar(),
    el('div', { class: 'ctl-actions' },
      bt?.status === 'running' ? el('span', { class: 'sub', text: 'Backtest running…' })
        : bt?.status ? el('span', { class: 'sub', text: bt.message }) : null,
      el('button', { class: 'btn ghost', onclick: runBacktest, disabled: bt?.status === 'running' }, 'Backtest this set'),
      el('button', { class: 'btn primary', onclick: addStrategy }, 'Add strategy')));
  $('#strategy-cards').replaceChildren(...info.strategies.map(card));
  const probs = info.plugin_problems || [];
  $('#strategies-foot').replaceChildren(...[
    probs.length ? el('div', { class: 'glass panel' }, statusChip('warning', 'Custom strategy problems'),
      el('ul', { class: 'sub' }, probs.map((p) => el('li', { text: p })))) : null,
    el('div', { class: 'glass panel howto' },
      el('h2', { text: 'Write your own strategy' }),
      el('p', { class: 'sub' }, 'Copy ', el('code', { text: 'custom_strategies/_template.py' }), ' to a new file in that folder, edit it, and restart the service. It then appears under Add strategy. Every strategy is checked for look-ahead in ',
        el('code', { text: 'pytest' }), ' and given a test run before it can be added.'))].filter(Boolean));
}

export async function load() {
  try {
    info = await api('strategies');
    setStrategySlots(info.strategies);
    render();
  } catch (e) { toast(e.message, 'error'); }
}

export function initStrategies() {
  document.addEventListener('tnx:status', (e) => {
    const before = jobs.backtest?.status;
    jobs = e.detail.jobs || {};
    if (info && before !== jobs.backtest?.status) render();
  });
  load();
}
