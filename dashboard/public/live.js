// The Live view: supervise and control the running bot.
import { api } from './api.js';
import {
  $, ago, dialog, duration, el, field, fmtET, fmtTime, money, num, pct, price, signedMoney, slotColor, statusChip, toast,
} from './ui.js';

let S = null; // latest /api/status
let slots = {}; // strategy id -> {slot, title}
let lastEvent = 0;
let failures = 0;
const feedItems = [];

export function setStrategySlots(list) {
  slots = Object.fromEntries(list.map((s) => [s.id, { slot: s.slot, title: s.title }]));
}

// ---------- actions ----------
async function act(fn, ok) {
  try {
    const out = await fn();
    if (ok) toast(ok);
    await refresh();
    return out;
  } catch (e) {
    toast(e.message, 'error');
    return null;
  }
}

async function startTrading(mode) {
  const c = S.controls;
  const paper = S.service.paper;
  const body = [
    el('p', { text: mode === 'watch'
      ? 'The bot will follow live prices and log the orders it would place, without sending any.'
      : paper ? 'The bot will place real orders on your Alpaca paper account (simulated money).'
        : 'LIVE TRADING IS UNLOCKED. The bot will place orders with real money.' }),
    el('dl', { class: 'facts' },
      el('dt', { text: 'Budget' }), el('dd', { text: money(c.capital_usd) }),
      el('dt', { text: 'Max per order' }), el('dd', { text: money(c.max_order_usd) }),
      el('dt', { text: 'Max per symbol' }), el('dd', { text: pct(c.max_position_pct, 0) + ' of budget' }),
      el('dt', { text: 'Decides' }), el('dd', { text: c.schedule === 'intraday' ? `every ${c.interval_minutes} min while the market is open` : `once, ${c.close_check_minutes} min before the close (plus a follow-up for unfilled orders)` }),
      el('dt', { text: 'Orders' }), el('dd', { text: c.order_type === 'limit' ? `limit, ${c.limit_collar_bps} bps through the live price` : 'market' })),
    S.market.is_open ? null : el('p', { class: 'sub', text: `The market is closed. The first check runs after the open (${fmtET(S.market.next_open, { weekday: 'short' })}).` }),
  ];
  if (!paper && mode === 'paper') body.unshift(statusChip('critical', 'Real money'));
  const ok = await dialog({ title: mode === 'watch' ? 'Start watching?' : paper ? 'Start paper trading?' : 'Start LIVE trading?',
    body, confirm: mode === 'watch' ? 'Start watching' : 'Start trading', danger: !paper && mode === 'paper' });
  if (ok) act(() => api('trading/start', { method: 'POST', body: { mode } }), mode === 'watch' ? 'Watching started' : 'Trading started');
}

