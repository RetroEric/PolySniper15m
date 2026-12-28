import './styles.css';
import './status.css';

type Amount = string | number | null;
type Mode = 'paper' | 'live';
type Point = { time: number; value: Amount; bucket?: number; worker_ok?: number | null };
type Round = { key: string; slug: string | null; start: number | null; end: number | null; current: boolean;
  status: string; has_position: boolean; detail: string | null };
type Log = { time: number; key: string | null; severity: string; message: string; slug: string | null; detail?: string };
type Balance = { time: number; balance: Amount; buying_power: Amount };
type Live = {
  readiness_issues?: string[];
  now: number; demo: boolean; heartbeat: number | null; worker: string; gate: string;
  positions: number; unresolved: number; basis: Amount; reserved: Amount; exit_count: number; rounds: Round[]; logs: Log[];
} & (
  | { mode: 'paper'; strategies: string[]; scheduled: string | null; account: Balance & { cash: Amount } }
  | { mode: 'live'; session: { started: number; expires: number | null } | null; session_reason: string;
      account: Balance | null; account_connected: boolean; balance_failed: boolean }
);
type Interval = { start: number; end: number; pnl: Amount; fees: Amount; count: number; wins: number; losses: number };
type Earnings = {
  exits: number; wins: number; losses: number; flat: number;
  net_usd: Amount; per_hour: Amount; per_day: Amount; mean_net_usd: Amount;
  fees_usd: Amount; max_realized_drawdown_usd: Amount; hourly: Interval[]; daily: Interval[];
};
type History = { mode: Mode; start: number; end: number; balances: Point[]; profit: Point[]; profit_start: number | null;
  hour: Amount; day: Amount; earnings: Earnings | null };
type Feed<T> = { status: string; fetched: number | null; data: T | null };
type Context = {
  now: number; month: string; sessions: { name: string; active: boolean; next: number | null; covered: boolean }[];
  events: { date: string; title: string; category: string }[]; nyse_coverage: string; fed_coverage: string;
  jewish: Feed<unknown>; sentiment: Feed<{ value: number; sentiment: string; observed: number | null }>;
  news: Feed<{ title: string; publisher: string | null; published: number; url: string | null }[]>;
};

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id)! as T;
const text = (id: string, value: string) => {
  const node = $(id);
  if (node.textContent !== value) node.textContent = value;
};
const paper = new URLSearchParams(location.search).get('mode') === 'paper';
const mode = paper ? 'paper' : 'live';
const label = paper ? 'Paper' : 'Funded';
const strategyNames: Record<string, string> = { late_trend: 'Late Trend', snipe: 'Snipe', scalp: 'Scalping', range_scalp: 'Range Scalping' };
const balanceLabel = paper ? 'Paper equity' : 'Exchange balance';
document.title = `${label} · ${document.title}`;
$(mode + '-mode').setAttribute('aria-current', 'page');
$('summary').setAttribute('aria-label', label + ' account summary');
text('balance-heading', balanceLabel);
text('balance-chart-heading', balanceLabel);
$('balance-chart').setAttribute('aria-label', balanceLabel + ' history in US dollars');
$('profit-chart').setAttribute('aria-label', label + ' cumulative realized profit and loss in US dollars');
text('automation-heading', paper ? 'Paper bots' : 'Funded automation');
text('rounds-heading', label + ' market activity');
text('logs-heading', label + ' activity log');
if (paper) {
  text('available-heading', 'Available cash');
  for (const link of document.querySelectorAll<HTMLAnchorElement>('.topbar a')) link.search = '?mode=paper';
}
function element<K extends keyof HTMLElementTagNameMap>(tag: K, value?: string, className?: string) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}
const zone = 'America/New_York';
const stampFormat = new Intl.DateTimeFormat('en-US', { timeZone: zone, month: 'short', day: 'numeric',
  hour: 'numeric', minute: '2-digit', timeZoneName: 'short' });
const dateFormat = new Intl.DateTimeFormat('en-US', { timeZone: zone, month: 'short', day: 'numeric' });
const tickFormat = new Intl.DateTimeFormat('en-US', { timeZone: zone, hour: 'numeric', minute: '2-digit' });
const hourFormat = new Intl.DateTimeFormat('en-US', { timeZone: zone, month: 'short', day: 'numeric',
  hour: 'numeric', timeZoneName: 'short' });
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const signed = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero',
  maximumFractionDigits: 4 });
