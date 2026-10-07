// The Accuracy view: how often the bot is right on data it has never seen,
// from the walk-forward test and from its own live predictions.
import { api } from './api.js';
import { $, dialog, el, field, fmtDate, num, pct, slotColor, statusChip, toast } from './ui.js';

let info = null;
let slots = {};
let jobStatus = null;

const LEVEL = { good: ['good', 'Holds up'], warning: ['warning', 'Mixed'], critical: ['critical', 'Weak'] };
const rate = (v) => (v == null ? '—' : (v * 100).toFixed(1) + '%');
const vs = (a, b) => `${rate(a)} vs ${rate(b)}`;

async function runTest() {
  const v = await dialog({
    title: 'Run an accuracy test', confirm: 'Run test',
    body: [
      el('p', { text: 'Each test period is predicted by a bot trained only on the data before it, with settings frozen, so it is genuinely unseen. Several periods show whether results are consistent or just one lucky stretch. Takes a few minutes; places no orders.' }),
      el('div', { class: 'grid-fields' },
        field('Test periods', el('input', { type: 'number', name: 'folds', value: 3, min: 1, max: 5, required: true }), 'Most recent first, back to back'),
        field('Months each', el('input', { type: 'number', name: 'months', value: 12, min: 3, max: 24, required: true }))),
    ],
  });
  if (!v) return;
  try {
    await api('accuracy', { method: 'POST', body: v });
    toast('Accuracy test started');
    jobStatus = 'running';
    render();
  } catch (e) { toast(e.message, 'error'); }
}

function kpi(title, value, sub) {
  return el('div', { class: 'glass kpi' }, el('span', { class: 't', text: title }), el('b', { text: value }), sub ? el('span', { class: 'n', text: sub }) : null);
}

function calibrationChart(rows) {
  if (!rows?.length) return el('p', { class: 'sub', text: 'Not enough predictions to bucket.' });
  const max = Math.max(...rows.map((r) => Math.abs(r.avg_return || 0)), 1e-6);
  return el('div', { class: 'calib' }, rows.map((r) => {
    const v = r.avg_return || 0;
    const w = (Math.abs(v) / max) * 50;
    return el('div', { class: 'crow' },
      el('span', { class: 'cl', text: r.bucket }),
      el('div', { class: 'ctrack' }, el('i', { class: v >= 0 ? 'pos' : 'neg', style: { width: w + '%', [v >= 0 ? 'left' : 'right']: '50%' } })),
      el('span', { class: 'cv mono', text: pct(v, 2, true) }),
      el('span', { class: 'cn mini', text: `${rate(r.hit_rate)} up · n=${r.n.toLocaleString()}` }));
  }));
}

let dayFold = -1; // which unseen period the day-by-day table shows (-1 = latest)
let showAllDays = false;

function dailyTable(rows, { live = false } = {}) {
  const shown = showAllDays ? rows : rows.slice(0, 30);
  const cls = (v) => (v > 0 ? 'up' : v < 0 ? 'down' : '');
  const heads = live
    ? ['Day', 'Mode', 'Picks', 'Rose next day', 'Right', 'Avg pick', 'Avg stock', 'Top picks']
    : ['Day', 'Bot', 'SPY', 'Picks', 'Rose', 'Right', 'Avg pick', 'Avg stock'];
  return el('div', { class: 'tablewrap daily' }, el('table', { class: 'table live-table' },
    el('thead', {}, el('tr', {}, heads.map((h, i) => el('th', { class: i && h !== 'Mode' && h !== 'Top picks' ? 'num' : '', text: h })))),
    el('tbody', {}, shown.map((d) => el('tr', { class: d.pending ? 'pending' : '' },
      el('td', { class: 'mono', text: d.date }),
      live ? el('td', { class: 'sub', text: d.mode === 'paper' ? 'paper' : 'watch' }) : el('td', { class: `num ${cls(d.bot)}`, text: pct(d.bot, 2, true) }),
      live ? null : el('td', { class: `num ${cls(d.spy)}`, text: pct(d.spy, 2, true) }),
      el('td', { class: 'num', text: String(d.picks ?? '—') }),
      d.pending ? el('td', { class: 'sub', colspan: live ? 5 : 4, text: 'waiting for the next close' })
        : [el('td', { class: 'num', text: d.picks ? String(d.right) : '—' }),
          el('td', { class: `num ${d.hit_rate > 0.5 ? 'up' : d.hit_rate != null && d.hit_rate < 0.5 ? 'down' : ''}`, text: rate(d.hit_rate) }),
          el('td', { class: `num ${cls(d.avg_pick)}`, text: pct(d.avg_pick, 2, true) }),
          el('td', { class: `num ${cls(d.avg_all)}`, text: pct(d.avg_all, 2, true) })],
      live && !d.pending ? el('td', { class: 'mono sub', text: (d.top || []).join(' ') }) : null)))));
}