async function openSettings() {
  const c = S.controls;
  const n = (name, value, min, max, step = 1) => el('input', { type: 'number', name, value, min, max, step, required: true });
  const sel = (name, value, opts) => el('select', { name }, opts.map(([v, t]) => el('option', { value: v, text: t, selected: v === value })));
  const chk = (name, value) => el('input', { type: 'checkbox', name, checked: value });
  const values = await dialog({
    title: 'Trade settings', confirm: 'Save', wide: true,
    body: [
      el('h3', { text: 'Money' }),
      el('div', { class: 'grid-fields' },
        field('Budget ($)', n('capital_usd', c.capital_usd, 0, 10_000_000, 100), 'The most the bot may have invested at once. It sizes every position as a share of this.'),
        field('Max per order ($)', n('max_order_usd', c.max_order_usd, 1, 10_000_000, 50), 'Bigger changes are split across later checks.'),
        field('Max per symbol (%)', n('max_position_pct', Math.round(c.max_position_pct * 100), 1, 100), 'Of the budget, for any one stock or ETF.'),
        field('Smallest order ($)', n('min_order_usd', c.min_order_usd, 0, 1_000_000, 10), 'Smaller adjustments are skipped (full exits always go).'),
        field('Max orders per day', n('max_orders_per_day', c.max_orders_per_day, 1, 1000), 'A hard stop on activity.')),
      el('h3', { text: 'Timing' }),
      el('div', { class: 'grid-fields' },
        field('When to decide', sel('schedule', c.schedule, [['near_close', 'Once, near the close (recommended)'], ['intraday', 'Through the day']]),
          'Near the close is what every backtest and accuracy test measured; unfilled orders get one follow-up pass. Prices are watched every 5 seconds either way.'),
        field('Every (minutes)', n('interval_minutes', c.interval_minutes, 1, 390), 'For through-the-day checks.'),
        field('Near-close check (minutes before)', n('close_check_minutes', c.close_check_minutes, 3, 120)),
        field('Wait after the open (minutes)', n('open_delay_minutes', c.open_delay_minutes, 0, 120), 'Skips the noisy first minutes.'),
        field('Stop before the close (minutes)', n('stop_before_close_minutes', c.stop_before_close_minutes, 0, 60)),
        field('Cooldown (minutes)', n('cooldown_minutes', c.cooldown_minutes, 0, 390), "Won't reverse a symbol it just traded, so signals near a threshold can't flip-flop.")),
      el('h3', { text: 'Orders' }),
      el('div', { class: 'grid-fields' },
        field('Order type', sel('order_type', c.order_type, [['limit', 'Limit (recommended)'], ['market', 'Market']])),
        field('Limit collar (bps)', n('limit_collar_bps', c.limit_collar_bps, 1, 200, 1), '10 bps = 0.10% through the live price. Unfilled orders are replaced at the next check.')),
      el('h3', { text: 'Sizing' }),
      el('label', { class: 'check' }, chk('size_by_active', c.size_by_active),
        el('span', { text: 'Spread the risk budget over the positions it actually picks (recommended for accurate mode)' })),
      el('div', { class: 'grid-fields' },
        field('Max for an index fund (%)', n('max_index_pct', Math.round(c.max_index_pct * 100), 1, 100),
          'SPY, QQQ, DIA, IWM… are diversified on their own, so they may exceed the per-symbol cap.'),
        field('Market filter', sel('regime_cut', String(c.regime_cut), [['1', 'Off'], ['0.5', 'Half exposure when SPY is below its 200-day average'], ['0', 'Cash when SPY is below its 200-day average']]),
          'Tested on 3 unseen years: it didn’t improve results, so it’s off by default.')),
      el('h3', { text: 'Automation' }),
      el('label', { class: 'check' }, chk('auto_learn', c.auto_learn), el('span', { text: 'Learn after every close (retune strategy settings)' })),
      el('label', { class: 'check' }, chk('resume_on_restart', c.resume_on_restart), el('span', { text: 'Resume trading automatically when the service restarts' })),
    ],
  });
  if (!values) return;
  values.max_position_pct = values.max_position_pct / 100;
  values.max_index_pct = values.max_index_pct / 100;
  values.regime_cut = Number(values.regime_cut);
  act(() => api('controls', { method: 'PUT', body: values }), 'Settings saved');
}

async function closeAll() {
  const managed = S.positions.filter((p) => p.managed && p.qty);
  const ok = await dialog({
    title: 'Close all positions?', danger: true, confirm: `Close ${managed.length} position${managed.length === 1 ? '' : 's'}`,
    body: [
      el('p', { text: 'Stops the bot, cancels its pending orders, and sells every position in its universe at market'
        + (S.market.is_open ? ' now.' : '. The market is closed, so the orders will fill at the next open.') }),
      managed.length ? el('p', { class: 'mono sub', text: managed.map((p) => `${p.symbol} ${p.qty}`).join(' · ') }) : el('p', { class: 'sub', text: 'There are no positions to close.' }),
      el('p', { class: 'sub', text: 'Positions outside the universe are left alone.' }),
    ],
  });
  if (ok) act(() => api('close-all', { method: 'POST', body: {} }), 'Closing positions');
}

async function toggleHalt() {
  const on = !S.trading.halted;
  if (on) {
    const ok = await dialog({ title: 'Halt and go to cash?', confirm: 'Halt', danger: true,
      body: [el('p', { text: 'At its next check the bot targets zero exposure and sells its positions (cooldowns are ignored). It keeps watching prices. Switch Halt off to resume normal targets.' })] });
    if (!ok) return;
  }
  act(() => api('halt', { method: 'POST', body: { on } }), on ? 'Halt is on' : 'Halt is off');
}

