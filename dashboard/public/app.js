// TradeNexus dashboard shell: tabs, the backtest view and the journal. With
// the live service running (python -m tradenexus serve) it also hosts the Live
// and Strategies views; opened from the static server it shows the backtest only.
import { initAccuracy, loadAccuracy } from './accuracy.js';
import { api, live } from './api.js';
import { initLive } from './live.js';
import { initStrategies } from './strategies.js';
import {
  $, $$, INK, SPY, asDate, el, fmtDate, fmtMonth, hideTip, money, moneyK, num, pct, showTip, slotColor, svgEl,
} from './ui.js';

// Strategies in the loaded backtest, in colour-slot order. Older exports have
// no slot or title, so fall back to the factory four's order and names.
const LEGACY = { mean_reversion: [0, 'Mean reversion'], learned: [1, 'Learned model'], trend: [2, 'Trend'], breakout: [3, 'Breakout'] };
let STRATS = [];
function buildStrats() {
  STRATS = Object.entries(D.strategies).map(([key, s], i) => {
    const [slot, name] = LEGACY[key] ?? [i, key];
    return { key, type: s.type ?? key, name: s.title ?? name, slot: s.slot ?? slot, color: slotColor(s.slot ?? slot) };
  }).sort((a, b) => a.slot - b.slot);
}
const stratOf = (key) => STRATS.find((s) => s.key === key) ?? { key, type: key, name: key, color: '#7A7E85' };

function fmtParams(key, p) {
  switch (stratOf(key).type) {
    case 'trend': return `SMA ${p.fast} / ${p.slow}`;
    case 'mean_reversion': return `RSI(${p.rsi_n}) · entry ${p.entry} · exit ${p.exit} · hold ≤ ${p.max_hold}d`;
    case 'breakout': return `entry ${p.entry}d high · exit ${p.exit}d low`;
    case 'learned': return `${p.train_window}d window · retrain ${p.retrain_every}d · threshold ${p.threshold}`;
    case 'macd': return `MACD ${p.fast}/${p.slow}/${p.signal} · trend ${p.trend}d`;
    case 'bollinger': return `${p.n}d bands · ${p.k}σ · hold ≤ ${p.max_hold}d`;
    case 'momentum': return `${p.lookback}d lookback · skip ${p.skip}d`;
    default: return Object.entries(p).map(([k, v]) => `${k} ${v}`).join(' · ');
  }
}

// ---------- data helpers ----------
function drawdowns(values) {
  let peak = -Infinity;
  return values.map((v) => { peak = Math.max(peak, v); return v / peak - 1; });
}
function argmin(a) { let j = 0; for (let i = 1; i < a.length; i++) if (a[i] < a[j]) j = i; return j; }
function niceStep(span, target) {
  const steps = [0.01, 0.02, 0.025, 0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000, 200000];
  return steps.find((s) => span / s <= target) ?? steps.at(-1);
}
const linePath = (xs, ys) => xs.map((x, i) => (i ? 'L' : 'M') + x.toFixed(1) + ' ' + ys[i].toFixed(1)).join(' ');

// Time ticks: year starts, or quarter starts when the window is short.
function timeTicks(dates, start, end) {
  const years = [], quarters = [];
  for (let i = start + 1; i <= end; i++) {
    const a = dates[i - 1], b = dates[i];
    if (a.slice(0, 4) !== b.slice(0, 4)) years.push(i);
    const qa = Math.floor((+a.slice(5, 7) - 1) / 3), qb = Math.floor((+b.slice(5, 7) - 1) / 3);
    if (qa !== qb || a.slice(0, 4) !== b.slice(0, 4)) quarters.push(i);
  }
  if (years.length >= 3) return years.map((i) => [i, dates[i].slice(0, 4)]);
  return quarters.map((i) => [i, asDate(dates[i]).toLocaleDateString('en-US', { month: 'short' }) + " '" + dates[i].slice(2, 4)]);
}