function dayByDay(folds) {
  const i = dayFold < 0 || dayFold >= folds.length ? folds.length - 1 : dayFold;
  const f = folds[i];
  const rows = [...(f.out_of_sample.daily || [])].reverse();
  if (!rows.length) return null;
  const picked = rows.filter((d) => d.picks);
  const goodDays = picked.filter((d) => d.hit_rate > 0.5).length;
  const beatSpy = rows.filter((d) => d.bot != null && d.spy != null && d.bot > d.spy).length;
  const sel = el('select', { 'aria-label': 'Unseen period', onchange: (e) => { dayFold = Number(e.target.value); render(); } },
    folds.map((x, k) => el('option', { value: k, selected: k === i, text: `${x.test.start} → ${x.test.end}` })));
  const toggle = el('button', { class: 'btn ghost sm', onclick: () => { showAllDays = !showAllDays; render(); } },
    showAllDays ? 'Show last 30 days' : `Show all ${rows.length} days`);
  return el('article', { class: 'glass panel' },
    el('div', { class: 'head' },
      el('div', {}, el('h2', { text: 'Day by day (unseen period)' }),
        el('p', { class: 'sub', text: `Picks made at each close, scored on the next day · more than half right on ${goodDays} of ${picked.length} days · beat SPY on ${beatSpy} of ${rows.length}` })),
      el('div', { class: 'ctl-actions' }, folds.length > 1 ? el('label', { class: 'field inline' }, sel) : null, toggle)),
    dailyTable(rows));
}