async function revert() {
  const chk = (name, checked, text) => el('label', { class: 'check' }, el('input', { type: 'checkbox', name, checked }), el('span', { text }));
  const v = await dialog({
    title: 'Revert to the original bot?', danger: true, confirm: 'Revert',
    body: [
      el('p', { text: 'A snapshot of the current setup is saved first, so you can undo this from More → Restore a snapshot.' }),
      chk('strategies', true, 'Strategies back to the factory four, with default settings (removes added ones)'),
      chk('learning', true, 'Forget AI risk changes and pauses; switch Halt off'),
      chk('controls', false, 'Trade settings back to defaults (budget, order sizes, timing)'),
      chk('peak', false, 'Treat current equity as the new peak (clears a drawdown halt)'),
    ],
  });
  if (v) act(() => api('revert', { method: 'POST', body: v }), 'Reverted');
}

async function restore() {
  const { snapshots } = await api('snapshots');
  if (!snapshots.length) return toast('No snapshots yet. One is saved every time you revert.');
  const v = await dialog({
    title: 'Restore a snapshot', confirm: 'Restore',
    body: [el('p', { text: 'Restores strategies, tuned settings, trade settings and AI review state. Current settings are snapshotted first.' }),
      field('Snapshot', el('select', { name: 'name' }, snapshots.map((s) => el('option', { value: s.name, text: s.name.replace('.json', '') }))))],
  });
  if (v) act(() => api(`snapshots/${encodeURIComponent(v.name)}/restore`, { method: 'POST', body: {} }), 'Restored');
}

async function runBacktest() {
  const v = await dialog({
    title: 'Backtest the current strategies', confirm: 'Run backtest',
    body: [el('p', { text: 'Replays daily prices through the full pipeline with the strategies you have configured now. It takes a minute or two and places no orders.' }),
      field('Years of history', el('input', { type: 'number', name: 'years', value: 6, min: 1, max: 10, required: true }))],
  });
  if (v) act(() => api('backtest', { method: 'POST', body: { years: v.years } }), 'Backtest started');
}
export { runBacktest };

// ---------- rendering ----------
function marketLine() {
  const m = S.market;
  if (!m || m.is_open == null) return 'Market status unavailable';
  const now = Date.now();
  return m.is_open
    ? `Market open · closes ${fmtET(m.next_close)} (in ${duration(new Date(m.next_close) - now)})`
    : `Market closed · opens ${fmtET(m.next_open, { weekday: 'short' })} (in ${duration(new Date(m.next_open) - now)})`;
}

function nextLine() {
  const t = S.trading;
  if (!t.running) return '';
  const label = t.schedule === 'near_close' ? 'Close check' : 'Next check';
  if (t.next_check) return `${label} ${fmtET(t.next_check)} (in ${duration(new Date(t.next_check) - Date.now())})`;
  if (!S.market.is_open) {
    return t.schedule === 'near_close'
      ? `Close check ${S.controls.close_check_minutes} min before the close` : 'Waiting for the open';
  }
  return 'Done for today';
}

// Only the clock text changes every second; rebuilding would close open menus.
function tickControl() {
  const m = $('#ctl-market'), n = $('#ctl-next');
  if (m) m.textContent = marketLine();
  if (n) n.textContent = nextLine();
}