const axisUsd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', notation: 'compact', maximumFractionDigits: 2 });
const blank = '–';
const money = (value: Amount) => value == null ? blank : usd.format(Number(value));
const net = (value: Amount) => value == null ? blank : Math.abs(Number(value)) < .01
  ? signed.format(Number(value)) : (Number(value) > 0 ? '+' : '') + money(value);
const rate = (wins: number, count: number) => count ? `${Number((wins / count * 100).toFixed(1))}%` : blank;
const stamp = (value: number) => stampFormat.format(value * 1000);
const rangeDate = (value: number) => dateFormat.format(value * 1000);
function duration(value: number, hasHours = false) {
  const seconds = Math.max(0, Math.floor(value));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const tail = String(seconds % 60).padStart(2, '0');
  return hasHours && hours ? `${hours}h ${minutes}m` : `${minutes}:${tail}`;
}
function setAmount(id: string, value: Amount) {
  text(id, net(value));
  $(id).classList.toggle('up-text', value !== null && Number(value) > 0);
  $(id).classList.toggle('down-text', value !== null && Number(value) < 0);
}
async function read<T>(path: string): Promise<T> {
  const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(4500) });
  if (response.status === 401) window.location.assign('/login');
  if (!response.ok) throw new Error(String(response.status));
  return response.json() as Promise<T>;
}
let live: Live | null = null;
let clockOffset = 0;
let lost = false;
let history: History | null = null;
let historyRequest = 0;
let historyRange = 24;
let view: 'trend' | 'hourly' | 'daily' = 'trend';
let context: Context | null = null;
let follow = true;
let lastLogs = '';
const serverNow = () => Date.now() / 1000 + clockOffset;

function renderRounds(rounds: Round[]) {
  const nodes = rounds.map((round) => {
    const card = element('article', undefined, 'status-market panel');
    const header = element('div');
    const timer = element('span', blank, 'mono muted');
    if (round.end && round.current) timer.dataset.ends = String(round.end);
    if (!round.current) timer.textContent = round.slug ? 'Earlier round' : '';
    timer.title = round.end ? stamp(round.end) : '';
    if (round.key === 'BTC-15' || round.key === 'ETH-15') {
      const btc = round.key === 'BTC-15';
      const icon = element('span', btc ? '₿' : '◆', 'asset ' + (btc ? 'bitcoin' : 'ether'));
      icon.setAttribute('aria-hidden', 'true');
      card.append(icon);
    }
    header.append(element('strong', round.key));
    const state = element('div', round.status, 'status-market-state');
    if (round.status === 'Awaiting reconciliation' || round.status === 'Awaiting account reconciliation') state.classList.add('accent');
    else if (round.has_position) state.classList.add('up-text');
    if (round.start) {
      const range = round.end
        ? `${tickFormat.format(round.start * 1000)} to ${tickFormat.format(round.end * 1000)} ET`
        : stamp(round.start);
      header.append(element('div', range, 'small muted'));
    }
    const info = element('div', undefined, 'market-info');
    info.append(state, element('div', round.detail || (round.has_position ? 'Position open' : 'No open position'), 'small muted'));
    card.append(header, timer, info);
    if (round.slug) card.title = round.slug;
    return card;
  });
  $('rounds').replaceChildren(...nodes);
}
function renderLogs(force = false) {
  const severity = $<HTMLSelectElement>('severity').value;
  const market = $<HTMLSelectElement>('log-market').value;
  const selected = (live?.logs ?? []).filter((row) => (!severity || row.severity === severity) && (!market || row.key === market));
  const signature = JSON.stringify(selected);
  if (!force && signature === lastLogs) return;
  lastLogs = signature;
  const list = $('logs');
  const open = new Set(Array.from(list.querySelectorAll<HTMLDetailsElement>('details[open]')).map((row) => row.dataset.id));
  const previousTop = list.scrollTop;
  const previousHeight = list.scrollHeight;
  const nodes = selected.map((row) => {
    const item = element('details', undefined, 'status-log-row small');
    const summary = element('summary');
    item.dataset.id = JSON.stringify(row);
    item.open = open.has(item.dataset.id);
    const meta = [stamp(row.time), row.severity, row.key].filter(Boolean).join(' · ');
    summary.append(element('span', meta, 'muted mono'), element('span', row.message, 'status-event-message'));
    item.append(summary, element('p', [row.slug, row.detail].filter(Boolean).join(' · ') || meta, 'muted'));
    return item;
  });
  list.replaceChildren(...(nodes.length ? nodes : [element('p', `No ${label} events match these filters.`, 'small muted')]));
  list.scrollTop = follow || force ? 0 : previousTop + list.scrollHeight - previousHeight;
}
$('severity').addEventListener('change', () => renderLogs(true));
$('log-market').addEventListener('change', () => renderLogs(true));
$('follow').addEventListener('click', () => {
  follow = !follow;
  $('follow').setAttribute('aria-pressed', String(follow));
  text('follow', follow ? 'Pause auto-scroll' : 'Resume auto-scroll');
  if (follow) $('logs').scrollTop = 0;
});