function renderReport(rep) {
  const folds = rep.kind === 'walk_forward' ? rep.folds : [rep];
  const sum = rep.kind === 'walk_forward' ? rep.summary : { out_of_sample: rep.out_of_sample, in_sample: rep.in_sample, years: 1 };
  const oos = sum.out_of_sample, ins = sum.in_sample;
  const p1 = oos.predictions.h1, p5 = oos.predictions.h5, p20 = oos.predictions.h20 || {};
  const [lvl, label] = LEVEL[rep.verdict.level] || LEVEL.warning;
  const strategies = Object.entries(oos.strategies || {}).sort((a, b) => (slots[a[0]]?.slot ?? 9) - (slots[b[0]]?.slot ?? 9));
  const last = folds.at(-1);
  return [
    el('article', { class: 'glass panel verdict' },
      el('div', { class: 'head' },
        el('div', {}, el('h2', { text: 'Verdict' }),
          el('p', { class: 'sub', text: `${folds.length} unseen period${folds.length === 1 ? '' : 's'} · ${fmtDate(folds[0].test.start)} – ${fmtDate(last.test.end)} · tested ${new Date(rep.generated_at).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}` })),
        statusChip(lvl, label)),
      rep.verdict.consistency ? el('div', { class: 'vlines' },
        el('p', {}, statusChip(rep.verdict.consistency.level, 'Results'), ' ', rep.verdict.consistency.text),
        el('p', {}, statusChip(rep.verdict.skill.level, 'Picks'), ' ', rep.verdict.skill.text)) : el('p', { text: rep.verdict.text }),
      rep.verdict.extra ? el('p', { class: 'sub', text: rep.verdict.extra }) : null,
      el('p', { class: 'sub', text: rep.verdict.note })),
    el('section', { class: 'kpis' },
      kpi('Return, average unseen year', pct(oos.metrics.bot_total_return, 1, true), `SPY ${pct(oos.metrics.benchmark_total_return, 1, true)}`),
      kpi('Sharpe on unseen data', num(oos.metrics.bot_sharpe), `${num(ins.metrics.bot_sharpe)} in training`),
      kpi('Picks right, next day', rate(p1.hit_rate), `vs ${rate(p1.base_rate)} by chance · IC ${num(p1.ic_mean)}`),
      kpi('Picks right, next week', rate(p5.hit_rate), `vs ${rate(p5.base_rate)} by chance (edge ${pct(p5.edge, 1, true)})`),
      kpi('Picks right, next month', rate(p20.hit_rate), `vs ${rate(p20.base_rate)} by chance (edge ${pct(p20.edge, 1, true)})`)),
    el('article', { class: 'glass panel' },
        el('div', { class: 'head' }, el('div', {}, el('h2', { text: 'Each unseen period' }), el('p', { class: 'sub', text: 'Trained only on data before each period, settings frozen · picks right vs what the same symbols did anyway' }))),
        el('div', { class: 'tablewrap' }, el('table', { class: 'table live-table' },
          el('thead', {}, el('tr', {}, ['Period', 'Return', 'SPY', 'Sharpe', 'Max DD', 'Next day', 'Next week', 'Next month'].map((h, i) => el('th', { class: i ? 'num' : '', text: h })))),
          el('tbody', {}, folds.map((f) => {
            const m = f.out_of_sample.metrics, p = f.out_of_sample.predictions;
            return el('tr', {},
              el('td', { class: 'mono', text: `${f.test.start} → ${f.test.end}` }),
              el('td', { class: 'num', text: pct(m.bot_total_return, 1, true) }),
              el('td', { class: 'num', text: pct(m.benchmark_total_return, 1, true) }),
              el('td', { class: 'num', text: num(m.bot_sharpe) }),
              el('td', { class: 'num', text: pct(m.bot_max_drawdown, 1) }),
              el('td', { class: 'num', text: vs(p.h1.hit_rate, p.h1.base_rate) }),
              el('td', { class: 'num', text: vs(p.h5.hit_rate, p.h5.base_rate) }),
              el('td', { class: 'num', text: p.h20 ? vs(p.h20.hit_rate, p.h20.base_rate) : '—' }));
          }))))),
    el('section', { class: 'row acc2' },
    el('article', { class: 'glass panel' },
      el('div', { class: 'head' }, el('div', {}, el('h2', { text: 'Strategies on unseen data' }),
        el('p', { class: 'sub', text: 'How often each strategy’s picks rose the next day, against how often the same symbols rose anyway' }))),
      el('table', { class: 'table' },
        el('thead', {}, el('tr', {}, ['Strategy', 'Right, next day', 'By chance', 'Edge, next day', 'Edge, next month', 'Avg weight']
          .map((h, i) => el('th', { class: i ? 'num' : '', text: h })))),
        el('tbody', {}, strategies.map(([id, s]) => {
          const years = s.years ?? 1;
          const edgeCell = (e, beat) => el('td', { class: `num ${e > 0.01 ? 'up' : e < -0.01 ? 'down' : ''}` },
            pct(e, 1, true), el('span', { class: 'mini', text: ` · ${beat ?? (e > 0 ? 1 : 0)} of ${years} periods` }));
          return el('tr', {},
            el('td', {}, el('span', { class: 'strat' }, el('i', { class: 'sw', style: { background: slotColor(slots[id]?.slot) } }), slots[id]?.title || id)),
            el('td', { class: 'num', text: rate(s.hit_rate) }),
            el('td', { class: 'num', text: rate(s.base_rate) }),
            edgeCell(s.edge, s.years_beating_chance),
            edgeCell(s.edge_20, s.years_beating_chance_20),
            el('td', { class: 'num', text: rate(s.avg_weight) }));
        })))),
      el('article', { class: 'glass panel' },
        el('div', { class: 'head' }, el('div', {}, el('h2', { text: 'Does conviction mean anything?' }),
          el('p', { class: 'sub', text: `Average 5-day return by how sure the bot was · ${last.test.start.slice(0, 4)}–${last.test.end.slice(0, 4)}` }))),
        calibrationChart(last.out_of_sample.predictions.calibration))),
    dayByDay(folds),
  ].filter(Boolean);
}