function renderControl() {
  if ($('#control details.menu[open]')) return tickControl();
  const t = S.trading, paper = S.service.paper;
  let chip;
  if (!S.service.keys) chip = statusChip('critical', 'No Alpaca keys');
  else if (!t.running) chip = statusChip('neutral', 'Stopped');
  else if (t.mode === 'watch') chip = statusChip('neutral', 'Watching · no orders');
  else chip = paper ? statusChip('good', 'Paper trading') : statusChip('critical', 'LIVE trading · real money');
  const busy = (j) => S.jobs[j]?.status === 'running';
  const btn = (text, onclick, cls = 'ghost', extra = {}) => el('button', { class: `btn ${cls}`, onclick, ...extra }, text);
  const more = el('details', { class: 'menu' }, el('summary', { class: 'btn ghost' }, 'More'),
    el('div', { class: 'menu-list glass' },
      btn('Run a backtest…', runBacktest, 'item', { disabled: busy('backtest') || !S.service.keys }),
      btn('Restore a snapshot…', restore, 'item'),
      btn('Revert to the original bot…', revert, 'item', { disabled: t.running, title: t.running ? 'Stop the bot first' : null }),
      btn('Close all positions…', closeAll, 'item danger-text', { disabled: !S.service.keys }),
      document.querySelector('meta[name="tnx-auth"]')?.content === 'password'
        ? btn('Sign out', async () => { await fetch('/logout', { method: 'POST' }); location.href = '/login'; }, 'item') : null));
  more.addEventListener('click', (e) => { if (e.target.closest('.menu-list button')) more.open = false; });

  // Watchdog: worst problems first, always with words (never colour alone).
  const h = S.health || { level: 'ok', issues: [] };
  const problems = h.issues.filter((i) => i.level !== 'info');
  const healthChip = h.level === 'ok' ? statusChip('good', 'Healthy')
    : statusChip(h.level === 'critical' ? 'critical' : 'warning',
      `${problems.length} ${h.level === 'critical' ? 'problem' : 'warning'}${problems.length === 1 ? '' : 's'}`);
  healthChip.title = h.issues.map((i) => `${i.level}: ${i.message}`).join('\n') || 'No problems found';

  const left = el('div', { class: 'ctl-status' },
    el('div', { class: 'ctl-line' }, chip, healthChip,
      t.halted ? statusChip('serious', 'Halt on · going to cash') : null,
      S.service.paper ? null : statusChip('critical', 'Live money unlocked')),
    el('div', { class: 'ctl-sub' }, el('span', { id: 'ctl-market', text: marketLine() }), t.running ? el('span', { id: 'ctl-next', text: nextLine() }) : null,
      t.last_check ? el('span', { text: `Last check ${ago(t.last_check)}` }) : null),
    problems.length ? el('ul', { class: 'issues' }, problems.slice(0, 3).map((i) =>
      el('li', { class: i.level === 'critical' ? 'danger-text' : 'warn-text', text: i.message }))) : null);
  const right = el('div', { class: 'ctl-actions' },
    t.running
      ? [btn('Check now', () => act(() => api('trading/check', { method: 'POST', body: {} }), 'Checking now'), 'ghost', { disabled: !S.market.is_open }),
        btn('Stop', () => act(() => api('trading/stop', { method: 'POST', body: {} }), 'Stopped'), 'dark')]
      : [btn('Watch only', () => startTrading('watch'), 'ghost', { disabled: !S.service.keys }),
        btn(paper ? 'Start paper trading' : 'Start LIVE trading', () => startTrading('paper'), paper ? 'primary' : 'danger', { disabled: !S.service.keys })],
    btn(busy('learn') ? 'Learning…' : 'Learn now', () => act(() => api('learn', { method: 'POST', body: {} }), 'Learning started'), 'ghost',
      { disabled: busy('learn') || !S.history.loaded }),
    btn(t.halted ? 'Halt: on' : 'Halt', toggleHalt, t.halted ? 'warn' : 'ghost', { 'aria-pressed': String(t.halted) }),
    btn('Trade settings', openSettings, 'ghost'),
    more);
  $('#control').replaceChildren(left, right);
}

function kpi(title, value, sub, extra) {
  return el('div', { class: 'glass kpi' }, el('span', { class: 't', text: title }), el('b', { text: value }),
    sub ? el('span', { class: 'n', text: sub }) : null, extra);
}

function renderKpis() {
  const a = S.account;
  const d = S.decision;
  const botOrders = S.orders.filter((o) => o.bot);
  const fills = botOrders.filter((o) => o.status === 'filled').length;
  const dayPl = a && a.last_equity ? a.equity - a.last_equity : null;
  const budget = S.bot.budget || 0;
  const th = d?.throttle;
  $('#kpis').replaceChildren(
    kpi('Account equity', a ? money(a.equity) : '—', a ? `${signedMoney(dayPl)} today (${pct(dayPl / a.last_equity, 2, true)})` : 'Not connected'),
    kpi('Bot invested', money(S.bot.invested), `of ${money(budget)} budget`,
      el('div', { class: 'track' }, el('i', { style: { width: Math.min(100, budget ? (S.bot.invested / budget) * 100 : 0) + '%' } }))),
    kpi('Cash', a ? money(a.cash) : '—', a ? `${money(a.buying_power)} buying power` : ''),
    kpi('Risk level', th ? `×${th.multiplier.toFixed(2)}` : '—',
      th ? (th.reasons.length ? th.reasons.join('; ') : 'Normal exposure') : 'Set at the first check'),
    kpi('Bot orders today', `${botOrders.length}`, `${fills} filled · limit ${S.controls.max_orders_per_day}/day`));
}