function renderClock() {
  const now = serverNow();
  text('dashboard-clock', stamp(now));
  if (!live) return;
  const worker = lost ? 'Connection lost' : live.worker;
  $('worker-status').className = 'status ' + (worker === 'Online' ? 'online' : 'warn');
  text('worker-label', worker === 'Connection lost' ? worker : 'Worker ' + worker.toLowerCase());
  $('worker-status').title = live.heartbeat ? 'Last heartbeat · ' + stamp(live.heartbeat) : '';
  if (live.mode === 'paper') {
    const strategies = live.strategies.map(name => strategyNames[name] ?? name);
    const status = !strategies.length ? 'Off' : live.gate === 'Open' ? 'Active' : 'Paused';
    text('automation', lost ? 'Last known ' + status.toLowerCase() : status);
    text('automation-meta', [
      strategies.join(', ') || 'No bots enabled', live.gate === 'Open' ? '' : live.gate,
      live.scheduled && `Scheduled now · ${strategyNames[live.scheduled] ?? live.scheduled}`,
      lost && stamp(live.now),
    ].filter(Boolean).join(' · '));
  } else if (lost) {
    const session = live.session;
    text('automation', session ? 'Last known active' : 'Last known off');
    text('automation-meta', `Entries last known ${live.gate.toLowerCase()} · ${stamp(live.now)}`);
  } else {
    const session = live.session;
    text('automation', session ? 'Active' : 'Off');
    text('automation-meta', session
      ? `Entries ${live.gate.toLowerCase()} · Running ${duration(now - session.started, true)} · ${session.expires === null ? 'Unlimited time' : `Ends ${tickFormat.format(session.expires * 1000)} ET`}`
      : `Entries ${live.gate.toLowerCase()}${live.session_reason === 'Off' ? '' : ` · ${live.session_reason}`}`);
  }
  if (lost) return;
  for (const timer of document.querySelectorAll<HTMLElement>('[data-ends]')) {
    timer.textContent = duration(Number(timer.dataset.ends) - now);
  }
}
function renderLive() {
  if (!live) {
    text('worker-label', 'Connection lost');
    for (const id of ['balance-meta', 'automation-meta', 'cash', 'log-meta']) text(id, 'Connection lost');
    $('worker-status').className = 'status warn';
    return;
  }
  const account = live.account;
  text('balance', money(account?.balance ?? null));
  text('buying-power', money(account?.buying_power ?? null));
  if (live.mode === 'paper') {
    text('cash', Number(live.reserved) > 0 ? 'Paper cash · ' + money(live.account.cash) : 'No buy reservations');
    text('balance-meta', lost ? `Stale · ${stamp(live.now)}` : account?.balance == null
      ? 'Waiting for a quote or settlement' : live.demo ? 'Simulated · Offline demo' : 'Cash plus marked positions');
  } else {
    const stale = lost || !live.account_connected || live.balance_failed || !account || serverNow() - account.time > 330;
    text('cash', live.demo ? 'Offline demo' : !live.account_connected ? 'Account disconnected'
      : stale ? 'Waiting for a refresh' : 'Available at exchange');
    text('balance-meta', account ? `${stale ? 'Stale' : account.balance == null ? 'Buying power only' : 'Confirmed'} · ${stamp(account.time)}`
      : live.demo ? 'Offline demo' : !live.account_connected ? 'Funded account disconnected'
      : live.balance_failed ? 'Exchange balance unavailable' : 'Waiting for a balance snapshot');
  }
  text('exposure', money(Number(live.basis) + Number(live.reserved)));
  text('exposure-meta', `${live.positions} open · ${money(live.reserved)} reserved${live.unresolved ? ` · ${live.unresolved} unresolved` : ''}`);
  $('exposure-meta').classList.toggle('accent', live.unresolved > 0);
  text('log-meta', `${lost ? 'Last received' : 'Updated'} · ${stamp(live.now)}`);
  if (!lost) {
    const issues = live.readiness_issues ?? [];
    text('readiness', issues.join(' · '));
    $('readiness').hidden = !issues.length;
    renderRounds(live.rounds);
    renderLogs();
  }
  renderClock();
}
async function pollLive() {
  try {
    const next = await read<Live>(`/api/status/live?mode=${mode}`);
    if (next.mode !== mode) throw new Error('Unexpected account mode');
    const refresh = live && (lost || next.exit_count !== live.exit_count ||
      (next.mode === 'live' && live.mode === 'live' && next.account_connected !== live.account_connected));
    live = next;
    clockOffset = live.now - Date.now() / 1000;
    lost = false;
    if (refresh) void loadHistory();
  } catch {
    lost = true;
  }
  renderLive();
  window.setTimeout(pollLive, 5000);
}