// ---------- charts ----------
// A line chart with a right-hand axis, crosshair hover and keyboard stepping.
function lineChart(host, opt) {
  const { dates, start, end, series, yFmt, yTicks, area, refLine, endTags, markers, tooltip, height } = opt;
  host.innerHTML = '';
  const W = host.clientWidth;
  if (!W) return;
  const H = height, gutter = 64, top = 4, bottom = 26;
  const pw = W - gutter, ph = H - top - bottom;
  const [y0, y1] = opt.yDomain;
  const n = end - start;
  const x = (i) => ((i - start) / n) * pw;
  const y = (v) => top + (1 - (v - y0) / (y1 - y0)) * ph;
  const svg = svgEl('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true' });
  const gid = 'g' + Math.random().toString(36).slice(2, 8);
  svg.append(svgEl('defs', {}));
  const grad = svgEl('linearGradient', { id: gid, x1: 0, y1: 0, x2: 0, y2: 1 });
  grad.append(svgEl('stop', { offset: 0, 'stop-color': INK, 'stop-opacity': 0.08 }), svgEl('stop', { offset: 1, 'stop-color': INK, 'stop-opacity': 0 }));
  svg.firstChild.append(grad);

  const tagYs = (endTags ?? []).map((t) => y(t.value));
  for (const v of yTicks) {
    const yy = y(v);
    const isRef = refLine != null && Math.abs(v - refLine) < 1e-9;
    svg.append(svgEl('line', { x1: 0, x2: pw, y1: yy, y2: yy, stroke: INK, 'stroke-opacity': isRef ? 0.22 : 0.07, 'stroke-dasharray': isRef ? '2 4' : null }));
    if (!tagYs.some((ty) => Math.abs(ty - yy) < 14)) {
      const t = svgEl('text', { x: pw + 12, y: yy, 'dominant-baseline': 'middle' }); t.textContent = yFmt(v); svg.append(t);
    }
  }
  if (refLine != null && !yTicks.some((v) => Math.abs(v - refLine) < 1e-9) && refLine > y0 && refLine < y1) {
    svg.append(svgEl('line', { x1: 0, x2: pw, y1: y(refLine), y2: y(refLine), stroke: INK, 'stroke-opacity': 0.22, 'stroke-dasharray': '2 4' }));
  }
  for (const [i, label] of timeTicks(dates, start, end)) {
    if (x(i) > pw - 28) continue;
    const t = svgEl('text', { x: x(i), y: H - 6 }); t.textContent = label; svg.append(t);
  }

  const idx = Array.from({ length: n + 1 }, (_, k) => start + k);
  const xs = idx.map(x);
  const paths = series.map((s) => ({ ...s, ys: idx.map((i) => y(s.values[i])) }));
  for (const s of paths) {
    if (area === 'under' && s.fill) svg.append(svgEl('path', { d: linePath(xs, s.ys) + ` L${pw} ${top + ph} L0 ${top + ph} Z`, fill: `url(#${gid})` }));
    if (area === 'over' && s.fill) svg.append(svgEl('path', { d: linePath(xs, s.ys) + ` L${pw} ${y(0)} L0 ${y(0)} Z`, fill: s.color, 'fill-opacity': s.fill }));
  }
  for (const s of [...paths].reverse()) {
    svg.append(svgEl('path', { d: linePath(xs, s.ys), fill: 'none', stroke: s.color, 'stroke-width': s.width, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
  }
  for (const m of markers ?? []) svg.append(svgEl('circle', { cx: x(m.i), cy: y(m.value), r: 3.5, fill: m.color, stroke: '#fff', 'stroke-width': 1.5 }));
  for (const t of endTags ?? []) {
    const yy = y(t.value), w = t.label.length * 6.7 + 12;
    svg.append(svgEl('circle', { cx: pw, cy: yy, r: 3.5, fill: t.color, stroke: '#fff', 'stroke-width': 1.5 }));
    svg.append(svgEl('rect', { x: pw + 8, y: yy - 10, width: w, height: 20, rx: 5, fill: t.color }));
    const tx = svgEl('text', { x: pw + 14, y: yy, 'dominant-baseline': 'central', style: 'fill:#fff;font-weight:500' }); tx.textContent = t.label; svg.append(tx);
  }

  // Hover layer
  const cross = svgEl('g', { visibility: 'hidden' });
  const vline = svgEl('line', { y1: top, y2: top + ph, stroke: INK, 'stroke-opacity': 0.35, 'stroke-dasharray': '3 3' });
  cross.append(vline);
  const dots = paths.map((s) => { const c = svgEl('circle', { r: 4.5, fill: s.color, stroke: '#fff', 'stroke-width': 2 }); cross.append(c); return c; });
  svg.append(cross);
  const hit = svgEl('rect', { x: 0, y: 0, width: pw, height: top + ph, fill: 'transparent', style: 'cursor:crosshair' });
  svg.append(hit);
  host.append(svg);

  let cur = null;
  function focusAt(i, clientX, clientY) {
    cur = Math.max(start, Math.min(end, i));
    const cx = x(cur);
    vline.setAttribute('x1', cx); vline.setAttribute('x2', cx);
    dots.forEach((d, k) => { d.setAttribute('cx', cx); d.setAttribute('cy', paths[k].ys[cur - start]); });
    cross.setAttribute('visibility', 'visible');
    const r = host.getBoundingClientRect();
    showTip(tooltip(cur), clientX ?? r.left + cx, clientY ?? r.top + Math.min(...dots.map((d) => +d.getAttribute('cy'))));
  }
  function clear() { cross.setAttribute('visibility', 'hidden'); hideTip(); }
  hit.addEventListener('pointermove', (e) => {
    const r = hit.getBoundingClientRect();
    focusAt(Math.round(start + ((e.clientX - r.left) / r.width) * n), e.clientX, e.clientY);
  });
  hit.addEventListener('pointerleave', clear);
  host.onkeydown = (e) => {
    const step = e.shiftKey ? 21 : 1;
    if (e.key === 'ArrowLeft') focusAt((cur ?? end) - step);
    else if (e.key === 'ArrowRight') focusAt((cur ?? start) + step);
    else if (e.key === 'Home') focusAt(start);
    else if (e.key === 'End') focusAt(end);
    else if (e.key === 'Escape') clear();
    else return;
    e.preventDefault();
  };
  host.onblur = clear;
}

// ---------- app ----------
let D, dates, bot, bench, ddBot, ddBench, range = 'all';

function renderEquity() {
  const n = dates.length - 1;
  const start = range === 'all' ? 0 : Math.max(0, n - Number(range));
  const b = bot.map((v) => (v / bot[start]) * 1e5);
  const q = bench.map((v) => (v / bench[start]) * 1e5);
  const winB = b.slice(start), winQ = q.slice(start);
  const lo = Math.min(...winB, ...winQ), hi = Math.max(...winB, ...winQ);
  const step = niceStep((hi - lo) * 1.1, 6);
  const y0 = Math.floor((lo - (hi - lo) * 0.04) / step) * step, y1 = Math.ceil((hi + (hi - lo) * 0.04) / step) * step;
  const ticks = []; for (let v = y0; v <= y1 + 1e-6; v += step) ticks.push(v);
  const retB = b[n] / 1e5 - 1, retQ = q[n] / 1e5 - 1;
  const wddB = Math.min(...drawdowns(winB)), wddQ = Math.min(...drawdowns(winQ));

  $('#equity-sub').textContent = `Walk-forward backtest · ${fmtDate(dates[start])} – ${fmtDate(dates[n])}`;
  $('#hl-return').textContent = pct(retB, 1, true);
  $('#hl-value').textContent = money(b[n]);
  $('#hl-lede').textContent = `SPY returned ${pct(retQ, 1, true)} over the same window. Worst drawdown: bot ${pct(wddB)}, SPY ${pct(wddQ)}.`;
  const host = $('#equity-chart');
  host.setAttribute('aria-label', `Growth of $100,000 from ${fmtDate(dates[start])} to ${fmtDate(dates[n])}: bot ${money(b[n])}, SPY ${money(q[n])}. Use arrow keys to inspect days.`);
  lineChart(host, {
    dates, start, end: n, height: 262,
    yDomain: [y0, y1], yTicks: ticks, yFmt: (v) => '$' + Math.round(v / 1000) + 'k', refLine: 1e5,
    area: 'under',
    series: [
      { values: b, color: INK, width: 2, fill: true },
      { values: q, color: SPY, width: 1.5 },
    ],
    endTags: [
      { value: b[n], label: moneyK(b[n]), color: INK },
      { value: q[n], label: moneyK(q[n]), color: SPY },
    ],
    tooltip: (i) => `<div class="t">${fmtDate(dates[i], { weekday: 'short' })}</div>
      <div class="r"><i style="background:${INK}"></i><span>Bot</span><b>${money(b[i])}</b><span>${pct(ddBot[i])}</span></div>
      <div class="r"><i style="background:${SPY}"></i><span>SPY</span><b>${money(q[i])}</b><span>${pct(ddBench[i])}</span></div>
      <div class="f">Drawdown from prior peak</div>`,
  });
}

function renderDrawdown() {
  const n = dates.length - 1;
  const lo = Math.min(...ddBot, ...ddBench);
  const step = lo > -0.15 ? 0.05 : 0.1;
  const y0 = Math.floor(lo / step - 0.15) * step;
  const ticks = []; for (let v = 0; v >= y0 + step * 0.5; v -= step) ticks.push(v);
  const ib = argmin(ddBot), iq = argmin(ddBench);
  $('#dd-worst').replaceChildren(
    ...[['Bot', INK, 2, ddBot[ib], dates[ib]], ['SPY', SPY, 1.5, ddBench[iq], dates[iq]]].map(([name, c, h, v, d]) =>
      el('div', {},
        el('div', { class: 'lab' }, el('i', { class: 'key', style: { background: c, height: h + 'px' } }), name + ' worst'),
        el('div', { class: 'val' }, el('b', { text: pct(v), style: { color: name === 'Bot' ? INK : 'var(--sec)' } }), el('span', { text: fmtDate(d) })))));
  const host = $('#dd-chart');
  host.setAttribute('aria-label', `Drawdown from peak. Bot worst ${pct(ddBot[ib])} on ${fmtDate(dates[ib])}; SPY worst ${pct(ddBench[iq])} on ${fmtDate(dates[iq])}.`);
  lineChart(host, {
    dates, start: 0, end: n, height: 156,
    yDomain: [y0, 0], yTicks: ticks, yFmt: (v) => (v === 0 ? '0%' : pct(v, 0)), area: 'over',
    series: [
      { values: ddBot, color: INK, width: 1.25, fill: 0.07 },
      { values: ddBench, color: SPY, width: 1, fill: 0.06 },
    ],
    markers: [{ i: iq, value: ddBench[iq], color: SPY }, { i: ib, value: ddBot[ib], color: INK }],
    tooltip: (i) => `<div class="t">${fmtDate(dates[i], { weekday: 'short' })}</div>
      <div class="r"><i style="background:${INK}"></i><span>Bot</span><b>${pct(ddBot[i])}</b><span></span></div>
      <div class="r"><i style="background:${SPY}"></i><span>SPY</span><b>${pct(ddBench[i])}</b><span></span></div>`,
  });
}

function renderRisk() {
  const m = D.metrics;
  $('#risk-sub').textContent = `${fmtDate(D.period.start)} – ${fmtDate(D.period.end)} · annualised`;
  const rows = [
    ['Total return', '', m.bot_total_return, m.benchmark_total_return, (v) => pct(v, 1, true)],
    ['CAGR', '', m.bot_cagr, m.benchmark_cagr, (v) => pct(v)],
    ['Sharpe ratio', '', m.bot_sharpe, m.benchmark_sharpe, (v) => num(v)],
    ['Max drawdown', 'lower is better', m.bot_max_drawdown, m.benchmark_max_drawdown, (v) => pct(v)],
    ['Volatility', 'lower is better', m.bot_volatility, m.benchmark_volatility, (v) => pct(v)],
  ];
  $('#risk-rows').replaceChildren(...rows.map(([label, note, b, s, f]) => {
    const max = Math.max(Math.abs(b), Math.abs(s)) || 1;
    return el('div', { class: 'mrow' },
      el('div', { class: 'vals' },
        el('span', { class: 'lab' }, label, note ? el('span', { class: 'note', text: note }) : null),
        el('span', { class: 'b', text: f(b) }), el('span', { class: 's', text: f(s) })),
      el('div', { class: 'bars' },
        el('i', { class: 'bb', style: { width: (Math.abs(b) / max) * 100 + '%' } }),
        el('i', { class: 'bs', style: { width: (Math.abs(s) / max) * 100 + '%' } })));
  }));
  const turnover = m.annual_turnover;
  $('#risk-stats').replaceChildren(
    el('div', { class: 'stat' }, el('span', { class: 't', text: 'Avg. exposure' }),
      el('div', { class: 'v' }, el('b', { text: Math.round(m.avg_exposure * 100) }), el('span', { text: '% invested' })),
      el('div', { class: 'track' }, el('i', { style: { width: Math.min(100, m.avg_exposure * 100) + '%' } }))),
    el('div', { class: 'stat' }, el('span', { class: 't', text: 'Turnover' }),
      el('div', { class: 'v' }, el('b', { text: turnover.toFixed(1) + '×' }), el('span', { text: 'per year' })),
      el('span', { class: 'n', text: turnover > 12 ? 'High — trading costs matter' : 'Moderate' })));
}

function renderMix() {
  const w = D.avg_weights;
  $('#mix-bar').replaceChildren(...STRATS.map((s) => {
    const seg = el('i', { style: { background: s.color, flex: `${w[s.key] ?? 0} 1 0` }, 'aria-label': `${s.name} ${pct(w[s.key] ?? 0, 0)}` });
    seg.addEventListener('pointermove', (e) => showTip(`<div class="t" style="margin:0">${s.name} · ${pct(w[s.key] ?? 0, 0)}</div>`, e.clientX, e.clientY));
    seg.addEventListener('pointerleave', hideTip);
    return seg;
  }));
  $('#mix-rows').replaceChildren(...STRATS.map((s) => el('div', { class: 'srow' },
    el('i', { class: 'sw', style: { background: s.color } }),
    el('div', {}, el('div', { class: 'n', text: s.name }), el('div', { class: 'p', text: fmtParams(s.key, D.strategies[s.key]?.params ?? {}) })),
    el('span', { class: 'w', text: pct(w[s.key] ?? 0, 0) }))));
}

// Each tuning entry, with what changed relative to the parameters before it.
function tuneEntries() {
  const current = Object.fromEntries(Object.entries(D.strategies).map(([k, v]) => [k, { ...v.defaults }]));
  return D.tune_log.map((e, order) => {
    const before = current[e.strategy] ?? {};
    const changed = Object.keys(e.params).filter((k) => before[k] !== e.params[k]);
    current[e.strategy] = { ...e.params };
    const change = changed.length === 1 ? `${changed[0]} ${before[changed[0]]} → ${e.params[changed[0]]}` : fmtParams(e.strategy, e.params);
    return { ...e, order, change };
  }).sort((a, b) => (a.date === b.date ? a.order - b.order : a.date < b.date ? 1 : -1));
}

function renderTune() {
  const all = tuneEntries();
  const shown = all.slice(0, 4);
  $('#tune-sub').textContent = `Parameters re-fit every ${D.retune_every} trading days`;
  $('#tune-count').textContent = `${all.length} change${all.length === 1 ? '' : 's'}`;
  $('#tune-rows').replaceChildren(...shown.map((e, i) => {
    const s = stratOf(e.strategy);
    const same = i > 0 && shown[i - 1].date === e.date;
    return el('div', { class: 'trow' + (same ? ' same' : '') },
      el('span', { class: 'd', text: same ? '' : e.date }),
      el('i', { class: 'sw', style: { background: s.color } }),
      el('div', {}, el('div', { class: 'n', text: s.name }), el('div', { class: 'p', text: e.change })),
      el('span', { class: 'score' }, num(e.previous), '→', el('b', { text: num(e.score) })));
  }));
  if (!all.length) $('#tune-rows').append(el('p', { class: 'sub', text: 'No parameter changes during this test.' }));
  const more = $('#tune-more');
  const rest = all.length - shown.length;
  more.hidden = rest <= 0;
  if (rest > 0) more.textContent = `${rest} earlier change${rest === 1 ? '' : 's'} since ${fmtMonth(all.at(-1).date)} ›`;

  $('#retune-sub').textContent = `${all.length} changes · each strategy re-fit every ${D.retune_every} trading days on data up to that date`;
  $('#retune-table tbody').replaceChildren(...all.map((e) => {
    const s = stratOf(e.strategy);
    return el('tr', {},
      el('td', { class: 'mono', text: e.date }),
      el('td', {}, el('span', { class: 'strat' }, el('i', { class: 'sw', style: { background: s.color } }), s.name)),
      el('td', { class: 'mono', text: fmtParams(e.strategy, e.params) }),
      el('td', { class: 'num', text: num(e.previous) }),
      el('td', { class: 'num', text: num(e.score) }));
  }));
}

function renderStrategies() {
  const counts = {};
  for (const e of D.tune_log) counts[e.strategy] = (counts[e.strategy] ?? 0) + 1;
  $('#strategy-cards').replaceChildren(...STRATS.map((s) => {
    const info = D.strategies[s.key] ?? { params: {}, defaults: {}, description: '' };
    const keys = Object.keys(info.defaults);
    return el('article', { class: 'glass panel scard' },
      el('div', { class: 'top' }, el('i', { class: 'sw', style: { background: s.color } }), el('h2', { text: s.name }),
        el('span', { class: 'wt', text: pct(D.avg_weights[s.key] ?? 0, 0) })),
      el('p', { class: 'desc', text: info.description }),
      el('table', { class: 'table' },
        el('thead', {}, el('tr', {}, el('th', { text: 'Parameter' }), el('th', { class: 'num', text: 'Default' }), el('th', { class: 'num', text: 'Now' }))),
        el('tbody', {}, ...keys.map((k) => el('tr', {},
          el('td', { class: 'mono', text: k }),
          el('td', { class: 'num', text: String(info.defaults[k]) }),
          el('td', { class: 'num', text: String(info.params[k]), style: info.params[k] !== info.defaults[k] ? { fontWeight: 500 } : {} }))))),
      el('p', { class: 'sub', text: `Retuned ${counts[s.key] ?? 0} time${counts[s.key] === 1 ? '' : 's'} during the test`, style: { marginTop: '12px' } }));
  }));
}

function setView(view) {
  if (!document.querySelector(`main[data-view="${view}"]`) || ((view === 'live' || view === 'accuracy') && !live)) view = live ? 'live' : 'overview';
  for (const m of $$('main.view')) m.hidden = m.dataset.view !== view;
  for (const b of $$('.tabs button')) b.setAttribute('aria-selected', String(b.dataset.view === view));
  $('#crumb').textContent = { live: 'Live', overview: 'Backtest', strategies: 'Strategies', accuracy: 'Accuracy', retuning: 'Retuning', journal: 'Journal' }[view];
  if (view === 'accuracy' && live) loadAccuracy();
  $('#notice').hidden = !(view === 'overview' && !D && backtestLoaded);
  hideTip();
  if (view === 'overview' && D) { renderEquity(); renderDrawdown(); backtestFooter(); }
  if (view === 'journal' && live) loadJournal();
}

// ---------- journal (live service) ----------
function describe(e) {
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
  switch (e.kind) {
    case 'live_check': {
      const orders = e.orders || [];
      return `${e.mode === 'watch' ? 'Watch-only check' : 'Check'}: ${plural(orders.length, 'order', 'orders')} ${e.mode === 'watch' ? 'planned' : 'sent'}, exposure ×${e.throttle?.multiplier ?? '—'}`
        + (orders.length ? ' — ' + orders.map((o) => `${o.side} ${o.qty} ${o.symbol}`).join(', ') : '');
    }
    case 'control': {
      const changes = e.changes ? ': ' + Object.entries(e.changes).map(([k, v]) => `${k} = ${v}`).join(', ') : '';
      return `${e.action}${e.mode ? ' (' + e.mode + ')' : ''}${e.reason ? ': ' + e.reason : ''}${changes}${e.snapshot ? ' · snapshot ' + e.snapshot : ''}`;
    }
    case 'learn': {
      const changed = e.changed || [];
      return `Learning run: ${plural(changed.length, 'strategy', 'strategies')} retuned${changed.length ? ' (' + changed.join(', ') + ')' : ''}`;
    }
    case 'strategy': return `Strategy ${e.action}: ${e.spec?.label || e.spec?.id} (${e.spec?.type})`;
    case 'ai_review': return `AI review: ${e.review?.summary ?? ''}`;
    case 'trade': return `Command-line trade run: ${(e.submitted || []).length} orders`;
    default: return JSON.stringify(e).slice(0, 200);
  }
}

async function loadJournal() {
  try {
    const { entries } = await api('journal?limit=200');
    $('#journal-empty').hidden = entries.length > 0;
    $('#journal-panel').hidden = entries.length === 0;
    $('#journal-table tbody').replaceChildren(...entries.map((e) => el('tr', {},
      el('td', { class: 'mono', text: new Date(e.at).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' }) }),
      el('td', { class: 'mono', text: e.kind }),
      el('td', { text: describe(e) }))));
  } catch {
    $('#journal-empty').hidden = false;
  }
}

function backtestFooter() {
  $('#foot-left').textContent = [
    D.source === 'alpaca' ? 'Backtest on Alpaca daily bars' : 'Synthetic data',
    `${D.universe.length}-symbol universe`,
    `retuned every ${D.retune_every} trading days`,
  ].join(' · ');
}

let backtestLoaded = false;
async function loadBacktest() {
  try {
    if (live) {
      D = await api('backtest');
    } else {
      const res = await fetch('data.json', { cache: 'no-store' });
      if (!res.ok) throw new Error(res.status);
      D = await res.json();
    }
  } catch {
    D = null;
  }
  backtestLoaded = true;
  const rows = $$('#view-overview .row');
  if (!D) {
    rows.forEach((r) => { r.hidden = true; });
    $('#notice').replaceChildren(el('h2', { text: 'No backtest yet' }),
      live ? el('p', {}, 'Run one from Live → More → Run a backtest, or with “Backtest this set” on the Strategies tab.')
        : el('p', {}, 'In the ', el('code', { text: 'dashboard' }), ' folder run ', el('code', { text: 'npm run data' }), ', then reload this page.'));
    $('#notice').hidden = $('#view-overview').hidden;
    return;
  }
  $('#notice').hidden = true;
  rows.forEach((r) => { r.hidden = false; });
  buildStrats();
  ({ dates } = D.series);
  bot = D.series.bot; bench = D.series.benchmark;
  ddBot = drawdowns(bot); ddBench = drawdowns(bench);
  if (!live || !$('#view-overview').hidden) backtestFooter();
  renderRisk(); renderMix(); renderTune();
  if (!live) renderStrategies();
  if (!$('#view-overview').hidden) { renderEquity(); renderDrawdown(); }
}

function updatePill(S) {
  const t = S.trading;
  $('#mode-pill span').textContent = !t.running ? 'Stopped' : t.mode === 'watch' ? 'Watching' : S.service.paper ? 'Paper trading' : 'LIVE trading';
  $('#mode-pill').dataset.state = !t.running ? 'off' : t.mode === 'watch' ? 'watch' : S.service.paper ? 'on' : 'live';
  $('#last-run').textContent = t.last_check ? 'Last check ' + new Date(t.last_check).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' }) : '';
  if ($('#view-overview').hidden) {
    $('#foot-left').textContent = [S.service.paper ? 'Alpaca paper account' : 'Alpaca LIVE account',
      `${S.service.feed.toUpperCase()} real-time prices`, `${S.service.universe.length}-symbol universe`].join(' · ');
  }
}

async function main() {
  for (const b of $$('.tabs button')) b.addEventListener('click', () => { history.replaceState(null, '', '#' + b.dataset.view); setView(b.dataset.view); });
  $('#tune-more').addEventListener('click', () => { history.replaceState(null, '', '#retuning'); setView('retuning'); });
  for (const b of $$('.range button')) b.addEventListener('click', () => {
    range = b.dataset.range;
    for (const o of $$('.range button')) o.setAttribute('aria-pressed', String(o === b));
    renderEquity();
  });
  $('#journal-refresh').addEventListener('click', loadJournal);

  if (live) {
    $('.tabs [data-view="live"]').hidden = false;
    $('.tabs [data-view="accuracy"]').hidden = false;
    $('#strategies-head').hidden = false;
    initLive();
    initStrategies();
    initAccuracy();
    let lastBacktest = null;
    document.addEventListener('tnx:status', (e) => {
      updatePill(e.detail);
      const bt = e.detail.jobs?.backtest;
      if (bt?.status === 'done' && bt.finished !== lastBacktest) {
        if (lastBacktest !== null) loadBacktest();
        lastBacktest = bt.finished;
      }
    });
  } else {
    $('#mode-pill span').textContent = 'Backtest only';
  }
  setView(location.hash.slice(1) || (live ? 'live' : 'overview'));
  await loadBacktest();
  let t;
  new ResizeObserver(() => { clearTimeout(t); t = setTimeout(() => { if (D && !$('#view-overview').hidden) { renderEquity(); renderDrawdown(); } }, 60); })
    .observe($('.app'));
}

main();