function renderWatchlist() {
  const q = S.quotes || {};
  const pos = Object.fromEntries(S.positions.map((p) => [p.symbol, p]));
  const targets = S.decision?.targets || {};
  const budget = S.decision?.budget || S.bot.budget;
  const open = S.market.is_open;
  const rows = S.service.universe.map((sym) => ({ sym, q: q[sym], p: pos[sym], w: targets[sym] || 0 }))
    .sort((a, b) => (b.w - a.w) || ((b.p?.market_value || 0) - (a.p?.market_value || 0)) || a.sym.localeCompare(b.sym));
  $('#wl-sub').textContent = S.quotes_at
    ? `Live prices (${S.service.feed.toUpperCase()} feed), updated ${ago(S.quotes_at)} · targets from the last check`
    : 'Waiting for live prices';
  const cls = (v) => (v > 0 ? 'up' : v < 0 ? 'down' : '');
  $('#watchlist').replaceChildren(
    el('thead', {}, el('tr', {}, ['Symbol', 'Last', 'Today', 'Held', 'Value', 'Unrealized', 'Target'].map((h, i) => el('th', { class: i ? 'num' : '', text: h })))),
    el('tbody', {}, rows.map(({ sym, q: qq, p, w }) => {
      const stale = open && qq && Date.now() - new Date(qq.at) > 15 * 60_000;
      return el('tr', {},
        el('td', {}, el('b', { text: sym }), stale ? el('span', { class: 'mini warn-text', text: ' stale' }) : null),
        el('td', { class: 'num', text: price(qq?.price) }),
        el('td', { class: `num ${cls(qq?.change_pct)}`, text: pct(qq?.change_pct, 2, true) }),
        el('td', { class: 'num', text: p ? String(p.qty) : '' }),
        el('td', { class: 'num', text: p ? money(p.market_value) : '' }),
        el('td', { class: `num ${cls(p?.unrealized_pl)}`, text: p ? `${signedMoney(p.unrealized_pl)} (${pct(p.unrealized_plpc, 1, true)})` : '' }),
        el('td', { class: 'num', text: w ? `${pct(w, 1)} · ${money(w * budget)}` : '' }));
    })));
}

const LEVEL = { info: ['neutral', 'Info'], trade: ['good', 'Trade'], warn: ['warning', 'Warning'], error: ['critical', 'Error'] };
function renderFeed() {
  $('#feed').replaceChildren(...(feedItems.length ? feedItems.slice(0, 200).map((e) => {
    const [lvl, label] = LEVEL[e.level] || LEVEL.info;
    return el('div', { class: `ev ${e.level}` },
      el('i', { class: `sdot ${lvl}`, title: label, 'aria-label': label }),
      el('time', { text: fmtTime(e.at, { second: '2-digit' }), datetime: e.at }),
      el('span', { class: 'k', text: e.kind }),
      el('span', { class: 'm', text: e.message }));
  }) : [el('p', { class: 'sub', text: 'Nothing yet.' })]));
}

function renderWeights() {
  const d = S.decision;
  const box = $('#weights-now');
  if (!d) {
    $('#sw-sub').textContent = 'From the most recent check';
    box.replaceChildren(el('p', { class: 'sub empty-inline', text: 'Weights appear after the first check while the market is open.' }));
    return;
  }
  $('#sw-sub').textContent = `From the check at ${fmtTime(d.at)} · ${d.mode === 'watch' ? 'watch only' : 'trading'}`;
  const entries = Object.entries(d.strategies).sort((a, b) => (slots[a[0]]?.slot ?? 9) - (slots[b[0]]?.slot ?? 9));
  box.replaceChildren(...entries.map(([id, s]) => el('div', { class: 'wrow' },
    el('i', { class: 'sw', style: { background: slotColor(slots[id]?.slot) } }),
    el('div', { class: 'wname' }, el('div', { class: 'n', text: s.title || id }),
      el('div', { class: 'p', text: `Sharpe (63d) ${num(s.sharpe_63d)} · in ${s.symbols} symbol${s.symbols === 1 ? '' : 's'}` })),
    el('div', { class: 'wbarwrap' }, el('i', { style: { width: (s.weight * 100) + '%', background: slotColor(slots[id]?.slot) } })),
    el('span', { class: 'w', text: pct(s.weight, 0) }),
    s.benched ? statusChip('warning', 'Benched') : s.paused ? statusChip('warning', 'Paused') : null)));
}