function draw(id: string, data: Point[], start: number, end: number, step: boolean, hover?: number) {
  const canvas = $<HTMLCanvasElement>(id);
  const context = canvas.getContext('2d');
  if (!context) return;
  const { width, height } = canvas.getBoundingClientRect();
  if (width < 110 || height < 30) return;
  const ratio = devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  context.scale(ratio, ratio);
  const left = 57, right = width - 10, top = 9, bottom = height - 25;
  const px = (time: number) => left + (right - left) * (time - start) / Math.max(1, end - start);
  const valid = data.filter((point) => point.value !== null);
  if (!valid.length) return;
  const amounts = valid.map((point) => Number(point.value));
  let min = Math.min(...amounts);
  let max = Math.max(...amounts);
  const pad = Math.max(.02, (max - min) * .1, max === min ? Math.abs(max) * .002 : 0);
  min -= pad;
  max += pad;
  const py = (amount: number) => bottom - (bottom - top) * (amount - min) / (max - min);
  context.font = '11px system-ui, sans-serif';
  context.fillStyle = '#aaa7bf';
  for (let i = 0; i < 5; i++) {
    // Snap the closest earnings gridline to the break-even level.
    const zero = step && i === Math.round(-min * 4 / (max - min));
    const value = zero ? 0 : min + (max - min) * i / 4;
    const y = py(value);
    context.strokeStyle = zero ? '#635f77' : '#29273b';
    context.setLineDash(zero ? [4, 4] : []);
    context.beginPath();
    context.moveTo(left, y);
    context.lineTo(right, y);
    context.stroke();
    context.fillText(axisUsd.format(value), 0, y + 3);
  }
  context.setLineDash([]);
  const ticks = width < 310 ? 2 : width < 540 || end - start > 86400 ? 3 : 4;
  for (let i = 0; i <= ticks; i++) {
    const time = start + (end - start) * i / ticks;
    const label = end - start > 86400 ? rangeDate(time) : tickFormat.format(time * 1000);
    const labelWidth = context.measureText(label).width;
    context.fillText(label, Math.min(right - labelWidth, Math.max(left, px(time) - labelWidth / 2)), height - 6);
  }
  context.save();
  context.beginPath();
  context.rect(left - 3, 0, right - left + 6, bottom + 4);
  context.clip();
  if (!step) {
    context.fillStyle = '#69eaff30';
    for (const point of data) {
      if (point.worker_ok === 0 && point.bucket !== undefined) {
        const offset = point.bucket * 300;
        context.fillRect(px(offset), top, px(offset + 300) - px(offset), bottom - top);
      }
    }
  }
  const last = amounts.at(-1)!;
  const color = !step ? '#69dfff' : last < 0 ? '#ff719c' : last > 0 ? '#42eabb' : '#bca5ff';
  context.strokeStyle = color;
  context.lineWidth = 2;
  const shade = context.createLinearGradient(0, top, 0, bottom);
  shade.addColorStop(0, color + '35');
  shade.addColorStop(1, color + '02');
  let previous: Point | null = null;
  let firstX = 0;
  for (let i = 0; i < data.length; i++) {
    const point = data[i];
    if (point.value === null) { previous = null; continue; }
    const x = px(point.time), y = py(Number(point.value));
    if (!previous) {
      firstX = x;
      context.beginPath();
      context.moveTo(x, y);
    } else {
      if (step) context.lineTo(x, py(Number(previous.value)));
      context.lineTo(x, y);
    }
    const next = data[i + 1];
    if (next && next.value !== null && (step || next.bucket === Number(point.bucket) + 1)) {
      previous = point;
      continue;
    }
    // Finish each continuous run separately so missing balance samples stay gaps.
    context.stroke();
    context.lineTo(x, bottom);
    context.lineTo(firstX, bottom);
    context.fillStyle = shade;
    context.fill();
    context.fillStyle = color;
    if (!previous || point === valid.at(-1)) {
      context.beginPath();
      context.arc(x, y, 2.5, 0, Math.PI * 2);
      context.fill();
    }
    previous = null;
  }
  if (hover !== undefined && hover >= left && hover <= right) {
    const t = start + (end - start) * (hover - left) / (right - left);
    const point = step ? valid.filter((item) => item.time <= t).at(-1)
      : valid.find((item) => item.bucket === Math.floor(t / 300));
    if (point) {
      const x = step ? px(t) : px(point.time);
      const y = py(Number(point.value));
      context.strokeStyle = '#6f7f94';
      context.beginPath();
      context.moveTo(x, top);
      context.lineTo(x, bottom);
      context.stroke();
      context.beginPath();
      context.arc(x, y, 3, 0, Math.PI * 2);
      context.fill();
      text(step ? 'profit-tooltip' : 'balance-tooltip', `${stamp(step ? t : point.time)} · ${money(point.value)}`);
    } else {
      text(step ? 'profit-tooltip' : 'balance-tooltip', 'No observation at this time');
    }
  }
  context.restore();
}
const trendNote = 'Cumulative P&L after fees';
const balanceNote = 'Five-minute snapshots';
function plots() {
  if (!history) return;
  draw('balance-chart', history.balances, history.start, history.end, false);
  if (view === 'trend') draw('profit-chart', history.earnings?.exits ? history.profit : [], history.start, history.end, true);
}
for (const [id, step] of [['balance-chart', false], ['profit-chart', true]] as const) {
  const canvas = $(id);
  new ResizeObserver(plots).observe(canvas);
  canvas.addEventListener('pointermove', (event) => {
    if (!history || step && !history.earnings?.exits) return;
    draw(id, step ? history.profit : history.balances, history.start, history.end, step, event.offsetX);
  });
  canvas.addEventListener('pointerleave', () => {
    if (!step || view === 'trend') text(step ? 'profit-tooltip' : 'balance-tooltip', step ? trendNote : balanceNote);
    plots();
  });
}