function renderLive(live) {
  const h1 = live.h1 || {}, h5 = live.h5 || {};
  const enough = (h1.days || 0) >= 20;
  return el('article', { class: 'glass panel' },
    el('div', { class: 'head' }, el('div', {}, el('h2', { text: 'Live predictions' }),
      el('p', { class: 'sub', text: 'Every check (watch or paper) records what the bot expects; each is scored once the next closes are in. This is the real test.' })),
      enough ? null : statusChip('neutral', live.days_recorded ? `${live.days_recorded} day${live.days_recorded === 1 ? '' : 's'} recorded` : 'Nothing recorded yet')),
    live.days_recorded ? el('div', { class: 'kpis kpis3' },
      kpi('Days scored (next day)', String(h1.days ?? 0), enough ? `${fmtDate(live.first_day)} – ${fmtDate(live.last_day)}` : 'About 20 trading days before it means much'),
      kpi('Picks right, next day', rate(h1.hit_rate), h1.base_rate != null ? `vs ${rate(h1.base_rate)} by chance` : 'waiting for outcomes'),
      kpi('Picks right, next week', rate(h5.hit_rate), h5.base_rate != null ? `vs ${rate(h5.base_rate)} · ${h5.days} days scored` : 'waiting for outcomes'))
      : el('p', { class: 'sub empty-inline', text: 'Start the bot (Watch only is enough) during market hours and its predictions will be scored here.' }),
    live.daily?.length ? el('div', {}, el('h3', { class: 'subhead', text: 'Day by day' }), dailyTable(live.daily, { live: true })) : null);
}

function render() {
  if (!info) return;
  const running = jobStatus === 'running';
  $('#accuracy-head').replaceChildren(
    el('div', {}, el('h2', { text: 'Accuracy' }),
      el('p', { class: 'sub', text: 'How often the bot is right on data it has never seen' })),
    el('div', { class: 'ctl-actions' },
      running ? el('span', { class: 'sub', text: 'Test running… a few minutes' }) : info.job?.status === 'failed' ? el('span', { class: 'warn-text', text: info.job.message }) : null,
      el('button', { class: 'btn primary', onclick: runTest, disabled: running }, 'Run accuracy test')));
  const body = info.report ? renderReport(info.report)
    : [el('article', { class: 'glass panel empty' }, el('h2', { text: 'No accuracy test yet' }),
      el('p', { text: 'Run one to see how the bot does on periods it was never trained on.' }))];
  $('#accuracy-body').replaceChildren(...body, renderLive(info.live || {}));
}

export async function loadAccuracy() {
  try {
    const [acc, strat] = await Promise.all([api('accuracy'), api('strategies')]);
    info = acc;
    jobStatus = acc.job?.status ?? null;
    slots = Object.fromEntries(strat.strategies.map((s) => [s.id, { slot: s.slot, title: s.title }]));
    render();
  } catch (e) { toast(e.message, 'error'); }
}

export function initAccuracy() {
  document.addEventListener('tnx:status', (e) => {
    const s = e.detail.jobs?.accuracy?.status;
    if (jobStatus === 'running' && s && s !== 'running') loadAccuracy();
    else if (s !== jobStatus) { jobStatus = s; render(); }
  });
}