function renderOrders() {
  const orders = S.orders;
  $('#orders-sub').textContent = orders.length ? `${orders.filter((o) => o.bot).length} from the bot · ${orders.filter((o) => !o.bot).length} manual` : 'None yet today';
  $('#orders-table').replaceChildren(
    el('thead', {}, el('tr', {}, ['Time', 'Order', 'Type', 'Status', 'Filled', ''].map((h) => el('th', { text: h })))),
    el('tbody', {}, orders.map((o) => el('tr', {},
      el('td', { class: 'mono', text: fmtTime(o.submitted_at) }),
      el('td', {}, el('b', { class: o.side === 'buy' ? 'up' : 'down', text: o.side }), ` ${o.qty} ${o.symbol}`),
      el('td', { class: 'mono', text: o.limit_price ? `limit ${price(o.limit_price)}` : o.type || '' }),
      el('td', { text: (o.status || '').replaceAll('_', ' ') }),
      el('td', { class: 'mono', text: o.filled_qty ? `${o.filled_qty} @ ${price(o.filled_avg_price)}` : '' }),
      el('td', { class: 'sub', text: o.bot ? 'bot' : 'manual' })))));
}

// ---------- day by day (account) ----------
let dailyAt = 0;
async function loadDaily(force = false) {
  if (!S?.service.keys || (!force && Date.now() - dailyAt < 60_000)) return;
  dailyAt = Date.now();
  try {
    const { days } = await api('daily?days=30');
    const cls = (v) => (v > 0 ? 'up' : v < 0 ? 'down' : '');
    const traded = days.filter((d) => d.orders);
    $('#daily-sub').textContent = days.length
      ? `Last ${days.length} trading days from Alpaca · the bot traded on ${traded.length} of them`
      : 'No account history yet';
    $('#daily-table').replaceChildren(
      el('thead', {}, el('tr', {}, ['Day', 'Equity', 'Profit / loss', 'Change', 'Bot orders', 'Filled', 'Bought', 'Sold']
        .map((h, i) => el('th', { class: i ? 'num' : '', text: h })))),
      el('tbody', {}, days.map((d) => el('tr', {},
        el('td', { class: 'mono', text: d.date }),
        el('td', { class: 'num', text: money(d.equity) }),
        el('td', { class: `num ${cls(d.profit_loss)}`, text: signedMoney(d.profit_loss) }),
        el('td', { class: `num ${cls(d.profit_loss_pct)}`, text: pct(d.profit_loss_pct, 2, true) }),
        el('td', { class: 'num', text: d.orders ? String(d.orders) : '' }),
        el('td', { class: 'num', text: d.orders ? String(d.filled) : '' }),
        el('td', { class: 'num', text: d.bought ? money(d.bought) : '' }),
        el('td', { class: 'num', text: d.sold ? money(d.sold) : '' })))));
  } catch (e) {
    $('#daily-sub').textContent = `Couldn't load daily history: ${e.message}`;
  }
}

function render() {
  if (!S) return;
  loadDaily();
  renderControl();
  renderKpis();
  renderWatchlist();
  renderWeights();
  renderOrders();
}

// ---------- polling ----------
export async function refresh() {
  try {
    S = await api('status');
    failures = 0;
    render();
    document.dispatchEvent(new CustomEvent('tnx:status', { detail: S }));
  } catch (e) {
    if (++failures === 2) {
      $('#control').replaceChildren(el('div', { class: 'ctl-status' }, statusChip('critical', 'Service not reachable'),
        el('div', { class: 'ctl-sub' }, el('span', { text: 'Is "npm start" (python -m tradenexus serve) still running? Retrying…' }))));
    }
  }
}

async function pollEvents() {
  try {
    const { events } = await api(`events?after=${lastEvent}`);
    if (events.length) {
      lastEvent = events.at(-1).id;
      feedItems.unshift(...events.reverse());
      renderFeed();
      if (events.some((e) => ['control', 'fill', 'order', 'learn', 'backtest', 'strategy', 'check', 'watchdog'].includes(e.kind))) refresh();
      if (events.some((e) => e.kind === 'fill')) loadDaily(true);
    }
  } catch { /* status poll reports outages */ }
}

export function getStatus() { return S; }

export function initLive() {
  refresh();
  pollEvents();
  setInterval(() => { if (!document.hidden) refresh(); }, 4000);
  setInterval(() => { if (!document.hidden) pollEvents(); }, 2000);
  setInterval(() => { if (S && !document.hidden && !$('#view-live').hidden) tickControl(); }, 1000);
}