function renderBreakdown() {
  const start = history?.profit_start;
  const end = history?.end;
  const buckets = view === 'trend' ? undefined : history?.earnings?.[view];
  const showTable = Boolean(buckets?.length);
  $('profit-plot').hidden = showTable;
  $('breakdown').hidden = !showTable;
  if (!buckets || !buckets.length || start == null || end == null) {
    $('breakdown-rows').replaceChildren();
    text('profit-tooltip', trendNote);
    return;
  }
  const hourly = view === 'hourly';
  text('interval', hourly ? 'Hour (ET)' : 'Date (ET)');
  const largest = Math.max(...buckets.map(bucket => Math.abs(Number(bucket.pnl))));
  const rows = [...buckets].reverse().map(bucket => {
    const tr = element('tr');
    const partial = bucket.start < start || bucket.end > end;
    const when = hourly ? hourFormat.format(bucket.start * 1000) : rangeDate(bucket.start);
    const heading = element('th', when + (partial ? ' *' : ''));
    heading.scope = 'row';
    heading.title = stamp(Math.max(start, bucket.start)) + ' to ' + stamp(Math.min(end, bucket.end));
    const wins = element('td', rate(bucket.wins, bucket.count));
    wins.title = `${bucket.wins} wins · ${bucket.losses} losses · ${bucket.count - bucket.wins - bucket.losses} flat`;
    const amount = Number(bucket.pnl);
    const pnl = element('td', net(bucket.pnl), amount > 0 ? 'up-text' : amount < 0 ? 'down-text' : '');
    if (largest) pnl.style.setProperty('--share', Math.abs(amount) / largest * 100 + '%');
    if (!bucket.count) tr.className = 'muted';
    tr.append(heading, element('td', String(bucket.count)), wins, element('td', money(bucket.fees)), pnl);
    return tr;
  });
  $('breakdown-rows').replaceChildren(...rows);
  text('profit-tooltip', '* Partial interval within the selected journal range');
}

function renderHistory(state: 'ready' | 'loading' | 'error') {
  const scores = history?.earnings;
  const start = history?.profit_start;
  const period = history && start != null
    ? (start > history.start ? 'Partial · ' : '') + stamp(start) + ' to ' + stamp(history.end)
    : `No ${label} journal for this range`;
  const empty = history !== null && !scores && !history.balances.length;
  const message = state === 'loading' ? 'Loading journal'
    : state === 'ready' ? period : history ? 'Stale · ' + period : 'History unavailable';
  text('performance-period', message);
  $('performance-period').classList.toggle('muted', state !== 'error');
  $('performance-period').classList.toggle('down-text', state === 'error');
  $('retry-history').hidden = state !== 'error';
  $('performance').hidden = empty || (!history && state === 'error');
  $('history-empty').hidden = !$('performance').hidden;
  $('view-paper').hidden = paper || !empty;
  text('history-help', !history ? 'Could not load account history. Retry to get the latest results.'
    : paper ? 'Paper results will appear once the journal is available.'
    : 'Funded history begins when an account connects. Paper trading has its own results.');
  setAmount('net-pnl', scores?.net_usd ?? null);
  setAmount('per-hour', scores?.per_hour ?? null);
  setAmount('per-day', scores?.per_day ?? null);
  setAmount('per-exit', scores?.mean_net_usd ?? null);
  setAmount('hour-pnl', history?.hour ?? null);
  setAmount('day-pnl', history?.day ?? null);
  text('exit-count', scores ? `${scores.exits} recorded ${scores.exits === 1 ? 'exit' : 'exits'}` : 'After recorded fees');
  text('win-rate', scores ? rate(scores.wins, scores.exits) : blank);
  const outcomes = $('outcomes');
  outcomes.textContent = scores ? 'No exits' : blank;
  outcomes.removeAttribute('aria-label');
  const ring = $('win-ring');
  ring.hidden = !scores?.exits;
  if (scores?.exits) {
    outcomes.replaceChildren(element('b', scores.wins + 'W', 'up-text'), ' · ',
      element('b', scores.losses + 'L', 'down-text'), ` · ${scores.flat} flat`);
    outcomes.setAttribute('aria-label', `${scores.wins} wins, ${scores.losses} losses, ${scores.flat} flat`);
    ring.style.setProperty('--wins', 100 * scores.wins / scores.exits + '%');
    ring.style.setProperty('--decided', 100 * (scores.wins + scores.losses) / scores.exits + '%');
  }
  text('fees', money(scores?.fees_usd ?? null));
  text('drawdown', money(scores?.max_realized_drawdown_usd ?? null));
  const latest = history?.balances.at(-1);
  text('balance-chart-meta', latest ? 'Snapshot · ' + stamp(latest.time) : '');
  text('balance-tooltip', balanceNote);
  $('stale-legend').hidden = !history?.balances.some(point => point.worker_ok === 0);
  text('balance-empty', !history ? message : history.balances.some(point => point.value !== null) ? ''
    : paper ? 'No equity snapshots in this range' : 'No balance snapshots in this range');
  text('profit-empty', !history ? message : !scores ? period : !scores.exits ? 'No exits in this range' : '');
  renderBreakdown();
  plots();
}

async function loadHistory() {
  const request = ++historyRequest;
  try {
    const next = await read<History>(`/api/status/history?hours=${historyRange}&mode=${mode}`);
    if (next.mode !== mode || next.earnings === undefined) throw new Error('Unexpected account history');
    if (request !== historyRequest) return;
    history = next;
    renderHistory('ready');
  } catch {
    if (request !== historyRequest) return;
    renderHistory('error');
  }
}
$('retry-history').addEventListener('click', () => void loadHistory());
function selectButton(group: string, selected: HTMLButtonElement) {
  for (const item of $(group).querySelectorAll('button')) {
    item.classList.toggle('on', item === selected);
    item.setAttribute('aria-pressed', String(item === selected));
  }
}
$('views').addEventListener('click', (event) => {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>('button[data-view]');
  const next = button?.dataset.view;
  if (!button || next === view || !(next === 'trend' || next === 'hourly' || next === 'daily')) return;
  view = next;
  selectButton('views', button);
  $('breakdown').scrollTop = 0;
  renderBreakdown();
  plots();
});
$('ranges').addEventListener('click', (event) => {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>('button[data-hours]');
  if (!button || Number(button.dataset.hours) === historyRange) return;
  historyRange = Number(button.dataset.hours);
  selectButton('ranges', button);
  history = null;
  for (const id of ['balance-chart', 'profit-chart']) {
    const canvas = $<HTMLCanvasElement>(id);
    canvas.getContext('2d')?.clearRect(0, 0, canvas.width, canvas.height);
  }
  $('breakdown').scrollTop = 0;
  renderHistory('loading');
  void loadHistory();
});

function feedMeta(feed: Feed<unknown>, offline: boolean) {
  const freshness = offline ? (feed.fetched ? 'Stale · Connection lost' : 'Connection lost') : feed.status;
  return [freshness, feed.fetched && `Fetched ${stamp(feed.fetched)}`].filter(Boolean).join(' · ');
}
function renderContext(data: Context, offline: boolean) {
  const sessions = data.sessions.map((session) => {
    const row = element('div', undefined, 'status-context-line small');
    row.append(element('strong', session.name, session.active && !offline ? 'up-text' : undefined),
      element('span', !session.covered ? 'Calendar unavailable' : session.next === null ? 'Schedule unavailable'
        : `${session.active ? 'Open · Closes' : 'Closed · Opens'} ${stamp(session.next)}`, 'muted'));
    return row;
  });
  const overlaps = data.sessions.filter((session) => session.active).length > 1;
  $('sessions').replaceChildren(element('p', offline ? `Stale · ${stamp(data.now)}`
    : overlaps ? `Sessions overlap · ${stamp(data.now)}` : `Reference hours · ${stamp(data.now)}`, 'small muted'), ...sessions);

  const sentiment = data.sentiment.data;
  $('sentiment').replaceChildren(element('p', feedMeta(data.sentiment, offline), 'small muted'));
  if (sentiment) {
    $('sentiment').append(element('strong', `${sentiment.value}/100 · ${sentiment.sentiment}`, 'status-value'));
    if (sentiment.observed) $('sentiment').append(element('p', `Observed ${stamp(sentiment.observed)}`, 'small muted'));
  }
  const month = new Intl.DateTimeFormat('en-US', { month: 'long', year: 'numeric', timeZone: 'UTC' })
    .format(new Date(`${data.month}-01T00:00:00Z`));
  text('holiday-heading', month + ' calendar');
  const holidays = data.events.map((event) => {
    const row = element('article');
    const date = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
      .format(new Date(`${event.date.slice(0, 10)}T00:00:00Z`));
    row.append(element('strong', `${date} · ${event.title}`, 'small'), element('p', event.category, 'small muted'));
    return row;
  });
  $('holidays').replaceChildren(element('p', `Hebcal · ${feedMeta(data.jewish, offline)}`, 'small muted'), ...holidays,
    element('p', `NYSE through ${data.nyse_coverage} · Federal Reserve through ${data.fed_coverage}`, 'small muted'));
  if (!holidays.length) $('holidays').append(element('p', 'No events from the available calendars.', 'small muted'));

  const headlines = (data.news.data ?? []).map((item) => {
    const row = element('article');
    if (item.url && /^https:\/\//i.test(item.url)) {
      const link = element('a', item.title);
      link.href = item.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.append(link);
    } else {
      row.append(element('span', item.title));
    }
    row.append(element('p', `${item.publisher ?? 'Publisher unavailable'} · ${stamp(item.published)}`, 'small muted'));
    return row;
  });
  $('news').replaceChildren(element('p', feedMeta(data.news, offline), 'small muted'), ...headlines);
  if (data.news.data && !headlines.length) $('news').append(element('p', 'No headlines available.', 'small muted'));
}
async function pollContext() {
  try {
    context = await read<Context>('/api/status/context');
    renderContext(context, false);
    window.setTimeout(pollContext, context.news.status === 'Loading' || context.jewish.status === 'Loading' ? 15000 : 60000);
  } catch {
    if (context) renderContext(context, true);
    else for (const id of ['sessions', 'sentiment', 'holidays', 'news']) text(id, 'Connection lost');
    window.setTimeout(pollContext, 15000);
  }
}

renderClock();
void pollLive();
void loadHistory();
void pollContext();
window.setInterval(renderClock, 1000);
window.setInterval(loadHistory, 300000);
