import './styles.css';
import { readCheckbox, rememberCheckbox, saveCheckbox } from './checkbox-cookies';
import { parseMreaObservation, type MreaObservation } from './mrea-observations';
import { setupUpdates } from './updates';
import { setupManualDesk } from './manual-desk';
import {
  AreaSeries, CandlestickSeries, ColorType, CrosshairMode, LineStyle, createChart,
  type IPriceLine, type UTCTimestamp,
} from 'lightweight-charts';

type Mode = 'paper' | 'live';
type Side = 'UP' | 'DOWN';
type Kind = 'immediate' | 'limit';
const strategyLabels = { late_trend: 'Late Trend (Beta)', snipe: 'Snipe (experimental)', scalp: 'Scalping (experimental)', range_scalp: 'Range Scalping (experimental)' } as const;
type Strategy = keyof typeof strategyLabels;
type DailySchedule = Partial<Record<Strategy, string>>;
type OffHours = { enabled: boolean; start: string; end: string; percent: string };
type ScheduleScope = 'paper' | 'live' | 'preset';
const fundedNames: Strategy[] = ['late_trend', 'snipe'];
const cycleNames = (scope: ScheduleScope) => scope === 'paper' ? Object.keys(strategyLabels) as Strategy[] : fundedNames;
const shortName = (name: Strategy) => strategyLabels[name].split(' (')[0];
type Cash = string | number | null;
type Exits = { stop?: Cash; take?: Cash; trail?: Cash; timed?: number };
type Market = { asset: string; minutes: number; slug: string; index: string; start: number; end: number; target: Cash; tick: Cash; step: Cash; minimum: Cash };
type Candle = { time: number; open: number; high: number; low: number; close: number };
const volatilityFields = ['short_seconds', 'baseline_seconds', 'spike_multiplier', 'adverse_bps', 'confirmation'] as const;
type VolatilitySettings = { enabled: boolean } & Record<typeof volatilityFields[number], number>;
type VolatilityReading = { ratio?: number | null; adverse_bps?: number | null; count?: number; bid?: Cash; quantity?: Cash };
type VolatilityStatus = VolatilityReading & { status: string; reason: string };
type Position = { source: string; key: string; side: Side; slug: string; qty: Cash; basis: Cash; mark: Cash; pending: boolean; exit_bid?: Cash; settlement?: { status: string; detail: string } | null; exits: Exits; late_trend_rug_test?: boolean; rug_cashout_at?: number; volatility?: VolatilityStatus | null };
type LateTrendSizing = { enabled: boolean; confidence: Cash; fraction: Cash; base_budget: Cash; budget: Cash };
type Order = { id: string; slug: string; key: string; side: Side; mode: Mode; action: 'buy' | 'sell'; kind: Kind; limit: Cash; qty: Cash; filled: Cash; state: string; message: string; expiry: number; exits: Exits; source: string; end: number; submitted_at?: number; automation_id?: string; late_trend_risk?: { budget: Cash; before_cap: Cash; cap: Cash; remaining: Cash }; loss_recovery?: { budget: Cash; cap: Cash; deficit: Cash; target_gain: Cash }; late_trend_sizing?: LateTrendSizing; volatility?: VolatilityReading; trigger?: string; trigger_bid?: Cash; hypervisor?: { stage: string; budget: Cash; round_budget: Cash }; hypervisor_reason?: string; decision?: { max_spread?: Cash; edge_check?: { edge: Cash } } };
type Preview = { token: string; deadline: number; order: Order; estimated_gross: Cash; estimated_qty: Cash; estimated_fee: Cash; venue_fee: Cash };
type Alert = { id: string; asset: string; minutes: number; side: Side; timestamp: number; label: string };
type Signal = { side: Side; name: Strategy; status: string; time: number; maker_bid?: Cash; confidence?: Cash; late_trend_sizing?: LateTrendSizing };
type ClosedTrade = { time: number; key: string; side: Side; entry: Cash; exit: Cash; qty: Cash; fees: Cash; pnl: Cash; source: string; reason: string; held_seconds?: number | null };
const rollingWindows = ['24h', '72h'] as const;
type RollingWindow = typeof rollingWindows[number];
type Stats = {
  rolling_risk?: Record<RollingWindow, { drawdown: Cash; limit: Cash; remaining: Cash }>;
  risk_remaining?: Cash; risk_window?: RollingWindow | 'daily'; loss_limit_reason?: string | null;
  equity: Cash; cash: Cash; exposure: Cash; reserved: Cash; realized: Cash; day: Cash; day_pnl_reset_at?: number | null;
  loss_check: Cash; daily_risk_committed?: Cash; daily_risk_remaining?: Cash; snipe_risk_remaining?: Cash; late_trend_buy_cap?: Cash;
  daily_loss_limit: Cash; daily_loss_reached: boolean; daily_loss_ceiling?: Cash; daily_loss_percent?: Cash;
  daily_loss_base?: Cash; daily_drawdown?: Cash; fees: Cash; count: number; wins: number; started: number;
  groups: { key: string; source: string; count: number; pnl: Cash }[];
};
type Level = [Cash, Cash];
type Regime = { regime: string; efficiency: number | null };
type MreaTrend = Regime & { symbol: string; macro: string; trend_tf: string; range_tf: string; timestamp: number; stale: boolean };
type TradevisorTrend = { symbol: string; timestamp: number; stale: boolean; votes: (number | null)[]; long_score: number; short_score: number; relative_volume: number | null };
type LateTrendDecision = {
  time: number | null; side?: Side | null; price?: Cash; probability?: Cash; break_even?: Cash; edge?: Cash;
  available?: Cash; requested?: Cash; reason: string | null; baseline_ready?: boolean; filter_enabled?: boolean;
};
type LateTrendCheckpoint = LateTrendDecision & {
  slug: string; round_end: number; checkpoint: number; payout: Cash;
  paper_order: Pick<Order, 'side' | 'state' | 'filled' | 'qty' | 'limit' | 'submitted_at'> | null;
};
type FundedAutomation = { active: false; reason: string } | {
  active: true; revision?: string; duration_minutes: number | null; tests?: string[]; knn_margin?: Cash | null; schedule?: DailySchedule | null; scheduled?: Strategy | null; reason: string; markets: string[]; strategies: Strategy[];
  budget: Cash; max_orders: number | null; attempts: number; expires: number | null;
  max_spread?: Cash; late_trend_edge_filter?: boolean;
  late_trend_percent: Cash;
  late_trend_early_test?: boolean;
  late_trend_rug_test?: boolean;
  late_trend_slow_reversal?: boolean;
  late_trend_dynamic_sizing?: boolean;
  hypervisor_cap?: boolean; hypervisor_reference_balance?: Cash | null;
};
type State = {
  funded_tests?: string[];
  now: number; mode: Mode; key: string; demo: boolean; market: Market | null; markets: Record<string, Market | null>;
  book: { age: number; source: string; volume: Cash; fresh: boolean } | null;
  depth: Record<Side, { buy: Level[]; sell: Level[] }>; candles: Candle[];
  reference: { last: number; age: number; move: Cash } | null;
  jarvis: { reason: string | null; until?: number; expires?: number } & ({ side?: undefined } | { side: Side; win: Cash;
    price: Cash; quantity: Cash; spread: Cash; edge: Cash; room: Cash; short: Side | 'FLAT' | null;
    long: Side | 'FLAT' | null }) | null;
  reference_regime: Regime | null;
  mrea: MreaTrend | null;
  tradevisor: TradevisorTrend | null;
  tape: { time: number; price: Cash; size: Cash; tone: string }[];
  positions: Position[]; orders: Order[]; blotter: ClosedTrade[]; events: { time: number; message: string }[];
  hypervisor?: {
    sample: { quadrant: number | null; session: string; distance_usd: number | null; index_bps_s: number | null; contract_cents_s: number | null };
    entries: Record<Side, { fraction: Cash; reason: string }>; paper_enabled: boolean; paper_reference_balance?: Cash | null;
  } | null;
  auto_cash_out_price?: Cash;
  volatility_settings?: VolatilitySettings;
  paper_knn?: { enabled: boolean; margin: Cash } | null;
  funded_schedule_preset?: DailySchedule | null;
  paper_schedule?: DailySchedule | null; paper_scheduled?: Strategy | null;
  stats: Stats; signals: Signal[]; strategies: Record<Strategy, boolean>; spread: Cash; halt: boolean; alerts: Alert[]; relay: string; note: string;
  off_hours?: OffHours;
  off_hours_percent?: string;
  funded_schedule_review?: DailySchedule | null;
  funded_automation?: FundedAutomation;
  per_order_limit?: Cash;
  max_per_buy_setting?: Cash;
  exposure_limit?: Cash;
  funded_allocation?: Cash;
  can_edit_paper_equity?: boolean;
  paper_late_trend_percent: Cash;
  paper_late_trend_early_test?: boolean;
  paper_late_trend_rug_test?: boolean;
  paper_late_trend_slow_reversal?: boolean;
  paper_loss_recovery?: boolean;
  recovery_deficits?: Partial<Record<Strategy, Cash>>;
  paper_snipe_recovery?: boolean;
  paper_snipe_trend?: boolean;
  paper_snipe_edge_filter?: boolean;
  paper_snipe_runner?: boolean;
  paper_snipe_scale?: boolean;
  paper_late_trend_momentum?: boolean;
  paper_late_trend_offer_band?: boolean;
  paper_late_trend_risk_cap?: boolean;
  paper_late_trend_loss_pause?: boolean;
  paper_late_trend_cap_only?: boolean;
  paper_late_trend_hedge?: boolean;
  paper_late_trend_filter?: boolean;
  paper_late_trend_dynamic_sizing?: boolean;
  funded_hypervisor_supported?: boolean;
  funded_late_trend_dynamic_sizing_supported?: boolean;
  late_trend_offer_ceiling?: Cash;
  late_trend_min_confidence?: Cash;
  late_trend_model?: string;
  late_trend_stability?: {
    min_confidence: Cash; seconds: number; opens_after: number; closes_with_remaining: number; max_opens_after?: number;
    open_confidence?: Cash; close_confidence?: Cash; ramp_start_remaining?: number;
    automatic?: boolean; manual_opens_after?: number; auto_default?: number; auto_min?: number; auto_max?: number;
  };
  late_trend_decision?: LateTrendDecision | null;
  late_trend_decisions?: LateTrendCheckpoint[];
  account: { connected: boolean; private_stream: boolean; buying_power: Cash; balance?: Cash };
};

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const all = (selector: string) => [...document.querySelectorAll<HTMLButtonElement>(selector)];
const text = (id: string, value: string) => {
  const element = $(id);
  if (element.textContent !== value) element.textContent = value;
};
const input = (id: string) => $<HTMLInputElement>(id);
const dollar = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const numeric = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 });
const clockFormat = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
const shortTime = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' });
const shortDate = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' });
const dateFormat = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric' });
const activeStates = new Set(['working', 'partial', 'submitted', 'submitting', 'uncertain']);
const cents = (value: Cash) => value == null ? '––' : `${numeric.format(Number(value) * 100)}¢`;
const percent = (value: Cash) => value == null ? '––' : `${numeric.format(Number(value) * 100)}%`;
const edgeCents = (value: Cash) => value == null ? '––' : `${Number(value) > 0 ? '+' : ''}${cents(value)}`;
const money = (value: Cash) => value == null ? '––' : dollar.format(Number(value));
const qty = (value: Cash) => value == null ? '––' : numeric.format(Number(value));
const difference = (value: Cash) => value == null ? '––' : `${Number(value) > 0 ? '+' : ''}${money(value)}`;
const tone = (value: Cash) => Number(value) > 0 ? 'up-text' : Number(value) < 0 ? 'down-text' : 'muted';
const time = (value: number) => clockFormat.format(value * 1000);
const clean = (value: unknown) => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char] ?? char));
const adash = '––';
let state: State | undefined;
let mode: Mode = new URLSearchParams(location.search).get('mode') === 'paper' ? 'paper' : 'live';
let key = 'BTC-15';
let tab = 'blotter';
let csrf = '';
let feed: EventSource | undefined;
let receivedAt = 0;
let feedInterrupted = false;
let hasReceivedState = false;
let sessionUnavailable = false;
let changed = 0;
let selectedChart = 'candles';
let selectedRange = 'round';
let viewDirty = true;
let priceLine: IPriceLine | undefined;
let priceLineSeries: typeof candleSeries | typeof lineSeries | undefined;
let lastTarget = '';
let scope = '';
let lastChartData = '';
let currentPreview: Preview | undefined;
let toastTimer = 0;
let journalFingerprint = '';
let signalFingerprint = '';
let positionFingerprint = '';
let depthFingerprint = '';
let tapeFingerprint = '';
let exitScope = '';
let pendingPreview = false;
let limitExitSlug = '';
let dailyLossDirty = false;
let dailyPercentDirty = false;
const rollingDirty = new Set<RollingWindow>();
let savingDailyLoss = false;
let tradeLimitsDirty = false;
let savingTradeLimits = false;
let refreshingFundedBalance = false;
let connectingAccount = false;
let paperLateTrendDirty = false;
let paperLateTrendStartDirty = false;
let savingPaperLateTrendTest = false;
let savingPaperLateTrend = false;
let savingPaperLateTrendStart = false;
let savingPaperRugTest = false;
let savingPaperSlowReversal = false;
const paperStrategyTests = [
  { id: 'paper-loss-recovery', field: 'paper_loss_recovery', label: 'Loss recovery sizing' },
  { id: 'paper-snipe-recovery', field: 'paper_snipe_recovery', label: 'Snipe recovery sizing' },
  { id: 'paper-snipe-scale', field: 'paper_snipe_scale', label: 'Snipe scale-in test' },
  { id: 'paper-snipe-trend', field: 'paper_snipe_trend', label: 'Snipe trend filter' },
  { id: 'paper-snipe-edge-filter', field: 'paper_snipe_edge_filter', label: 'Snipe after-fee filter' },
  { id: 'paper-snipe-runner', field: 'paper_snipe_runner', label: 'Snipe runner test' },
  { id: 'paper-late-trend-momentum', field: 'paper_late_trend_momentum', label: 'Late Trend momentum test' },
  { id: 'paper-late-trend-risk-cap', field: 'paper_late_trend_risk_cap', label: 'Late Trend 10% risk cap' },
  { id: 'paper-late-trend-loss-pause', field: 'paper_late_trend_loss_pause', label: 'Late Trend loss pause' },
  { id: 'paper-late-trend-offer-band', field: 'paper_late_trend_offer_band', label: 'Late Trend 80–90¢ offer test' },
  { id: 'paper-late-trend-cap-only', field: 'paper_late_trend_cap_only', label: 'Late Trend entry cap only' },
  { id: 'paper-late-trend-hedge', field: 'paper_late_trend_hedge', label: 'Late Trend partial hedge' },
] as const;
const savingPaperStrategyTests = new Set<string>();
let savingPaperLateTrendFilter = false;
let savingPaperLateTrendSizing = false;
let savingVolatility = false;
let editingVolatility = false;
let savingPaperKnn = false;
let editingPaperKnn = false;
const mreaStorage = 'roundline.mrea-observations.v1';
const manualDesk = setupManualDesk({
  context: () => ({ mode, key, state,
    fresh: !sessionUnavailable && !feedInterrupted && receivedAt > 0 && Date.now() - receivedAt < 5000,
    now: state ? state.now + (Date.now() - receivedAt) / 1000 : Date.now() / 1000 }),
  api, refresh, changeMode,
});

const chart = createChart($('chart'), {
  autoSize: true,
  layout: { background: { type: ColorType.Solid, color: '#09080f' }, textColor: '#b3abc9', fontFamily: 'Menlo, monospace', fontSize: 11, attributionLogo: true },
  grid: { vertLines: { color: '#231e32' }, horzLines: { color: '#231e32' } },
  rightPriceScale: { borderColor: '#322a46', scaleMargins: { top: 0.1, bottom: 0.12 } },
  timeScale: { borderColor: '#322a46', timeVisible: true, secondsVisible: true, rightOffset: 4,
    tickMarkFormatter: (stamp: number) => time(stamp) },
  localization: { timeFormatter: (stamp: number) => `${time(stamp)} ET` },
  crosshair: { mode: CrosshairMode.Normal, vertLine: { labelBackgroundColor: '#493460' }, horzLine: { labelBackgroundColor: '#493460' } },
});
const candleSeries = chart.addSeries(CandlestickSeries, {
  upColor: '#42f5bf', downColor: '#ff6196', borderVisible: false, wickUpColor: '#42f5bf', wickDownColor: '#ff6196',
  priceLineVisible: false, lastValueVisible: true,
});
const lineSeries = chart.addSeries(AreaSeries, {
  lineColor: '#69eaff', topColor: '#69eaff40', bottomColor: '#69eaff03', lineWidth: 2,
  priceLineVisible: false, lastValueVisible: true, visible: false,
});

function toast(message: string, error = false) {
  const element = $('toast');
  element.textContent = message;
  text('toast-announcement', message);
  element.classList.toggle('error', error);
  element.hidden = false;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => { element.hidden = true; }, error ? 9000 : 4600);
}

async function api<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Roundline-Token': csrf },
    body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((entry: { msg: string }) => entry.msg).join(' · ') : data.detail;
    throw new Error(data.error || detail || `Request returned ${response.status}`);
  }
  return data;
}

function message(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

function pressed(selector: string, attr: string, value: string, cls = 'on') {
  for (const button of all(selector)) {
    const active = button.dataset[attr] === value;
    button.classList.toggle(cls, active);
    button.setAttribute('aria-pressed', String(active));
  }
}

function connect() {
  feed?.close();
  const current = ++changed;
  state = undefined;
  receivedAt = 0;
  feedInterrupted = false;
  render();
  const query = `mode=${mode}&key=${key}`;
  const update = (value: State) => {
    if (current !== changed || state && value.now < state.now) return;
    state = value;
    hasReceivedState = true;
    receivedAt = Date.now();
    render();
  };
  void api<State>(`/api/state?${query}`).then(update).catch(() => {});
  feed = new EventSource(`/api/stream?${query}`);
  feed.onopen = () => {
    if (current !== changed) return;
    feedInterrupted = false;
    void api<{ token: string }>('/api/session').then(session => {
      if (current === changed) csrf = session.token;
    }).catch(() => {});
  };
  feed.onmessage = event => update(JSON.parse(event.data) as State);
  feed.onerror = () => {
    if (current !== changed) return;
    feedInterrupted = true;
    tick();
  };
}

async function refresh() {
  const current = changed;
  const response = await api<State>(`/api/state?mode=${mode}&key=${key}`);
  if (current === changed && (!state || response.now >= state.now)) {
    state = response;
    receivedAt = Date.now();
    render();
  }
}

function changeMarket(value: string) {
  if (key === value) return;
  key = value;
  viewDirty = true;
  pressed('[data-market]', 'market', key, 'selected');
  connect();
}

function renderMode() {
  pressed('[data-mode]', 'mode', mode);
  $<HTMLAnchorElement>('status-link').href = mode === 'paper' ? '/status?mode=paper' : '/status';
}

function changeMode(value: Mode) {
  if (mode === value) return;
  mode = value;
  editingVolatility = false;
  $<HTMLDetailsElement>('volatility-control').open = false;
  editingPaperKnn = false;
  $<HTMLDetailsElement>('paper-knn-control').open = false;
  const url = new URL(location.href);
  if (mode === 'paper') url.searchParams.set('mode', mode);
  else url.searchParams.delete('mode');
  history.replaceState(null, '', url);
  renderMode();
  connect();
}

function durationLabel(seconds: number) {
  return `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
}

function countdown(value: number | undefined, now: number) {
  return value ? durationLabel(Math.ceil(Math.max(0, value - now))) : '––:––';
}

function checkLateTrendStart(field: HTMLInputElement, maximum: number) {
  const [minutes, seconds] = field.value.split(':').map(Number);
  const elapsed = minutes * 60 + seconds;
  field.setCustomValidity(elapsed > maximum ? `Enter a start time through ${durationLabel(maximum)} elapsed.` : '');
  return elapsed;
}

function updateStatus() {
  const current = state && Date.now() - receivedAt < 4500;
  const status = $('feed-status');
  const label = sessionUnavailable ? 'Connection unavailable'
    : feedInterrupted || (state && !current) ? 'Reconnecting'
      : !state ? hasReceivedState ? 'Loading market' : 'Connecting'
        : state.demo ? 'Offline demo'
          : state.book ? `${state.book.source} · ${state.book.age.toFixed(0)}s${state.book.fresh ? '' : ' old'}`
            : 'Waiting for round';
  text('feed-label', label);
  const healthy = Boolean(current && !feedInterrupted && state?.book?.fresh);
  status.classList.toggle('online', healthy);
  status.classList.toggle('warn', !healthy);
}

function renderJarvis(now: number) {
  const row = state?.jarvis;
  $('jarvis').hidden = !row;
  if (!row) return;
  const stale = feedInterrupted || sessionUnavailable || now >= (row.expires ?? Infinity)
    || Date.now() - receivedAt >= 5000;
  const closed = row.until != null && now >= row.until;
  const reason = stale ? 'Waiting for fresh data' : closed ? 'Opening six minutes ended' : row.reason;
  const timer = row.until && !closed ? ` · ${countdown(row.until, now)} left in window` : '';
  text('jarvis-status', (reason ? `WAIT · ${reason}` : `${row.side} candidate`) + timer);
  $('jarvis-status').classList.toggle('accent', !reason);
  text('jarvis-detail', stale || closed || !row.side ? '' :
    `${row.side} estimate ${percent(row.win)} · Ask ${cents(row.price)} × ${qty(row.quantity)}`
    + ` · Net edge ${edgeCents(row.edge)} · Net room ${cents(row.room)} · Spread ${cents(row.spread)}`
    + ` · 15m ${row.short ?? '…'} / 40m ${row.long ?? '…'}`);
}

function tick() {
  manualDesk.render();
  const now = state ? state.now + (Date.now() - receivedAt) / 1000 : Date.now() / 1000;
  renderJarvis(now);
  text('clock', `${time(now)} ET`);
  text('countdown', countdown(state?.market?.end, now));
  for (const button of all('[data-market]')) {
    const market = state?.markets[button.dataset.market!];
    const timer = button.querySelector('strong')!;
    const remaining = countdown(market?.end, now);
    if (timer.textContent !== remaining) timer.textContent = remaining;
  }
  updateStatus();
  if (currentPreview && $<HTMLDialogElement>('approval').open) {
    const remaining = Math.max(0, Math.ceil(currentPreview.deadline - now));
    if (!pendingPreview) {
      $<HTMLButtonElement>('confirm').disabled = remaining === 0;
      text('approval-clock', remaining ? `Quote expires in ${remaining}s` : '');
      if (!remaining) text('approval-status', 'Quote expired. Go back for a fresh review.');
    }
  }
}

function render() {
  const market = state?.market;
  const perBuyLimit = state?.per_order_limit ?? 5;
  input('automation-budget').max = String(perBuyLimit);
  input('per-buy-limit').max = String(state?.max_per_buy_setting ?? 15);
  text('per-buy-cap', money(perBuyLimit));
  text('open-exposure-cap', money(state?.exposure_limit ?? 15));
  text('automation-exposure-cap', money(state?.exposure_limit ?? 15));
  const asset = key.startsWith('BTC') ? 'Bitcoin' : 'Ether';
  text('chart-heading', `${asset} · 15 minute`);
  text('round-window', market ? `${shortTime.format(market.start * 1000)} – ${shortTime.format(market.end * 1000)} ET` : 'Waiting for round');
  text('ref-price', money(state?.reference?.last ?? null));
  text('threshold', money(market?.target ?? null));
  const delta = state?.reference && market ? state.reference.last - Number(market.target) : null;
  text('delta', difference(delta));
  $('delta').className = tone(delta);
  text('index-source', market?.index ?? '');
  text('reference-note', state?.reference ? `Index updated ${state.reference.age.toFixed(0)}s ago` : 'Waiting for index data');
  const regime = state?.reference_regime;
  const mrea = state?.mrea;
  text('index-regime', regime ? `${regime.regime} · ER ${regime.efficiency?.toFixed(2)}` : 'Waiting for index data');
  text('mrea-trend', mrea ? `${mrea.macro} · ${mrea.regime}${mrea.stale ? ' · STALE' : ''}` : 'Waiting for trend updates');
  text('mrea-detail', mrea
    ? `${mrea.symbol} · ${mrea.trend_tf} macro / ${mrea.range_tf} range · ${time(mrea.timestamp)} ET${mrea.efficiency == null ? '' : ` · ER ${mrea.efficiency.toFixed(2)}`}`
    : '');
  $('mrea-trend').classList.toggle('muted', Boolean(mrea?.stale));
  const tv = state?.tradevisor;
  const up = tv?.votes.filter(v => v === 1).length ?? 0;
  const down = tv?.votes.filter(v => v === -1).length ?? 0;
  const available = tv?.votes.filter(v => v !== null).length ?? 0;
  text('tradevisor-trend', tv ? `${up} bullish / ${down} bearish · ${available}/6 available${tv.stale ? ' · STALE' : ''}` : 'Waiting for indicator updates');
  text('tradevisor-detail', tv ? `${tv.symbol} · L/S ${tv.long_score}/${tv.short_score} · ${time(tv.timestamp)} ET · Context only` : '');
  $('tradevisor-trend').classList.toggle('muted', Boolean(tv?.stale));
  const gate = $<HTMLButtonElement>('gate');
  gate.disabled = !state || mode === 'live' && (!state.account.connected || state.demo);
  gate.classList.toggle('resume', Boolean(state?.halt));
  text('gate-label', state?.halt ? mode === 'live' ? 'Arm funded entries' : 'Resume entries' : 'Pause entries');
  $<HTMLAnchorElement>('export').href = `/api/blotter.csv?mode=${mode}`;
  const editEquity = $<HTMLButtonElement>('edit-paper-equity');
  editEquity.hidden = state?.can_edit_paper_equity !== true;
  editEquity.disabled = state?.stats.equity == null;
  editEquity.title = editEquity.disabled ? 'Equity is unavailable while an open paper position awaits a quote or settlement.' : '';
  renderChart();
  renderDepth();
  renderTape();
  renderPositions();
  renderSignals();
  renderJournal();
  renderSettings();
  tick();
}

function renderChart() {
  const data = state?.candles ?? [];
  const market = state?.market;
  const nextScope = market?.slug ?? key;
  if (scope !== nextScope) { viewDirty = true; scope = nextScope; }
  const signature = JSON.stringify(data);
  if (signature !== lastChartData) {
    lastChartData = signature;
    candleSeries.setData(data.map(row => ({ ...row, time: row.time as UTCTimestamp })));
    lineSeries.setData(data.map(row => ({ value: row.close, time: row.time as UTCTimestamp })));
  }
  const targetKey = `${selectedChart}:${market?.target ?? ''}`;
  if (targetKey !== lastTarget) {
    if (priceLine && priceLineSeries) priceLineSeries.removePriceLine(priceLine);
    priceLine = undefined;
    lastTarget = targetKey;
    if (market?.target != null) {
      priceLineSeries = selectedChart === 'candles' ? candleSeries : lineSeries;
      priceLine = priceLineSeries.createPriceLine({
        price: Number(market.target), color: '#69eaff', lineWidth: 1, lineStyle: LineStyle.Dashed,
        axisLabelVisible: true, title: 'TO BEAT',
      });
    }
  }
  $('chart-empty').hidden = Boolean(data.length);
  if (!data.length) return;
  if (viewDirty) {
    const through = data.at(-1)!.time;
    const from = selectedRange === 'round' ? market?.start ?? through - 300 : through - Number(selectedRange);
    if (data.length >= 2 && from < through) chart.timeScale().setVisibleRange({ from: from as UTCTimestamp, to: (through + 10) as UTCTimestamp });
    else chart.timeScale().fitContent();
    viewDirty = false;
  }
}

function empty(messageText: string) {
  return `<p class="empty">${clean(messageText)}</p>`;
}

function renderDepth() {
  const depth = state?.depth;
  const spread = depth?.UP.sell[0] && depth.UP.buy[0] ? Number(depth.UP.buy[0][0]) - Number(depth.UP.sell[0][0]) : null;
  text('spread', spread == null ? '–– spread' : `${cents(spread)} spread`);
  const hash = JSON.stringify(depth);
  if (hash === depthFingerprint) return;
  depthFingerprint = hash;
  const columns = (['UP', 'DOWN'] as Side[]).map(outcome => {
    const book = depth?.[outcome];
    const asks = book?.buy.slice(0, 4).reverse() ?? [];
    const bids = book?.sell.slice(0, 4) ?? [];
    if (!asks.length && !bids.length) return `<div class="depth-side"><div class="depth-title"><span>${outcome}</span><span>SIZE</span></div>${empty('No quotes')}</div>`;
    const max = Math.max(...[...asks, ...bids].map(row => Number(row[1])), 1);
    const rows = (levels: Level[], type: 'offer' | 'bid') => levels.map(([p, q]) =>
      `<div class="depth-level ${type === 'offer' ? 'down-text' : 'up-text'}" aria-label="${outcome} ${type} at ${cents(p)}, ${qty(q)} contracts"><i style="width:${Math.round(Number(q) / max * 100)}%"></i><span>${cents(p)}</span><span>${qty(q)}</span></div>`,
    ).join('');
    return `<div class="depth-side"><div class="depth-title"><span>${outcome} PRICE</span><span>SIZE</span></div>${rows(asks, 'offer')}<div class="depth-divider">BIDS</div>${rows(bids, 'bid')}</div>`;
  });
  $('depth').innerHTML = columns.join('');
}

function replaceLiveControls(id: string, html: string) {
  const region = $(id);
  const focused = document.activeElement;
  const focusKey = focused instanceof HTMLElement && region.contains(focused) ? focused.dataset.focusKey : undefined;
  region.innerHTML = html;
  if (focusKey) {
    const replacement = [...region.querySelectorAll<HTMLButtonElement>('button[data-focus-key]:not(:disabled)')]
      .find(button => button.dataset.focusKey === focusKey);
    (replacement ?? region).focus({ preventScroll: true });
  }
}

function table(headers: string[], rows: string[][], label?: string) {
  const region = label ? ` role="region" aria-label="${clean(label)}" tabindex="0"` : '';
  return `<div class="table-wrap"${region}><table><thead><tr>${headers.map(header => `<th scope="col">${header}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function renderTape() {
  const tape = state?.tape ?? [];
  const source = !state ? 'Waiting' : state.demo ? 'SIMULATED' : state?.book?.source === 'WebSocket' ? 'STREAM' : 'SIGNED FEED';
  text('tape-source', source);
  const fingerprint = JSON.stringify([tape, source]);
  if (fingerprint === tapeFingerprint) return;
  tapeFingerprint = fingerprint;
  const before = $('tape').scrollTop;
  $('tape').innerHTML = tape.length ? table(['TIME ET', 'UP PRICE', 'SIZE'], tape.map(row => [
    time(row.time), `<span class="${row.tone === 'up' ? 'up-text' : 'down-text'}">${cents(row.price)}</span>`, qty(row.size),
  ])) : empty(!state ? 'Waiting for trade data…' : state.demo ? 'Simulated trades will appear here.' : 'Trade prints appear with a signed market stream.');
  $('tape').scrollTop = before;
}

function drawExitInputs(values: Exits = {}) {
  for (const name of ['stop', 'take', 'trail'] as const) {
    input(name).value = values[name] == null ? '' : String(Number((Number(values[name]) * 100).toFixed(2)));
  }
  input('timed').value = values.timed == null ? '' : String(values.timed);
}

function volatilityReading(reading: VolatilityReading) {
  if (reading.ratio == null || reading.adverse_bps == null) return '';
  const bid = reading.bid == null ? '' : ` · bid ${cents(reading.bid)}`;
  return `${numeric.format(reading.ratio)}× · ${numeric.format(reading.adverse_bps)} bp adverse · ${reading.count} confirmed${bid}`;
}

function renderVolatility() {
  const settings = state?.mode === mode ? state.volatility_settings : undefined;
  $('volatility-control').hidden = !settings;
  if (!settings) return;
  const label = mode === 'paper' ? 'Paper' : 'Funded';
  text('volatility-heading', `${label} volatility cash-out · ${settings.enabled ? 'On' : 'Off'}`);
  text('volatility-enable-label', `Enable ${label.toLowerCase()} volatility cash-out`);
  text('volatility-help', mode === 'paper'
    ? 'Applies to open and future PolySniper15m BTC and ETH 15m positions.'
    : 'Can sell real contracts in managed BTC and ETH 15-minute positions. Arm funded entries first. This setting resets when the worker restarts.');
  if (!editingVolatility && !savingVolatility) {
    input('volatility-enabled').checked = readCheckbox(`volatility-enabled-${mode}`) ?? settings.enabled;
    for (const field of volatilityFields) input(`volatility-${field}`).value = String(settings[field]);
  }
  $<HTMLButtonElement>('save-volatility').disabled = savingVolatility;
}

function renderPaperKnn() {
  const settings = mode === 'paper' && state?.mode === 'paper' ? state.paper_knn : null;
  $('paper-knn-control').hidden = !settings;
  if (!settings) return;
  text('paper-knn-heading', `KNN take profit · ${settings.enabled ? 'On' : 'Off'}`);
  const enabled = input('paper-knn-enabled');
  const margin = input('paper-knn-margin');
  if (!editingPaperKnn) {
    enabled.checked = settings.enabled;
    margin.value = String(Number((Number(settings.margin) * 100).toFixed(2)));
  }
  enabled.disabled = margin.disabled = savingPaperKnn;
  $<HTMLButtonElement>('save-paper-knn').disabled = savingPaperKnn || !editingPaperKnn;
}

function renderPositions() {
  renderVolatility();
  renderPaperKnn();
  const positions = state?.positions ?? [];
  const autoCashOutPrice = state?.auto_cash_out_price;
  $('auto-cash-out-note').hidden = autoCashOutPrice == null;
  text('auto-cash-out-note', autoCashOutPrice == null ? '' :
    `Strategy and legacy positions automatically attempt to cash out at ${cents(autoCashOutPrice)} or higher when a fresh bid is available. Manual desk positions use their selected rules. Late Trend positions may hold when the reference price is sufficiently favorable.`);
  text('position-count', `${positions.length} OPEN`);
  const current = positions.find(position => position.slug === state?.market?.slug);
  const existingScope = `${mode}:${key}:${current?.slug ?? 'draft'}`;
  if (existingScope !== exitScope) { exitScope = existingScope; drawExitInputs(current?.exits); }
  $('exit-details').hidden = !current;
  const fingerprint = JSON.stringify([positions.map(({ mark: _mark, exit_bid, volatility, ...position }) => ({
    ...position, exitReady: exit_bid != null, volatility: volatility && [volatility.status, volatility.reason],
  })), state?.market?.slug, state?.book?.fresh]);
  if (fingerprint !== positionFingerprint) {
    positionFingerprint = fingerprint;
    $('positions').innerHTML = !positions.length ? empty(state ? 'No open positions.' : 'Waiting for position data…') : positions.map(position => {
      const selectable = position.key === 'BTC-15' || position.key === 'ETH-15';
      const working = !position.pending && (selectable
        ? state?.market?.slug === position.slug && Boolean(state.book?.fresh) : position.exit_bid != null);
      const rugStatus = position.late_trend_rug_test && !position.pending
        ? `<small>${position.rug_cashout_at != null ? 'Rug cash-out triggered' : 'Rug cash-out test armed'}</small>` : '';
      const v = position.volatility;
      const volatilityStatus = v && !position.pending ? `<small>Volatility · ${clean(v.status)} · ${clean(v.reason)}</small>` : '';
      const settlement = position.settlement;
      const settlementDetail = settlement ? `<small>${clean(settlement.detail)}</small>` : '';
      const positionStatus = position.pending ? clean(settlement?.status || 'Awaiting settlement')
        : `<span data-position-mark="${clean(position.slug)}"></span>`;
      return `<div class="position-row">
        <div class="position-info">
          <div class="position-title"><b>${clean(position.key)} · ${clean(position.side)}</b>${positionStatus}</div>
          <small>${qty(position.qty)} contracts</small>${settlementDetail}${rugStatus}${volatilityStatus}
        </div>
        <div class="position-actions">${position.pending ? '' : working ? `<button class="secondary" data-exit="0.5" data-position="${clean(position.slug)}">Half</button><button class="secondary" data-exit="1" data-position="${clean(position.slug)}">Cash-out</button><button class="secondary" data-sell-limit="${clean(position.slug)}">Limit</button>` : selectable ? `<button class="secondary" data-open="${clean(position.key)}">Open market</button>` : ''}</div></div>`;
    }).join('');
  }

  // Quote-only ticks must update both the value and its color without replacing focused buttons.
  for (const value of $('positions').querySelectorAll<HTMLElement>('[data-position-mark]')) {
    const position = positions.find(item => item.slug === value.dataset.positionMark);
    const pnl = position?.mark == null || position.basis == null ? null : Number(position.mark) - Number(position.basis);
    const result = Number.isFinite(pnl) ? pnl : null;
    value.textContent = result == null ? 'Mark unavailable' : difference(result);
    value.closest('.position-row')!.className = `position-row ${tone(result)}`;
  }
}

let savingHypervisor = false;
let editingHypervisorReference = false;
let savingHypervisorReference = false;
function renderHypervisor() {
  const risk = state?.key === key && state.mode === mode ? state.hypervisor : null;
  $('hypervisor-panel').hidden = !risk;
  if (!risk) return;
  const { sample, entries } = risk;
  const value = (v: number | null, unit: string) => v == null ? adash : `${numeric.format(v)}${unit}`;
  text('hypervisor-reading', `Hour Q${sample.quadrant} · NYSE ${sample.session.toLowerCase()}`);
  text('hypervisor-prices', `Index minus target ${value(sample.distance_usd, ' USD')} · Index ${value(sample.index_bps_s, ' bp/s')} · UP midpoint ${value(sample.contract_cents_s, ' ¢/s')}`);
  text('hypervisor-entry', (['UP', 'DOWN'] as const).map(s => `${s} ${numeric.format(Number(entries[s].fraction) * 100)}% · ${entries[s].reason}`).join(' | '));
  const button = $<HTMLButtonElement>('hypervisor-toggle');
  button.hidden = mode !== 'paper';
  button.disabled = savingHypervisor;
  text('hypervisor-toggle', risk.paper_enabled ? 'Disable paper hypervisor' : 'Enable paper hypervisor');
  $('paper-hypervisor-reference-form').hidden = mode !== 'paper';
  const reference = input('paper-hypervisor-reference');
  if (!editingHypervisorReference) reference.value = String(risk.paper_reference_balance ?? '');
  reference.disabled = savingHypervisorReference;
  $<HTMLButtonElement>('save-paper-hypervisor-reference').disabled = savingHypervisorReference;
  if (mode === 'paper') {
    const active = state?.paper_late_trend_cap_only
      ? 'New Late Trend rounds use the entry cap only. Other strategies keep full management.'
      : 'Applies sizing and stops to enabled BTC and ETH paper strategies. Allows one scale-in and one re-entry per round.';
    text('hypervisor-mode', risk.paper_enabled ? active : 'Paper Hypervisor is off. Entry caps and stops are inactive.');
  } else {
    text('hypervisor-mode', state?.funded_automation?.active && state.funded_automation.hypervisor_cap ? 'Funded session cap active.' : 'Guidance only. Select the entry cap when arming a funded session.');
  }
}
$('hypervisor-toggle').addEventListener('click', () => {
  if (mode !== 'paper' || !state?.hypervisor || savingHypervisor) return;
  const enabled = !state.hypervisor.paper_enabled;
  savingHypervisor = true;
  renderHypervisor();
  run(command('/api/paper-hypervisor', { enabled }, `Paper hypervisor ${enabled ? 'enabled' : 'disabled'}`)
    .finally(() => { savingHypervisor = false; renderHypervisor(); }));
});

input('paper-hypervisor-reference').addEventListener('input', () => { editingHypervisorReference = true; });
$('paper-hypervisor-reference-form').addEventListener('submit', event => {
  event.preventDefault();
  if (mode !== 'paper' || savingHypervisorReference) return;
  const reference_balance = input('paper-hypervisor-reference').value || null;
  savingHypervisorReference = true;
  renderHypervisor();
  run(command('/api/paper-hypervisor-reference', { reference_balance }, 'Paper Hypervisor sizing saved')
    .then(() => { editingHypervisorReference = false; })
    .finally(() => { savingHypervisorReference = false; renderHypervisor(); }));
});

function renderFundedHypervisorReference() {
  const enabled = Boolean(state?.funded_hypervisor_supported && input('automation-hypervisor').checked);
  $('automation-hypervisor-reference-control').hidden = !enabled;
  input('automation-hypervisor-reference').disabled = !enabled;
}
input('automation-hypervisor').addEventListener('change', renderFundedHypervisorReference);

function setupCycle(scope: ScheduleScope, schedule?: DailySchedule | null) {
  const defaults = { late_trend: '08:15', snipe: '16:30' };
  const starts: DailySchedule = schedule ?? (scope === 'preset' ? state?.funded_schedule_review : null) ?? defaults;
  const hours = state?.off_hours;
  const container = $(scope + '-times');
  container.innerHTML = `<label><input type="checkbox" id="${scope}-daily"> Daily entry schedule (ET)</label>
    <div id="${scope}-windows">
      <p>Each start replaces the previous strategy until the next start, every day. Exits continue.
      ${scope === 'paper' ? 'Enable each scheduled bot separately. Blank times block entries.' : scope === 'preset' ? 'Set a different start for each strategy.' : 'Select both strategies above and set different start times.'}</p>
      <div class="automation-limits">${cycleNames(scope).map(name =>
        `<label><span>${shortName(name)}</span><input type="time" id="${scope}-start-${name}"></label>`).join('')}</div>
    </div>`;
  for (const name of cycleNames(scope)) input(scope + '-start-' + name).value = starts[name] ?? '';
  const enabled = input(scope + '-daily');
  enabled.checked = !!schedule;
  $(scope + '-windows').hidden = !enabled.checked;
  enabled.onchange = () => {
    $(scope + '-windows').hidden = !enabled.checked;
  };
  if (!hours) return;
  container.insertAdjacentHTML('beforeend', `<div class="off-hours">
    <label><input type="checkbox" id="${scope}-off-hours"> Off-hours sizing (ET)</label>
    <fieldset id="${scope}-off-fields">
      <p>Use a share of each bot’s normal buy budget during this window. Manual orders and exits stay unchanged.</p>
      <div class="automation-limits">
        <label><span>Start</span><input type="time" id="${scope}-off-start" required></label>
        <label><span>End</span><input type="time" id="${scope}-off-end" required></label>
        <label><span>Share of normal budget</span>
          <select id="${scope}-off-size"><option value="50">50%</option><option value="25">25%</option><option value="custom">Custom</option></select>
        </label>
        <label><span>Custom share (%)</span><input id="${scope}-off-custom" type="number" min=".01" max="100" step=".01" required></label>
      </div>
    </fieldset>
  </div>`);
  const toggle = input(scope + '-off-hours');
  const fields = $<HTMLFieldSetElement>(scope + '-off-fields');
  const start = input(scope + '-off-start');
  const end = input(scope + '-off-end');
  const size = $<HTMLSelectElement>(scope + '-off-size');
  const custom = input(scope + '-off-custom');
  toggle.checked = hours.enabled;
  start.value = hours.start;
  end.value = hours.end;
  size.value = [50, 25].includes(Number(hours.percent)) ? String(Number(hours.percent)) : 'custom';
  custom.value = hours.percent;
  const update = () => {
    fields.hidden = fields.disabled = !toggle.checked;
    custom.parentElement!.hidden = custom.disabled = size.value !== 'custom';
    end.setCustomValidity(end.value && end.value === start.value ? 'Choose two different times.' : '');
  };
  for (const control of [toggle, start, end, size]) control.oninput = update;
  update();
}

function readCycle(scope: ScheduleScope) {
  const schedule: DailySchedule | null = input(scope + '-daily').checked ? {} : null;
  if (schedule) {
    for (const name of cycleNames(scope)) {
      const field = input(scope + '-start-' + name);
      if (field.value) schedule[name] = field.value;
    }
  }
  const toggle = input(scope + '-off-hours');
  if (!toggle) return { schedule };
  const start = input(scope + '-off-start');
  const end = input(scope + '-off-end');
  const size = $<HTMLSelectElement>(scope + '-off-size');
  const custom = input(scope + '-off-custom');
  if (!toggle.checked) return { schedule, off_hours: { ...state?.off_hours, enabled: false } };
  if (![start, end, custom].every(control => control.reportValidity())) return null;
  return { schedule, off_hours: {
    enabled: true, start: start.value, end: end.value, percent: size.value === 'custom' ? custom.value : size.value,
  } };
}

$('funded-cycle').addEventListener('click', () => {
  const session = state?.funded_automation;
  if (session?.active && session.revision) {
    $('automation-setup').click();
    $('live-times').scrollIntoView({ block: 'center' });
    return;
  }
  setupCycle('preset', session?.active ? session.schedule : state?.funded_schedule_preset);
  $<HTMLFieldSetElement>('preset-times').disabled = !!session?.active;
  $('save-preset').hidden = !!session?.active;
  text('preset-info', session?.active
    ? 'Current session. Stop funded automation before changing the schedule.'
    : state?.funded_schedule_review ? 'The previous schedule includes a retired strategy. Check Daily entry schedule to review the remaining times, or save with it off to clear the schedule.'
    : 'Saves your selections for the next funded setup. You still need to arm entries and confirm automation.');
  text('preset-error', '');
  $<HTMLDialogElement>('funded-cycle-dialog').showModal();
});
$('save-preset').addEventListener('click', () => {
  const settings = readCycle('preset');
  if (!settings) return;
  const save = $<HTMLButtonElement>('save-preset');
  save.disabled = true;
  void command('/api/funded-schedule-preset', settings, 'Funded schedule preference saved')
    .then(() => $<HTMLDialogElement>('funded-cycle-dialog').close())
    .catch(error => text('preset-error', message(error)))
    .finally(() => { save.disabled = false; });
});

$('paper-cycle').addEventListener('toggle', () => {
  if ($<HTMLDetailsElement>('paper-cycle').open) setupCycle('paper', state?.paper_schedule);
  renderSignals();
});
$('save-cycle').addEventListener('click', () => {
  const settings = readCycle('paper');
  if (!settings) return;
  run(command('/api/paper-schedule', settings, 'Paper schedule saved')
    .then(() => { $<HTMLDetailsElement>('paper-cycle').open = false; }));
});

function deficitLabel(value: Cash) {
  return Number(value) > 0 && Number(value) < .01 ? '&lt;$0.01' : money(value);
}

function renderSignals() {
  const stats = state?.mode === mode ? state.stats : undefined;
  const remaining = stats?.risk_remaining ?? stats?.daily_risk_remaining;
  const windowName = stats?.risk_window ?? 'daily';
  const riskLimit = windowName === 'daily' ? stats?.daily_loss_limit : stats?.rolling_risk?.[windowName].limit;
  const riskLabel = windowName === 'daily' ? 'Daily' : windowName + ' rolling';
  const waiting = stats?.daily_loss_percent != null && stats.daily_loss_base == null;
  const riskText = remaining == null ? '' : waiting ? 'Waiting for today’s buying power · New buys blocked' :
    `${riskLabel} risk remaining · ${money(remaining)} of ${money(riskLimit ?? null)}`
    + (Number(remaining) === 0 ? ' · New buys blocked' : '');
  for (const id of ['strategy-risk', 'settings-risk']) {
    $(id).hidden = !riskText;
    $(id).classList.toggle('down-text', Number(remaining) === 0);
    text(id, riskText);
  }
  renderHypervisor();
  $('automation-hypervisor-control').hidden = !state?.funded_hypervisor_supported;
  renderFundedHypervisorReference();
  const automation = state?.funded_automation;
  if (state?.spread != null && document.activeElement !== input('spread-limit')) {
    input('spread-limit').value = String(Math.round(Number(state.spread) * 100));
  }
  text('strategy-mode', mode === 'paper' ? 'PAPER BOTS' : automation?.active ? 'FUNDED ACTIVE' : 'FUNDED');
  $('strategy-mode').classList.toggle('funded', mode === 'live');
  const hours = state?.off_hours;
  const showHours = hours?.enabled && state?.mode === mode;
  const activeHours = showHours && (mode === 'paper' || automation?.active) && Number(state?.off_hours_percent) < 100;
  $('off-hours-status').hidden = !showHours;
  $('off-hours-status').classList.toggle('active', !!activeHours);
  const hoursLabel = activeHours ? 'Off-hours active' : mode === 'live' && !automation?.active ? 'Saved off-hours' : 'Off-hours';
  text('off-hours-status', showHours
    ? `${hoursLabel} · ${hours.start}–${hours.end} ET · ${Number(hours.percent)}% of normal buy budget` : '');
  const scheduled = mode === 'paper' ? state?.paper_scheduled : automation?.active ? automation.scheduled : null;
  $('funded-cycle').hidden = mode !== 'live' || state?.funded_schedule_preset === undefined;
  text('funded-cycle', automation?.active
    ? scheduled ? 'Funded window · ' + shortName(scheduled) : showHours ? 'Funded schedule · Off-hours' : 'Funded schedule · Off'
    : state?.funded_schedule_review ? 'Review funded schedule'
    : state?.funded_schedule_preset || showHours ? 'Funded schedule · Saved' : 'Funded schedule');
  $('paper-cycle').hidden = mode === 'live' || state?.paper_schedule === undefined;
  text('cycle-status', 'Daily schedule' + (state?.off_hours ? ' & off-hours' : '')
    + (state?.paper_scheduled ? ' · ' + shortName(state.paper_scheduled) + ' window (ET)' : '')
    + (!state?.paper_scheduled && !showHours && !$<HTMLDetailsElement>('paper-cycle').open ? ' · Off' : ''));
  $('paper-strategy-control').hidden = mode === 'live';
  $('paper-late-trend-control').hidden = mode === 'live';
  // The browser can load a new frontend while a funded session still uses the previous worker.
  const legacyLateTrend = state?.paper_late_trend_early_test != null;
  const paperCanTest = mode === 'paper' && legacyLateTrend;
  $('paper-late-trend-test-control').hidden = !paperCanTest;
  $('paper-late-trend-test-help').hidden = !paperCanTest;
  const paperTest = input('paper-late-trend-test');
  if (!savingPaperLateTrendTest) paperTest.checked = state?.paper_late_trend_early_test === true;
  paperTest.disabled = !paperCanTest || savingPaperLateTrendTest;
  const paperCanRugTest = mode === 'paper' && state?.paper_late_trend_rug_test != null;
  $('paper-late-trend-rug-control').hidden = !paperCanRugTest;
  $('paper-late-trend-rug-help').hidden = !paperCanRugTest;
  const canSlow = mode === 'paper' && key.endsWith('-15') && state?.paper_late_trend_slow_reversal != null;
  $('paper-slow-reversal-control').hidden = !canSlow;
  $('paper-slow-reversal-help').hidden = !canSlow;
  const slow = input('paper-slow-reversal');
  if (!savingPaperSlowReversal) slow.checked = state?.paper_late_trend_slow_reversal === true;
  slow.disabled = !canSlow || savingPaperSlowReversal;
  for (const { id, field } of paperStrategyTests) {
    const available = mode === 'paper' && key.endsWith('-15') && state?.[field] != null;
    const saving = savingPaperStrategyTests.has(id);
    $(`${id}-control`).hidden = !available;
    $(`${id}-help`).hidden = !available;
    const checkbox = input(id);
    if (!saving) checkbox.checked = state?.[field] === true;
    const exclusive = ['paper_loss_recovery', 'paper_snipe_scale', 'paper_snipe_runner', 'paper_snipe_recovery'] as const;
    const conflict = exclusive.some(test => test === field)
      && exclusive.some(test => test !== field && state?.[test]);
    checkbox.disabled = !available || saving || !!conflict;
  }
  const rugTest = input('paper-late-trend-rug-test');
  if (!savingPaperRugTest) rugTest.checked = state?.paper_late_trend_rug_test === true;
  rugTest.disabled = !paperCanRugTest || savingPaperRugTest;
  const paperPercent = input('paper-late-trend-percent');
  if (!paperLateTrendDirty && state?.paper_late_trend_percent != null) paperPercent.value = String(state.paper_late_trend_percent);
  paperPercent.disabled = !state || savingPaperLateTrend;
  $<HTMLButtonElement>('save-late-trend-percent').disabled = !state || savingPaperLateTrend || !paperLateTrendDirty;
  const paperTiming = state?.late_trend_stability;
  const paperCanEditStart = mode === 'paper' && key.endsWith('-15') && paperTiming?.max_opens_after != null;
  const paperStart = input('paper-late-trend-start');
  const paperAuto = input('paper-late-trend-start-auto');
  $('paper-late-trend-start-control').hidden = !paperCanEditStart;
  paperAuto.parentElement!.hidden = paperTiming?.automatic == null;
  if (!paperLateTrendStartDirty && paperTiming) {
    paperStart.value = durationLabel(paperTiming.manual_opens_after ?? paperTiming.opens_after);
    paperAuto.checked = paperTiming.automatic === true;
  }
  paperAuto.disabled = !paperCanEditStart || savingPaperLateTrendStart;
  paperStart.disabled = paperAuto.disabled || paperAuto.checked;
  $('paper-late-trend-manual-start').hidden = paperAuto.checked;
  $('paper-late-trend-start-status').hidden = !paperAuto.checked;
  text('paper-late-trend-start-status', paperTiming?.automatic
    ? `This round opens at ${durationLabel(paperTiming.opens_after)} elapsed${paperTiming.opens_after === paperTiming.auto_default ? ' (default)' : ''}.`
    : 'Auto starts at 06:30 by default and learns within 05:00–11:00.');
  $<HTMLButtonElement>('save-paper-late-trend-start').disabled =
    !paperCanEditStart || savingPaperLateTrendStart || !paperLateTrendStartDirty;
  const paperCanSize = mode === 'paper' && key.endsWith('-15') && state?.paper_late_trend_dynamic_sizing != null;
  $('paper-late-trend-sizing-control').hidden = !paperCanSize;
  $('paper-late-trend-sizing-help').hidden = !paperCanSize;
  const sizingToggle = input('paper-late-trend-dynamic-sizing');
  if (!savingPaperLateTrendSizing) sizingToggle.checked = state?.paper_late_trend_dynamic_sizing === true;
  sizingToggle.disabled = !paperCanSize || savingPaperLateTrendSizing;
  for (const group of ['snipe', 'late-trend']) {
    const options = $(group + '-options');
    const controls = [...options.querySelectorAll<HTMLInputElement>('.signal-settings:not([hidden]) input[type="checkbox"]')];
    options.hidden = mode !== 'paper' || !controls.length;
    const enabled = controls.filter(control => control.checked).map(control =>
      control.labels?.[0]?.textContent?.replace(/^(Snipe|Late Trend) /, '') || control.id);
    text(group + '-enabled', enabled.length ? 'On · ' + enabled.join(', ') : 'All off');
  }
  $('funded-strategy-control').hidden = mode === 'paper';
  $('funded-running').hidden = !automation?.active;
  const setup = $<HTMLButtonElement>('automation-setup');
  setup.hidden = !!automation?.active && !automation.revision;
  setup.textContent = automation?.active ? 'Edit funded settings' : 'Set up funded automation';
  const stopReason = stats?.loss_limit_reason ?? (stats?.daily_loss_reached ? 'Daily loss limit reached' : null);
  setup.disabled = (!automation?.active && !!state?.funded_schedule_review) || !state?.account.connected || state.halt || state.demo || !!stopReason || !automation;
  const activeLimits = rollingWindows.flatMap(name => {
    const cap = stats?.rolling_risk?.[name].limit;
    return cap == null ? [] : [name + ' ' + money(cap)];
  });
  text('automation-rolling', activeLimits.length ? 'Rolling limits · ' + activeLimits.join(' · ') + '. ' : '');
  text('automation-daily-loss', money(state?.stats.daily_loss_limit ?? null));
  $('automation-stop').hidden = !automation?.active;
  const automationText = automation?.active
    ? `${automation.attempts}/${automation.max_orders ?? 'Unlimited'} attempts · ${money(automation.budget)} max per buy · ${automation.expires === null ? 'Unlimited time' : `ends ${shortTime.format(automation.expires * 1000)} ET`}`
      + (automation.max_spread == null ? '' : ` · ${cents(automation.max_spread)} max spread`)
      + (automation.late_trend_edge_filter ? ' · BTC 15m edge check' : '')
      + (automation.strategies.includes('late_trend') ? ` · Late Trend ${qty(automation.late_trend_percent)}% of buying power` : '')
      + (automation.late_trend_dynamic_sizing ? ' · Confidence-based sizing' : '')
      + (automation.tests ?? []).map(name => ' · ' + clean(fundedTests.get(name)?.label ?? name)).join('')
      + (automation.knn_margin == null ? '' : ' · KNN ' + cents(automation.knn_margin))
      + (automation.hypervisor_cap ? ' · Hypervisor cap active' : '')
      + (automation.hypervisor_reference_balance == null ? '' : ` · Reference balance ${money(automation.hypervisor_reference_balance)}`)
      + (automation.late_trend_rug_test ? ' · Rug cash-out test' : '')
      + (automation.late_trend_slow_reversal ? ' · Slow-reversal exit' : '')
    : state?.funded_schedule_review ? 'Review the saved Funded schedule and save or clear the retired time slots before setup.'
    : state?.account.connected
      ? state.halt ? 'Arm funded entries to set up automation.'
        : stopReason ? stopReason + '.' : automation?.reason ?? 'Automation is off'
      : 'Connect a funded account in Settings.';
  const times = automation?.active && automation.schedule
    ? fundedNames.filter(name => automation.schedule?.[name]).map(name => shortName(name) + ' ' + automation.schedule?.[name]).join(' · ') : '';
  text('automation-status', automationText + (times ? ' · Daily ET · ' + times : ''));
  const earlyTest = mode === 'paper' ? state?.paper_late_trend_early_test === true
    : automation?.active && automation.late_trend_early_test === true;
  const lateTrendCeiling = state?.late_trend_offer_ceiling;
  const lateTrendMinimum = state?.late_trend_min_confidence;
  const marketModel = state?.late_trend_model;
  const stability = state?.late_trend_stability;
  const recovering = mode === 'paper' ? state?.paper_loss_recovery
    : automation?.active && automation.markets.includes(key) && automation.tests?.includes('loss_recovery');
  const fingerprint = JSON.stringify([mode, key, recovering, state?.recovery_deficits, legacyLateTrend, earlyTest, lateTrendCeiling, lateTrendMinimum,
    marketModel, stability, scheduled, state?.strategies, stats?.snipe_risk_remaining, stats?.late_trend_buy_cap, remaining,
    automation?.active ? automation.strategies : [],
    state?.signals?.map(({ time: _stamp, ...signal }) => signal)]);
  if (fingerprint !== signalFingerprint) {
    signalFingerprint = fingerprint;
    const strategies = cycleNames(mode)
      .filter(name => name !== 'snipe' || state?.strategies.snipe != null);
    replaceLiveControls('signals', strategies.map(name => {
      const running = mode === 'paper' ? state?.strategies[name] ?? false
        : automation?.active && automation.strategies.includes(name) || false;
      const signal = state?.signals.find(value => value.name === name);
      const label = strategyLabels[name];
      const control = mode === 'paper'
        ? `<button class="switch" type="button" role="switch" aria-label="${label} paper bot" aria-checked="${running}" data-strategy="${name}" data-focus-key="${name}" ${state ? '' : 'disabled'}></button>`
        : '';
      const scanning = running && (mode === 'paper' || automation?.active && automation.markets.includes(key));
      const status = !scanning ? 'Paused' : scheduled && scheduled !== name ? 'Outside schedule' : 'Scanning this market';
      const description = name === 'range_scalp' ? ' · 25–45¢ near the round threshold' : '';
      const dip = lateTrendCeiling == null ? '95–98¢ dip' : `Dip to ${cents(lateTrendCeiling)} or less`;
      const threshold = stability?.min_confidence;
      const window = stability
        ? `${stability.automatic ? 'Auto · ' : ''}Opens ${durationLabel(stability.opens_after)} into round · ${stability.seconds}s above the threshold`
        : marketModel ? `9:00 to 3:00 left · Market-adjusted confidence · Up to ${cents(lateTrendCeiling ?? null)}`
        : lateTrendMinimum != null
          ? `9:00 to 3:00 left · ${percent(lateTrendMinimum)}+ estimated win chance · Up to ${cents(lateTrendCeiling ?? null)}`
          : legacyLateTrend ? `${earlyTest ? 'Test opens at 7:00' : 'Opens at 5:00'} · Closes at 3:00 left · Below 98¢`
            : `9:00 to 3:00 left · 99% estimate · ${dip}`;
      const snipeRisk = stats?.snipe_risk_remaining;
      const riskDetail = snipeRisk != null && (remaining == null || Number(snipeRisk) < Number(remaining))
        ? `<small>Snipe risk budget remaining · ${money(snipeRisk)}</small>` : '';
      const cap = stats?.late_trend_buy_cap;
      const capDetail = cap == null ? '' : `<small>10% risk cap · ${money(cap)} maximum per buy</small>`;
      const timing = name === 'late_trend' ? `<small>${window}</small>` + capDetail
        : name === 'snipe' ? '<small>Entry from 20s after open at ≥65% midpoint · 2 min of index history required · In a range, the price to beat must favor the trade by more than one standard deviation from the mean · 85¢ target · Sell half on reversal (35¢ floor, 50¢ fast) · Rest at estimated remaining breakeven or confirmed decline</small>' + riskDetail : '';
      const deficit = state?.recovery_deficits?.[name] ?? 0;
      const recoveryOn = recovering && (mode === 'paper' || automation?.active && automation.strategies.includes(name));
      const recovery = recoveryOn || Number(deficit) > 0
        ? `<small>Loss recovery ${recoveryOn ? 'on' : 'off'} · ${deficitLabel(deficit)} outstanding</small>` : '';
      const sizing = signal?.late_trend_sizing;
      const signalText = signal && (!scheduled || scheduled === name)
        ? [signal.side, signal.confidence == null ? ''
          : `${percent(signal.confidence)} ${name === 'snipe' ? 'market-implied chance' : 'estimated win chance'}`, signal.status,
          name === 'late_trend' && threshold != null && signal.status.startsWith('Skipped') ? `Current threshold ${percent(threshold)}` : '',
          sizing ? `${money(sizing.budget)} of ${money(sizing.base_budget)} budget${cap != null ? ' before risk cap' : recoveryOn ? ' before recovery sizing' : ''}` : '',
          signal.maker_bid == null ? '' : `Maker quote ${cents(signal.maker_bid)}`].filter(Boolean).join(' · ')
        : status + description;
      return `<div class="signal-row"><div><b>${label}</b><small>${clean(signalText)}</small>${recovery}${timing}</div><div class="flex items-center gap-2">${control}</div></div>`;
    }).join(''));
  }
  renderLateTrendDecision();
}

function renderLateTrendDecision() {
  const enabled = state?.paper_late_trend_filter;
  const show = mode === 'paper' && key === 'BTC-15' && enabled != null;
  $('late-trend-decision').hidden = !show;
  if (!show) return;
  const control = input('paper-late-trend-filter');
  if (!savingPaperLateTrendFilter) control.checked = enabled;
  control.disabled = savingPaperLateTrendFilter;
  const decision = state?.late_trend_decision;
  const order = state?.orders.find(item => item.slug === state?.market?.slug && item.source === 'late_trend' && item.action === 'buy');
  const ready = decision && !decision.reason;
  const confidenceScan = state?.late_trend_model != null || state?.late_trend_min_confidence != null;
  const qualified = confidenceScan && !enabled ? 'CONFIDENCE QUALIFIES' : 'EDGE QUALIFIES';
  const status = order ? Number(order.filled) > 0 ? 'PAPER FILL' : 'PAPER ATTEMPT' : ready ? qualified : 'WAIT';
  text('late-trend-decision-status', status);
  text('edge-side', decision?.side ?? adash);
  text('edge-probability', percent(decision?.probability ?? null));
  text('edge-price', cents(decision?.price ?? null));
  text('edge-break-even', percent(decision?.break_even ?? null));
  text('edge-depth', decision?.requested == null ? adash : `${qty(decision.available ?? null)} / ${qty(decision.requested)}`);
  text('edge-net', edgeCents(decision?.edge ?? null));
  $('edge-net').className = tone(decision?.edge ?? null);
  const note = order ? `Round already attempted at ${cents(order.limit)}.`
    : decision?.reason ?? (state?.halt ? 'Paper entries are paused.'
      : !state?.strategies.late_trend ? 'The Late Trend paper bot is paused.'
        : decision ? 'The aligned trend and estimated win chance qualify at the current offer.' : 'Waiting for the BTC 15m round.');
  const threshold = state?.late_trend_stability?.min_confidence;
  text('late-trend-decision-reason', !order && decision?.reason && threshold != null
    ? `${note} · Current threshold ${percent(threshold)}` : note);
}

function renderJournal() {
  const research = mode === 'paper' && key === 'BTC-15' && (!state || state.late_trend_decisions != null);
  $('late-trend-journal-tab').hidden = !research;
  if (!research && tab === 'decisions') {
    tab = 'blotter';
    pressed('[data-tab]', 'tab', tab);
  }
  $('export-decisions').hidden = tab !== 'decisions';
  $('export').hidden = tab === 'decisions';
  $('mrea-import').hidden = tab !== 'alerts';
  const s = state?.stats;
  const relevant = tab === 'blotter' ? [mode, s, state?.blotter, state?.account] : tab === 'orders' ? state?.orders
    : tab === 'alerts' ? [state?.alerts, state?.relay] : tab === 'decisions' ? state?.late_trend_decisions : state?.events;
  const fingerprint = JSON.stringify([tab, relevant]);
  if (fingerprint === journalFingerprint) return;
  journalFingerprint = fingerprint;
  const oldTable = $('journal').querySelector('.table-wrap');
  const scroll = oldTable?.scrollLeft ?? 0;
  const scrollTop = oldTable?.scrollTop ?? 0;
  const focused = $('journal').contains(document.activeElement) ? document.activeElement as HTMLElement : null;
  const focusedAction = focused?.dataset;
  const breakdownOpen = $('journal').querySelector('details')?.open ?? false;
  if (tab === 'orders') {
    const orders = state?.orders ?? [];
    $('journal').innerHTML = orders.length ? table(['MARKET', 'ORDER', 'PRICE', 'CONTRACTS', 'FILLED', 'STATUS', 'ACTION'], orders.map(order => {
      const origin = order.automation_id ? ' · AUTO' : '';
      const lateTiming = order.source === 'late_trend' && order.submitted_at != null
        ? ` · Late Trend · ${countdown(order.end, order.submitted_at)} left` : '';
      const sizing = order.late_trend_sizing;
      const cap = order.late_trend_risk;
      const capDetail = cap ? `<br><small class="muted">10% risk cap ${money(cap.cap)} · ${money(cap.remaining)} left before buy</small>` : '';
      const recovery = order.loss_recovery;
      const budget = recovery
        ? `<br><small class="muted">Recovery ${money(recovery.budget)} of ${money(recovery.cap)}<br>${deficitLabel(recovery.deficit)} outstanding · ${money(recovery.target_gain)} est. gain at target</small>`
        : cap
        ? `<br><small class="muted">Budget ${money(cap.budget)} of ${money(cap.before_cap)}</small>`
        : sizing?.enabled
        ? `<br><small class="muted" title="${clean(`${percent(sizing.confidence)} estimated win chance at entry`)}">${money(sizing.budget)} of ${money(sizing.base_budget)}</small>`
        : '';
      const plan = order.hypervisor;
      const risk = plan ? `<br><small class="muted">Hypervisor ${clean(plan.stage)} · ${money(plan.budget)} of ${money(plan.round_budget)}</small>` : '';
      const decision = order.decision;
      const checks = decision?.max_spread == null ? '' : `<br><small class="muted">${cents(decision.max_spread)} max spread`
        + (decision.edge_check ? ` · ${cents(decision.edge_check.edge)} est. after-fee edge` : '') + '</small>';
      const volatility = order.volatility
        ? `<br><small class="muted">Volatility cash-out · ${clean(volatilityReading(order.volatility))}</small>` : '';
      return [
        clean(order.key), `${clean(`${order.action.toUpperCase()} ${order.side} · ${order.kind}${origin}${lateTiming}`)}${volatility}${risk}${checks}`
          + (order.trigger ? `<br><small class="muted">${clean(order.trigger)}${order.hypervisor_reason ? ' · ' + clean(order.hypervisor_reason) : ''}${order.trigger_bid == null ? '' : ` · ${cents(order.trigger_bid)} bid`}</small>` : ''),
        cents(order.limit), `${qty(order.qty)}${budget}${capDetail}`, qty(order.filled), `<span title="${clean(order.message)}">${clean(order.state)}</span>`,
        order.state === 'uncertain' ? `<button class="secondary" data-recover="${clean(order.id)}">Reconcile</button>`
          : activeStates.has(order.state) ? `<button class="secondary" data-cancel="${clean(order.id)}">Cancel</button>` : '––',
      ];
    }), 'Orders') : empty('No orders in this account mode.');
  } else if (tab === 'decisions') {
    const decisions = state?.late_trend_decisions ?? [];
    $('journal').innerHTML = decisions.length ? table(
      ['ROUND END ET', 'CHECKPOINT', 'SIDE', 'WIN CHANCE', 'OFFER', 'AFTER-FEE EDGE', 'ENTRY CHECK', 'ROUND ORDER', 'OFFICIAL RESULT'],
      decisions.map(row => {
        const order = row.paper_order;
        const result = row.payout == null ? 'Pending' : Number(row.payout) === 1 ? 'Up'
          : Number(row.payout) === 0 ? 'Down' : `Up ${cents(row.payout)} payout`;
        const ending = new Date(row.round_end * 1000);
        return [
          `${dateFormat.format(ending)} ${shortTime.format(ending)}`, countdown(row.checkpoint, 0),
          row.side ?? adash, percent(row.probability ?? null), cents(row.price ?? null),
          `<span class="${tone(row.edge ?? null)}">${edgeCents(row.edge ?? null)}</span>`,
          clean(row.reason ?? 'Edge qualifies'),
          order ? clean(`${order.side} ${qty(order.filled)} / ${qty(order.qty)} at ${cents(order.limit)} · ${order.state}`) : adash,
          result,
        ];
      }), 'Late Trend decisions') : empty('The first BTC 15m decisions appear at the round checkpoints.');
  } else if (tab === 'activity') {
    const events = state?.events ?? [];
    $('journal').innerHTML = events.length ? events.map(event => `<div class="log-line"><span class="mono">${time(event.time)}</span>${clean(event.message)}</div>`).join('') : empty('Order and strategy decisions will appear here.');
  } else if (tab === 'alerts') {
    renderMreaObservations();
    const alerts = state?.alerts ?? [];
    $('journal').innerHTML = `<div class="log-line"><span class="mono">TRADINGVIEW</span>${clean(state?.relay ?? 'Relay off')}</div>` +
      (alerts.length ? table(['TIME ET', 'MARKET', 'SIDE', 'SIGNAL'], alerts.map(alert => [
        time(alert.timestamp), clean(`${alert.asset} · ${alert.minutes}m`), clean(alert.side), clean(alert.label),
      ]), 'TradingView alerts') : empty('Incoming TradingView alerts will appear here.'));
  } else {
    const account = state?.account;
    const balance = account?.connected ? account.balance ?? account.buying_power : null;
    const capital = mode === 'live' ? balance : s?.equity ?? null;
    const capitalLabel = mode === 'paper' ? 'EQUITY' : account?.connected && account.balance == null ? 'BUYING POWER' : 'BALANCE';
    const milestones = s && capital != null ? [
      [1000, 30], [100000, 365],
    ].map(([goal, days]) => `<span>${money(goal)} goal · ${dateFormat.format((s.started + days * 86400) * 1000)} · ${Math.max(0, Number(capital) / goal * 100).toFixed(1)}%</span>`).join('') : '';
    const stats = [
      [capitalLabel, money(capital)], ['REALIZED P&L', difference(s?.realized ?? null)],
      [s?.day_pnl_reset_at != null ? 'P&L SINCE RESET' : 'DAY P&L', difference(s?.day ?? null)],
      ['WIN RATE', s?.count ? `${(s.wins / s.count * 100).toFixed(1)}%` : adash], ['FEES', money(s?.fees ?? null)],
    ];
    $('journal').innerHTML = `<div class="journal-stats">${stats.map(([label, value]) => `<div><span>${label}</span><b>${value}</b></div>`).join('')}</div><div class="milestones">${milestones}</div>` +
      (state?.blotter.length ? table(['TIME ET', 'ROUND', 'SIDE', 'QTY', 'IN', 'OUT', 'HOLD', 'EXIT', 'NET P&L'], state.blotter.map(row => [
        `${shortDate.format(row.time * 1000)} · ${time(row.time)}`, clean(row.key), clean(row.side), qty(row.qty), cents(row.entry), cents(row.exit),
        row.held_seconds == null ? adash : `${numeric.format(row.held_seconds)}s`, clean(row.reason),
        `<span class="${tone(row.pnl)}">${difference(row.pnl)}</span>`,
      ]), 'Closed trades') : empty('Closed trades and settlements will appear here.')) +
      (s?.groups.length ? `<details><summary>Performance by market and strategy <span class="accent">+</span></summary>${table(['MARKET', 'SOURCE', 'EXITS', 'NET P&L'], s.groups.map(group => [clean(group.key), clean(strategyLabels[group.source as Strategy] ?? group.source), String(group.count), difference(group.pnl)]), 'Performance by market and strategy')}</details>` : '');
  }
  const nextTable = $('journal').querySelector<HTMLElement>('.table-wrap');
  if (nextTable && oldTable?.getAttribute('aria-label') === nextTable.getAttribute('aria-label')) {
    nextTable.scrollLeft = scroll;
    nextTable.scrollTop = scrollTop;
  }
  const breakdown = $('journal').querySelector('details');
  if (breakdown) breakdown.open = breakdownOpen;
  if (focused && focused !== $('journal')) {
    const action = focusedAction && all('#journal button').find(button => ['alert', 'cancel', 'recover'].some(name =>
      focusedAction[name] !== undefined && button.dataset[name] === focusedAction[name]));
    const replacement = focused.matches('.table-wrap') ? nextTable : focused.matches('summary') ? breakdown?.querySelector('summary') : action;
    (replacement ?? $('journal')).focus({ preventScroll: true });
  }
}

function renderSettings() {
  const account = state?.account;
  text('settings-status', state?.demo ? 'Offline walkthrough · funded connection unavailable' : account?.connected ?
    `Exchange connected${account.balance == null ? '' : ` · ${money(account.balance)} balance`} · ${money(account.buying_power)} buying power · ${account.private_stream ? 'Private stream online' : 'Private stream waiting'}` : 'Polymarket US account disconnected');
  text('relay-status', state?.relay ?? 'Relay off');
  $<HTMLButtonElement>('connect-account').disabled = !csrf || connectingAccount || Boolean(state?.demo);
  const supportsLimits = state?.funded_allocation != null;
  const refreshBalance = $<HTMLButtonElement>('refresh-funded-balance');
  refreshBalance.hidden = !supportsLimits || mode !== 'live';
  $('balance-refresh-help').hidden = refreshBalance.hidden || !account?.connected;
  refreshBalance.disabled = refreshingFundedBalance || !account?.connected;
  $('trade-limits-form').hidden = !supportsLimits;
  $('funded-allocation-field').hidden = mode !== 'live';
  input('funded-allocation').disabled = mode !== 'live' || savingTradeLimits;
  $('funded-exposure-limit-field').hidden = mode !== 'live';
  input('funded-exposure-limit').disabled = mode !== 'live' || savingTradeLimits;
  input('per-buy-limit').disabled = savingTradeLimits;
  $<HTMLButtonElement>('save-trade-limits').disabled = savingTradeLimits;
  if (!tradeLimitsDirty && state && supportsLimits) {
    input('per-buy-limit').value = String(state.per_order_limit);
    input('funded-allocation').value = String(state.funded_allocation);
    input('funded-exposure-limit').value = String(state.exposure_limit);
  }
  const stats = state?.mode === mode ? state.stats : undefined;
  const dailyLoss = stats?.daily_loss_ceiling ?? stats?.daily_loss_limit;
  const supportsPercent = stats?.daily_loss_ceiling != null;
  const funds = mode === 'paper' ? 'Paper cash' : 'Funded buying power';
  text('daily-loss-label', `${mode === 'paper' ? 'Paper' : 'Funded'} loss limits`);
  if (!dailyLossDirty) input('daily-loss-limit').value = dailyLoss == null ? '' : String(dailyLoss);
  input('daily-loss-limit').disabled = dailyLoss == null || savingDailyLoss;
  $('daily-percent-field').hidden = $('daily-percent-help').hidden = !supportsPercent;
  if (!dailyPercentDirty) input('daily-loss-percent').value = String(stats?.daily_loss_percent ?? '');
  input('daily-loss-percent').disabled = !supportsPercent || savingDailyLoss;
  text('daily-percent-help', `The lower limit applies. The percentage uses today’s lowest recorded ${funds}. Trades and withdrawals can lower it. Deposits can raise this limit and the Late Trend sizing balance only from midnight ET. Leave blank for dollars only.`);
  $('rolling-controls').hidden = $('rolling-help').hidden = !stats?.rolling_risk;
  for (const name of rollingWindows) {
    const row = stats?.rolling_risk?.[name];
    const field = input('rolling-' + name);
    if (!rollingDirty.has(name)) field.value = String(row?.limit ?? '');
    field.disabled = !row || savingDailyLoss;
    const id = 'rolling-detail-' + name;
    $(id).hidden = !row;
    if (row) text(id, `${name} drawdown ${money(row.drawdown)} · `
      + (row.limit == null ? 'Limit off' : `${money(row.remaining)} left of ${money(row.limit)}`));
  }
  $('daily-limit-detail').hidden = stats?.daily_drawdown == null;
  if (stats?.daily_drawdown != null) {
    const base = stats.daily_loss_base == null ? '' : `Daily low ${money(stats.daily_loss_base)} · `;
    const daily = stats.daily_risk_remaining == null ? '' : ` · ${money(stats.daily_risk_remaining)} left of ${money(stats.daily_loss_limit)}`;
    text('daily-limit-detail', base + `Daily drawdown ${money(stats.daily_drawdown)}${daily} · ${money(Number(stats.exposure) - Number(stats.reserved))} open · ${money(stats.reserved)} pending`);
  }
  $<HTMLButtonElement>('save-daily-loss').disabled = dailyLoss == null || savingDailyLoss;
}

function savedMreaObservations(): MreaObservation[] {
  try {
    const saved = JSON.parse(localStorage.getItem(mreaStorage) ?? '[]');
    return Array.isArray(saved) ? saved : [];
  } catch {
    return [];
  }
}

function renderMreaObservations() {
  const rows = savedMreaObservations();
  $('mrea-observations').innerHTML = rows.length ? table(['TIME ET', 'SYMBOL', 'INTERVAL', 'IMPORTED MREA SIGNAL'],
    rows.map(row => [`${dateFormat.format(row.timestamp * 1000)} ${time(row.timestamp)}`, clean(row.ticker),
      `${clean(row.interval)}m`, row.event === 'SUPPORT_CROSS' ? 'Support cross' : 'Resistance cross'])) : '';
}

function exitPayload() {
  const result: Record<string, number | string> = {};
  for (const name of ['stop', 'take', 'trail']) {
    const field = input(name);
    if (field.value) {
      if (!field.reportValidity()) throw new Error('Check the exit rule prices.');
      result[name] = String(Number((Number(field.value) / 100).toFixed(4)));
    }
  }
  if (input('timed').value) {
    if (!input('timed').reportValidity()) throw new Error('Check the timed exit.');
    result.timed = Number(input('timed').value);
  }
  return result;
}

async function review(body: { mode: Mode; slug: string; side: Side; action: 'sell'; kind: Kind; fraction: string; limit?: string }) {
  if (pendingPreview) return;
  pendingPreview = true;
  const scopeAtRequest = changed;
  const trigger = document.activeElement;
  try {
    const preview = await api<Preview>('/api/preview', body);
    if (scopeAtRequest !== changed || preview.order.mode !== mode) return;
    currentPreview = preview;
    const o = preview.order;
    text('approval-title', `Sell ${o.side} · ${o.key}`);
    const estimates = [
      ['Account', o.mode === 'paper' ? 'Paper' : 'Funded · real money'],
      ['Type', o.kind === 'limit' ? `Resting limit · expires ${time(o.expiry)} ET` : 'Immediate or cancel'],
      ['Round closes', `${time(o.end)} ET`],
      ['Quantity', `${qty(o.qty)} contracts`], ['Minimum price', cents(o.limit)],
      ['Estimated fill', `${qty(preview.estimated_qty)} contracts · ${money(preview.estimated_gross)} gross`],
      ['Estimated fees', money(preview.venue_fee ?? preview.estimated_fee)],
      ['Minimum before fees if fully filled', money(Number(o.limit) * Number(o.qty))],
    ];
    $('approval-body').innerHTML = `<div class="dialog-body">${estimates.map(([k, v]) => `<div class="review-row"><span>${clean(k)}</span><b>${clean(v)}</b></div>`).join('')}</div>`;
    text('approval-status', '');
    text('approval-clock', '');
    $('confirm').innerHTML = `Confirm ${o.mode === 'paper' ? 'paper' : 'funded'} sell <span>↗</span>`;
    const dialog = $<HTMLDialogElement>('approval');
    dialog.showModal();
    dialog.addEventListener('close', () => {
      if (trigger instanceof HTMLElement && trigger.isConnected && document.activeElement === document.body) trigger.focus();
    }, { once: true });
  } finally {
    pendingPreview = false;
    tick();
    if (!$<HTMLDialogElement>('approval').open && scopeAtRequest === changed &&
        trigger instanceof HTMLElement && document.activeElement === document.body) trigger.focus();
  }
}

async function cashOut(slug: string, fraction: string) {
  const position = state?.positions.find(item => item.slug === slug);
  if (!position) throw new Error('Select an open position first.');
  await review({ mode, slug, side: position.side, action: 'sell', kind: 'immediate', fraction });
}

async function command(path: string, body: unknown, success?: string) {
  await api(path, body);
  await refresh();
  if (success) toast(success);
}

function run(action: Promise<unknown>) {
  void action.catch(error => toast(message(error), true));
}

input('volatility-enabled').addEventListener('change', () => {
  saveCheckbox(`volatility-enabled-${mode}`, input('volatility-enabled').checked);
});
$('volatility-form').addEventListener('input', () => { editingVolatility = true; });
$('volatility-form').addEventListener('submit', event => {
  event.preventDefault();
  if (savingVolatility || state?.mode !== mode || !state.volatility_settings) return;
  const enabled = input('volatility-enabled').checked;
  const submittedMode = mode;
  const funded = submittedMode === 'live' && enabled;
  if (funded && !window.confirm('Enable volatility cash-out for funded positions? PolySniper15m can automatically sell real contracts when a signal qualifies.')) return;
  const settings = { enabled, ...Object.fromEntries(volatilityFields.map(field => [field, input(`volatility-${field}`).valueAsNumber])) };
  savingVolatility = true;
  renderVolatility();
  run((async () => {
    try {
      await api('/api/volatility-cash-out', { mode: submittedMode, settings, ...(funded ? { authorization: 'ENABLE FUNDED VOLATILITY CASH-OUT' } : {}) });
      if (readCheckbox(`volatility-enabled-${submittedMode}`) === enabled) {
        saveCheckbox(`volatility-enabled-${submittedMode}`, undefined);
      }
      if (mode === submittedMode) editingVolatility = false;
      await refresh();
      toast('Volatility settings saved');
    } finally {
      savingVolatility = false;
      renderVolatility();
    }
  })());
});

$('paper-knn-form').addEventListener('input', () => {
  editingPaperKnn = true;
  renderPaperKnn();
});
$('paper-knn-form').addEventListener('submit', event => {
  event.preventDefault();
  if (mode !== 'paper' || !state?.paper_knn || savingPaperKnn) return;
  const enabled = input('paper-knn-enabled').checked;
  const margin = (input('paper-knn-margin').valueAsNumber / 100).toFixed(4);
  savingPaperKnn = true;
  renderPaperKnn();
  run(command('/api/paper-knn', { enabled, margin }, 'Paper KNN settings saved')
    .then(() => { editingPaperKnn = false; })
    .finally(() => { savingPaperKnn = false; renderPaperKnn(); }));
});

const chartToggle = $<HTMLButtonElement>('chart-toggle');
const chartBody = $('chart-body');
chartToggle.addEventListener('click', () => {
  const minimized = !chartBody.hidden;
  chartBody.hidden = minimized;
  chartToggle.setAttribute('aria-expanded', String(!minimized));
  chartToggle.textContent = minimized ? 'Expand chart' : 'Minimize chart';
});

document.addEventListener('click', event => {
  const target = (event.target as HTMLElement).closest<HTMLButtonElement>('button');
  if (!target) return;
  const data = target.dataset;
  if (data.market) changeMarket(data.market);
  if (data.mode) changeMode(data.mode as Mode);
  if (data.chart) {
    selectedChart = data.chart;
    pressed('[data-chart]', 'chart', data.chart);
    candleSeries.applyOptions({ visible: data.chart === 'candles' });
    lineSeries.applyOptions({ visible: data.chart === 'line' });
    renderChart();
  }
  if (data.range) {
    selectedRange = data.range;
    viewDirty = true;
    pressed('[data-range]', 'range', data.range);
    renderChart();
  }
  if (data.tab) {
    tab = data.tab;
    pressed('[data-tab]', 'tab', tab);
    renderJournal();
  }
  if (data.exit && data.position) run(cashOut(data.position, data.exit));
  if (data.open) changeMarket(data.open);
  if (data.sellLimit) {
    const position = state?.positions.find(item => item.slug === data.sellLimit);
    if (position) {
      limitExitSlug = position.slug;
      const bid = position.slug === state?.market?.slug ? state.depth[position.side].sell[0]?.[0] : position.exit_bid;
      input('exit-limit-price').value = bid == null ? '' : String(Number((Number(bid) * 100).toFixed(2)));
      $<HTMLDialogElement>('limit-exit').showModal();
    }
  }
  if (data.strategy) {
    run(command('/api/strategy', {
      name: data.strategy, enabled: target.getAttribute('aria-checked') !== 'true',
    }));
  }
  if (data.cancel) run(command(`/api/cancel/${mode}/${data.cancel}`, {}, 'Cancellation requested'));
  if (data.recover) {
    const id = window.prompt('Enter the matching exchange order ID from Polymarket US');
    if (id) run(command(`/api/recover/${data.recover}`, { venue_id: id.trim() }, 'Order reconciled'));
  }
  if (data.close) $<HTMLDialogElement>(data.close).close();
});

$('gate').addEventListener('click', () => {
  if (state) run(command('/api/gate', { mode, halt: !state.halt }));
});
$('funded-running').addEventListener('click', () => changeMode('live'));
const fundedTests = new Map<string, { label: string; control: HTMLInputElement }>();
const sizingTests = new Set(['loss_recovery', 'snipe_scale', 'snipe_runner', 'snipe_recovery']);
for (const { id, field, label } of paperStrategyTests) {
  if (field === 'paper_late_trend_cap_only') continue;
  const name = field.slice('paper_'.length);
  const control = document.createElement('input');
  control.type = 'checkbox';
  control.id = 'funded-' + name;
  control.addEventListener('change', () => sessionEdits.add(control.id));
  control.addEventListener('change', renderFundedStrategyOptions);
  const row = document.createElement('label');
  row.className = 'automation-consent';
  const detail = document.createElement('span');
  const help = document.createElement('small');
  help.className = 'muted block';
  help.textContent = name === 'snipe_scale'
    ? 'Up to $5 initially. After 15s, add once up to half the profitable position’s cost ($2.50 max). Combined cost stays within the buy limit. Each buy counts as an attempt.'
    : $(id + '-help').textContent?.replaceAll('Paper', 'Funded') ?? '';
  detail.append(label, help);
  row.append(control, detail);
  $('funded-test-list').append(row);
  fundedTests.set(name, { label, control });
}
input('funded-knn').addEventListener('change', renderFundedStrategyOptions);
function renderFundedStrategyOptions() {
  const canSnipe = state?.strategies.snipe != null;
  input('automation-snipe').disabled = !canSnipe;
  $('automation-snipe-control').hidden = !canSnipe;
  const enabled = input('automation-late-trend').checked;
  $('automation-tests').hidden = !state?.funded_tests;
  const knn = !!state?.funded_tests && input('funded-knn').checked;
  $('funded-knn-settings').hidden = !knn;
  input('funded-knn-margin').disabled = !knn;
  const snipe = canSnipe && input('automation-snipe').checked;
  const sized = [...sizingTests].some(name => (name === 'loss_recovery' || snipe) && fundedTests.get(name)?.control.checked);
  for (const [name, { control }] of fundedTests) {
    const visible = state?.funded_tests?.includes(name) && (name === 'loss_recovery'
      ? enabled || snipe : name.startsWith('snipe_') ? snipe : enabled);
    if (!visible && sizingTests.has(name)) control.checked = false;
    control.parentElement!.hidden = !visible;
    control.disabled = !visible || (sizingTests.has(name) && sized && !control.checked);
  }
  const canFilterEdge = enabled && input('automation-btc-15').checked;
  $('automation-late-trend-edge-control').hidden = !canFilterEdge;
  input('automation-late-trend-edge').disabled = !canFilterEdge;
  $('automation-late-trend-size').hidden = !enabled;
  input('automation-late-trend-percent').disabled = !enabled;
  const legacyLateTrend = state?.paper_late_trend_early_test != null;
  $('automation-late-trend-test-control').hidden = !legacyLateTrend;
  input('automation-late-trend-test').disabled = !enabled || !legacyLateTrend;
  const ceiling = state?.late_trend_offer_ceiling;
  const minimum = state?.late_trend_min_confidence;
  const stability = state?.late_trend_stability;
  const start = input('automation-late-trend-start');
  const auto = input('automation-late-trend-start-auto');
  const maximum = stability?.max_opens_after;
  const canEditStart = enabled && maximum != null;
  $('automation-late-trend-start-control').hidden = !canEditStart;
  $('automation-late-trend-start-auto-control').hidden = stability?.automatic == null;
  auto.disabled = !canEditStart || stability?.automatic == null;
  start.disabled = !canEditStart || auto.checked;
  $('automation-late-trend-manual-start').hidden = auto.checked;
  const draftStart = !start.disabled && maximum != null ? checkLateTrendStart(start, maximum) : undefined;
  const opening = draftStart != null && start.validity.valid ? draftStart : stability?.opens_after;
  const openingRule = auto.checked
    ? `Auto chooses a start between ${durationLabel(stability?.auto_min ?? 300)} and ${durationLabel(stability?.auto_max ?? 660)} elapsed for each round, with ${durationLabel(stability?.auto_default ?? 390)} as the default.`
    : `Late Trend scans from ${durationLabel(opening ?? stability?.opens_after ?? 480)} elapsed.`;
  const dip = ceiling == null ? 'dip from above 98¢ into 95–98¢' : `dip from above ${cents(ceiling)} to ${cents(ceiling)} or less`;
  const thresholdRule = stability?.ramp_start_remaining != null
    ? `The threshold is ${percent(stability.open_confidence ?? null)} at ${durationLabel(stability.ramp_start_remaining)} or more remaining and falls linearly to ${percent(stability.close_confidence ?? null)} at the cutoff.`
    : `The threshold is ${percent(stability?.min_confidence ?? null)}.`;
  text('automation-late-trend-help', stability
    ? `${openingRule} Scanning ends at ${durationLabel(stability.closes_with_remaining)} remaining. ${thresholdRule} The same side must stay above the threshold for ${stability.seconds} seconds. The offer plus estimated fees must be below that estimate.`
    : state?.late_trend_model
    ? `From 9:00 to 3:00 remaining, Late Trend checks aligned index trends against live quotes. The estimated win chance must exceed 50% and cover the offer plus estimated fees. Offers up to ${cents(ceiling ?? null)} qualify.`
    : minimum != null
      ? `Late Trend scans aligned trends on 15-minute rounds from 9:00 to 3:00 remaining. Offers up to ${cents(ceiling ?? null)} qualify when the estimated win chance is at least ${percent(minimum)} and covers the offer price.`
      : legacyLateTrend
        ? 'Late Trend enters 15-minute rounds with 5:00 to 3:00 remaining and buys below 98¢. Positions hold to settlement by default.'
        : `Late Trend watches 15-minute rounds from 9:00 to 3:00 remaining. At a 99% estimated win chance, it waits for the offer to ${dip}. Positions hold to settlement by default.`);
  const hasSlow = state?.paper_late_trend_slow_reversal != null;
  $('automation-late-trend-sizing-control').hidden = !state?.funded_late_trend_dynamic_sizing_supported;
  input('automation-late-trend-sizing').disabled = !enabled || !state?.funded_late_trend_dynamic_sizing_supported;
  $('automation-late-trend-slow-control').hidden = !hasSlow;
  input('automation-late-trend-slow').disabled = !enabled || !hasSlow;
  const hasRugTest = state?.paper_late_trend_rug_test != null;
  $('automation-late-trend-rug-control').hidden = !hasRugTest;
  input('automation-late-trend-rug-test').disabled = !enabled || !hasRugTest;
}
for (const control of document.querySelectorAll<HTMLInputElement>(
  '#automation-form input[type="checkbox"]:not(#automation-late-trend-start-auto, #automation-late-trend-edge, #automation-hypervisor)',
)) {
  if (!['strategy', 'market'].includes(control.name) && control.id !== 'automation-consent' && !control.closest('#automation-tests')) rememberCheckbox(control);
}
function sessionLimit(id: string) {
  const slider = input(id);
  return slider.value === slider.max ? null : slider.valueAsNumber;
}
function setSessionLimit(id: string, limit?: number | null) {
  const slider = input(id);
  slider.value = limit == null ? slider.max : String(limit);
  const update = () => {
    const value = String(sessionLimit(id) ?? 'Unlimited');
    text(id + '-value', value);
    slider.setAttribute('aria-valuetext', value);
  };
  slider.oninput = update;
  update();
}
const savedFundedFields = new Set<string>();
for (const id of ['automation-budget', 'automation-max-spread', 'automation-late-trend-percent', 'automation-late-trend-start']) {
  const control = input(id);
  const key = `roundline.funded-form.${id}`;
  try {
    const saved = localStorage.getItem(key);
    if (saved !== null) {
      control.value = saved;
      savedFundedFields.add(id);
    }
  } catch { /* The form remains usable when browser storage is unavailable. */ }
  control.addEventListener('input', () => {
    savedFundedFields.add(id);
    try { localStorage.setItem(key, control.value); }
    catch { /* Keep the current value for this page. */ }
  });
}
// Keep Late Trend's session-wide defaults out of other strategies and saved schedules.
const sessionEdits = new Set<string>();
const sessionBudget = input('automation-budget');
let rememberedBudget = sessionBudget.valueAsNumber;
sessionBudget.addEventListener('input', () => { rememberedBudget = sessionBudget.valueAsNumber; });
for (const id of ['automation-budget', 'automation-btc-15', 'automation-eth-15', 'automation-hypervisor', 'automation-hypervisor-reference']) {
  input(id).addEventListener('input', () => sessionEdits.add(id));
}
let editingRevision: string | undefined;
function applySessionDefaults() {
  if (editingRevision) return;
  const lateOnly = input('automation-late-trend').checked &&
    document.querySelectorAll('#automation-form input[name="strategy"]:checked').length === 1;
  for (const name of ['late_trend_momentum', 'late_trend_offer_band']) {
    const { control } = fundedTests.get(name)!;
    if (!sessionEdits.has(control.id)) control.checked = lateOnly;
  }
  if (!sessionEdits.has(sessionBudget.id)) {
    const limit = lateOnly ? Number(sessionBudget.defaultValue) : 2;
    sessionBudget.value = String(Math.min(limit, rememberedBudget, Number(sessionBudget.max)));
  }
  const eth = input('automation-eth-15');
  const cap = input('automation-hypervisor');
  const reference = input('automation-hypervisor-reference');
  const spread = input('automation-max-spread');
  if (!sessionEdits.has('automation-btc-15') && !sessionEdits.has(eth.id)) eth.checked = lateOnly;
  if (!sessionEdits.has(cap.id) && !sessionEdits.has(reference.id)) {
    cap.checked = lateOnly && !!state?.funded_hypervisor_supported;
    reference.value = cap.checked ? reference.defaultValue : '';
  }
  if (!savedFundedFields.has(spread.id)) spread.value = lateOnly ? spread.defaultValue : '2';
  renderFundedHypervisorReference();
}
for (const control of document.querySelectorAll<HTMLInputElement>('#automation-form input[name="strategy"]')) {
  control.addEventListener('change', () => {
    input('automation-consent').checked = false;
    applySessionDefaults();
    renderFundedStrategyOptions();
  });
}
input('automation-btc-15').addEventListener('change', renderFundedStrategyOptions);
input('automation-late-trend-start').addEventListener('input', renderFundedStrategyOptions);
input('automation-late-trend-start-auto').addEventListener('change', renderFundedStrategyOptions);
$('automation-setup').addEventListener('click', () => {
  const automation = state?.funded_automation;
  const active = automation?.active ? automation : undefined;
  if (active && !active.revision) return;
  editingRevision = active?.revision;
  text('automation-title', active ? 'Edit funded settings' : 'Unattended entries');
  text('arm-automation', active ? 'Apply funded changes' : 'Start funded automation');
  $('automation-edit-info').hidden = !active;
  for (const [name, { control }] of fundedTests) control.checked = active?.tests?.includes(name) ?? false;
  input('funded-knn').checked = active?.knn_margin != null;
  if (active?.knn_margin != null) input('funded-knn-margin').value = (Number(active.knn_margin) * 100).toFixed(2);
  const preset = active ? active.schedule : state?.funded_schedule_preset;
  for (const market of document.querySelectorAll<HTMLInputElement>('#automation-form input[name="market"]')) {
    market.checked = active ? active.markets.includes(market.value) : market.defaultChecked;
  }
  for (const option of document.querySelectorAll<HTMLInputElement>('#automation-form input[name="strategy"]')) {
    const name = option.value as Strategy;
    option.checked = active ? active.strategies.includes(name) : preset ? !!preset[name] : option.defaultChecked;
  }
  setupCycle('live', preset);
  $('live-times').hidden = state?.funded_schedule_preset === undefined;
  input('automation-consent').checked = false;
  setSessionLimit('automation-max-orders', active?.max_orders);
  setSessionLimit('automation-minutes', active?.duration_minutes);
  sessionEdits.clear();
  input('automation-late-trend-edge').checked = !!active?.late_trend_edge_filter;
  const timing = state?.late_trend_stability;
  input('automation-late-trend-start-auto').checked = timing?.automatic === true;
  if (active || !savedFundedFields.has('automation-late-trend-start')) {
    input('automation-late-trend-start').value = durationLabel(timing?.manual_opens_after ?? timing?.opens_after ?? 480);
  }
  const percent = input('automation-late-trend-percent');
  if (active) {
    sessionBudget.value = String(active.budget);
    input('automation-max-spread').value = String(Math.round(Number(active.max_spread) * 100));
    input('automation-hypervisor').checked = !!active.hypervisor_cap;
    input('automation-hypervisor-reference').value = String(active.hypervisor_reference_balance ?? '');
    percent.value = String(active.late_trend_percent);
    input('automation-late-trend-rug-test').checked = !!active.late_trend_rug_test;
    input('automation-late-trend-slow').checked = !!active.late_trend_slow_reversal;
    input('automation-late-trend-sizing').checked = !!active.late_trend_dynamic_sizing;
    renderFundedHypervisorReference();
  } else {
    applySessionDefaults();
    if (percent.valueAsNumber > Number(percent.defaultValue)) percent.value = percent.defaultValue;
  }
  renderFundedStrategyOptions();
  text('automation-error', '');
  $<HTMLDialogElement>('automation-dialog').showModal();
});
$('automation-stop').addEventListener('click', () => {
  const button = $<HTMLButtonElement>('automation-stop');
  button.disabled = true;
  run(command('/api/funded-automation/disarm', {}, 'Funded automation stopped')
    .finally(() => { button.disabled = false; }));
});
$('automation-form').addEventListener('input', event => {
  if (event.target !== input('automation-consent')) input('automation-consent').checked = false;
});
$('automation-form').addEventListener('submit', event => {
  event.preventDefault();
  const form = new FormData($<HTMLFormElement>('automation-form'));
  const markets = form.getAll('market');
  const strategies = form.getAll('strategy');
  if (!markets.length || !strategies.length) {
    text('automation-error', 'Select at least one market and one strategy.');
    return;
  }
  const settings = readCycle('live');
  if (!settings) return;
  const { schedule } = settings;
  if (schedule && (strategies.length < 2 || fundedNames.some(name => strategies.includes(name) !== !!schedule[name]))) {
    text('automation-error', 'Select at least two strategies above and set start times for exactly those strategies.');
    return;
  }
  const start = input('automation-late-trend-start');
  const auto = input('automation-late-trend-start-auto');
  const maximum = state?.late_trend_stability?.max_opens_after;
  const startsAfter = !start.disabled && maximum != null ? checkLateTrendStart(start, maximum) : undefined;
  if (!start.disabled && !start.reportValidity()) return;
  const submit = $<HTMLButtonElement>('arm-automation');
  submit.disabled = true;
  text('automation-error', '');
  void command(editingRevision ? '/api/funded-automation/update' : '/api/funded-automation/arm', {
    ...settings,
    ...(state?.funded_tests ? {
      tests: [...fundedTests].filter(([, { control }]) => control.checked && !control.disabled).map(([name]) => name),
      knn_margin: input('funded-knn-margin').disabled ? null : (input('funded-knn-margin').valueAsNumber / 100).toFixed(4),
    } : {}),
    markets, strategies, budget: input('automation-budget').value,
    max_spread: (input('automation-max-spread').valueAsNumber / 100).toFixed(2),
    late_trend_edge_filter: !input('automation-late-trend-edge').disabled && input('automation-late-trend-edge').checked,
    max_orders: sessionLimit('automation-max-orders'), duration_minutes: sessionLimit('automation-minutes'),
    ...(strategies.includes('late_trend') ? { late_trend_percent: input('automation-late-trend-percent').value } : {}),
    ...(startsAfter == null ? {} : { late_trend_start_after: startsAfter }),
    ...(!auto.disabled ? { late_trend_start_auto: auto.checked } : {}),
    ...(strategies.includes('late_trend') && state?.paper_late_trend_early_test != null && input('automation-late-trend-test').checked
      ? { late_trend_early_test: true } : {}),
    ...(strategies.includes('late_trend') && state?.paper_late_trend_rug_test != null
      ? { late_trend_rug_test: input('automation-late-trend-rug-test').checked } : {}),
    ...(strategies.includes('late_trend') && state?.paper_late_trend_slow_reversal != null
      ? { late_trend_slow_reversal: input('automation-late-trend-slow').checked } : {}),
    ...(strategies.includes('late_trend') && state?.funded_late_trend_dynamic_sizing_supported
      ? { late_trend_dynamic_sizing: input('automation-late-trend-sizing').checked } : {}),
    ...(state?.funded_hypervisor_supported ? { hypervisor_cap: input('automation-hypervisor').checked } : {}),
    ...(!input('automation-hypervisor-reference').disabled && input('automation-hypervisor-reference').value
      ? { hypervisor_reference_balance: input('automation-hypervisor-reference').value }
      : editingRevision ? { hypervisor_reference_balance: null } : {}),
    ...(editingRevision ? { revision: editingRevision, confirmation: 'UPDATE FUNDED AUTOMATION' }
      : { confirmation: 'ARM FUNDED AUTOMATION' }),
  }, editingRevision ? 'Funded settings updated' : 'Funded automation armed').then(() => $<HTMLDialogElement>('automation-dialog').close())
    .catch(error => text('automation-error', message(error))).finally(() => { submit.disabled = false; });
});
input('paper-late-trend-percent').addEventListener('input', () => {
  paperLateTrendDirty = true;
  renderSignals();
});
input('paper-late-trend-start').addEventListener('input', () => {
  const maximum = state?.late_trend_stability?.max_opens_after;
  if (maximum == null) return;
  checkLateTrendStart(input('paper-late-trend-start'), maximum);
  paperLateTrendStartDirty = true;
  renderSignals();
});
input('paper-late-trend-start-auto').addEventListener('change', () => {
  const maximum = state?.late_trend_stability?.max_opens_after;
  if (!input('paper-late-trend-start-auto').checked && maximum != null) {
    checkLateTrendStart(input('paper-late-trend-start'), maximum);
  }
  paperLateTrendStartDirty = true;
  renderSignals();
});
$('paper-late-trend-start-control').addEventListener('submit', event => {
  event.preventDefault();
  const maximum = state?.late_trend_stability?.max_opens_after;
  if (maximum == null || savingPaperLateTrendStart) return;
  const automatic = input('paper-late-trend-start-auto').checked;
  const field = input('paper-late-trend-start');
  const seconds = automatic ? undefined : checkLateTrendStart(field, maximum);
  if (!automatic && !field.reportValidity()) return;
  savingPaperLateTrendStart = true;
  renderSignals();
  run(command('/api/paper-late-trend-start', automatic ? { automatic } : { seconds }, 'Late Trend start saved')
    .then(() => { paperLateTrendStartDirty = false; })
    .finally(() => { savingPaperLateTrendStart = false; renderSignals(); }));
});
input('paper-late-trend-test').addEventListener('change', () => {
  if (savingPaperLateTrendTest) return;
  const enabled = input('paper-late-trend-test').checked;
  savingPaperLateTrendTest = true;
  renderSignals();
  run(command('/api/paper-late-trend-test', { enabled }, enabled ? 'Early-entry test enabled' : 'Early-entry test disabled')
    .finally(() => { savingPaperLateTrendTest = false; renderSignals(); }));
});
input('paper-late-trend-filter').addEventListener('change', () => {
  if (savingPaperLateTrendFilter) return;
  const enabled = input('paper-late-trend-filter').checked;
  savingPaperLateTrendFilter = true;
  renderLateTrendDecision();
  run(command('/api/paper-late-trend-filter', { enabled }, enabled ? 'Paper edge filter enabled' : 'Paper edge filter disabled')
    .finally(() => { savingPaperLateTrendFilter = false; renderLateTrendDecision(); }));
});
input('paper-late-trend-dynamic-sizing').addEventListener('change', () => {
  if (savingPaperLateTrendSizing) return;
  const enabled = input('paper-late-trend-dynamic-sizing').checked;
  savingPaperLateTrendSizing = true;
  renderSignals();
  run(command('/api/paper-late-trend-dynamic-sizing', { enabled }, enabled ? 'Dynamic sizing enabled' : 'Dynamic sizing disabled')
    .finally(() => { savingPaperLateTrendSizing = false; renderSignals(); }));
});
$('paper-late-trend-control').addEventListener('submit', event => {
  event.preventDefault();
  if (!state || savingPaperLateTrend) return;
  const percent = input('paper-late-trend-percent').value;
  savingPaperLateTrend = true;
  renderSignals();
  run(command('/api/paper-late-trend-size', { percent }, 'Late Trend size saved')
    .then(() => { paperLateTrendDirty = false; })
    .finally(() => { savingPaperLateTrend = false; renderSignals(); }));
});
input('paper-late-trend-rug-test').addEventListener('change', () => {
  if (savingPaperRugTest) return;
  const enabled = input('paper-late-trend-rug-test').checked;
  savingPaperRugTest = true;
  renderSignals();
  run(command('/api/paper-late-trend-rug-test', { enabled }, enabled ? 'Rug cash-out test enabled' : 'Rug cash-out test disabled')
    .finally(() => { savingPaperRugTest = false; renderSignals(); }));
});
function openSettings() {
  dailyLossDirty = false;
  dailyPercentDirty = false;
  rollingDirty.clear();
  tradeLimitsDirty = false;
  text('trade-limits-message', '');
  text('daily-loss-message', '');
  text('clear-display-message', '');
  renderSettings();
  $<HTMLDialogElement>('settings-dialog').showModal();
}
$('settings').addEventListener('click', openSettings);
const retryExpiredButton = $<HTMLButtonElement>('retry-expired-positions');
retryExpiredButton.addEventListener('click', () => {
  const selectedMode = mode;
  retryExpiredButton.disabled = true;
  void api<{ queued: number }>(`/api/settlements/${selectedMode}/retry`, {})
    .then(({ queued }) => {
      const label = selectedMode === 'live' ? 'Funded' : 'Paper';
      const detail = queued ? `Queued ${queued} expired ${label} ${queued === 1 ? 'position' : 'positions'} for a settlement check.`
        : `No expired ${label} positions to check.`;
      text('clear-display-message', detail);
    })
    .catch(error => text('clear-display-message', message(error)))
    .finally(() => { retryExpiredButton.disabled = false; });
});
for (const [id, endpoint, prompt, done] of [
  ['clear-pending-positions', 'clear-pending-positions', 'Hide expired pending positions from Positions & exits? Their records and risk checks will remain.', 'Pending positions hidden.'],
  ['reset-win-rate', 'reset-win-rate', 'Reset the win rate for the selected mode? Trade history and risk checks will remain.', 'Win rate reset.'],
] as const) {
  $(id).addEventListener('click', () => {
    const selectedMode = mode;
    if (!window.confirm(`${prompt}\n\nMode: ${selectedMode === 'live' ? 'Funded' : 'Paper'}`)) return;
    const button = $<HTMLButtonElement>(id);
    button.disabled = true;
    void command(`/api/display/${selectedMode}/${endpoint}`, {})
      .then(async () => { await refresh(); text('clear-display-message', done); })
      .catch(error => text('clear-display-message', message(error)))
      .finally(() => { button.disabled = false; });
  });
}
const restartDialog = $<HTMLDialogElement>('restart-worker-dialog');
const restartButton = $<HTMLButtonElement>('restart-worker');
const confirmRestart = $<HTMLButtonElement>('confirm-worker-restart');
const cancelRestart = $<HTMLButtonElement>('cancel-worker-restart');

restartButton.addEventListener('click', () => {
  text('restart-worker-status', '');
  restartDialog.showModal();
});
restartDialog.addEventListener('cancel', event => {
  if (cancelRestart.disabled) event.preventDefault();
});
confirmRestart.addEventListener('click', () => {
  if (!confirmRestart.disabled) void restartRoundline();
});

async function restartRoundline() {
  let accepted = false;
  restartButton.disabled = confirmRestart.disabled = cancelRestart.disabled = true;
  text('restart-worker-status', 'Requesting restart…');
  try {
    await api('/api/worker/restart', {});
    accepted = true;
    text('restart-worker-status', 'Waiting for PolySniper15m to come back…');
    if (!await waitForWorker()) {
      text('restart-worker-status', 'PolySniper15m is taking longer to respond. Refresh the page to check again.');
    }
  } catch (error) {
    text('restart-worker-status', message(error));
  } finally {
    restartButton.disabled = confirmRestart.disabled = accepted;
    cancelRestart.disabled = false;
  }
}

async function workerChanged() {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 2_000);
  return fetch('/api/session', { cache: 'no-store', signal: controller.signal })
    .then(async response => response.status === 401 || (response.ok && (await response.json()).token !== csrf))
    .catch(() => false)
    .finally(() => window.clearTimeout(timeout));
}

async function waitForWorker() {
  const deadline = Date.now() + 45_000;
  while (Date.now() < deadline) {
    await new Promise(resolve => window.setTimeout(resolve, 500));
    if (await workerChanged()) {
      feed?.close();
      window.location.reload();
      return true;
    }
  }
  return false;
}

$('refresh-funded-balance').addEventListener('click', () => {
  refreshingFundedBalance = true;
  text('settings-message', 'Refreshing funded balance…');
  renderSettings();
  void command('/api/account/refresh', {}).then(() => text('settings-message', 'Funded balance refreshed.'))
    .catch(error => text('settings-message', message(error)))
    .finally(() => { refreshingFundedBalance = false; renderSettings(); });
});
$('trade-limits-form').addEventListener('input', () => {
  tradeLimitsDirty = true;
  text('trade-limits-message', '');
});
$('trade-limits-form').addEventListener('submit', event => {
  event.preventDefault();
  if (savingTradeLimits || state?.funded_allocation == null) return;
  const settings = { mode, per_buy: input('per-buy-limit').value,
    ...(mode === 'live' ? { allocation: input('funded-allocation').value, exposure_limit: input('funded-exposure-limit').value } : {}) };
  savingTradeLimits = true;
  renderSettings();
  void command('/api/trade-limits', settings).then(() => {
    tradeLimitsDirty = false;
    text('trade-limits-message', 'Trading limits saved.');
  }).catch(error => text('trade-limits-message', message(error)))
    .finally(() => { savingTradeLimits = false; renderSettings(); });
});
$('mrea-import').addEventListener('submit', event => {
  event.preventDefault();
  const field = $<HTMLTextAreaElement>('mrea-alert-message');
  try {
    const observation = parseMreaObservation(field.value);
    const rows = savedMreaObservations();
    if (!rows.some(row => row.event === observation.event && row.ticker === observation.ticker
        && row.interval === observation.interval && row.timestamp === observation.timestamp)) {
      rows.push(observation);
      rows.sort((a, b) => b.timestamp - a.timestamp);
      localStorage.setItem(mreaStorage, JSON.stringify(rows.slice(0, 100)));
    }
    field.value = '';
    text('mrea-import-status', 'MREA signal saved in this browser.');
    renderMreaObservations();
  } catch (error) {
    text('mrea-import-status', error instanceof SyntaxError ? 'Paste the complete JSON alert message.' : message(error));
  }
});
$('edit-paper-equity').addEventListener('click', () => {
  if (!state?.can_edit_paper_equity || state.stats.equity == null) return;
  input('paper-equity-amount').value = Number(state.stats.equity).toFixed(2);
  $('paper-equity-status').hidden = true;
  $<HTMLDialogElement>('paper-equity-dialog').showModal();
});
$('paper-equity-form').addEventListener('submit', event => {
  event.preventDefault();
  const submit = $<HTMLButtonElement>('save-paper-equity');
  if (submit.disabled) return;
  submit.disabled = true;
  $('paper-equity-status').hidden = true;
  void api('/api/paper-equity', { amount: input('paper-equity-amount').value }).then(async () => {
    $<HTMLDialogElement>('paper-equity-dialog').close();
    toast('Paper equity saved');
    await refresh();
  }).catch(error => {
    $('paper-equity-status').hidden = false;
    text('paper-equity-status', message(error));
  }).finally(() => { submit.disabled = false; });
});
input('daily-loss-limit').addEventListener('input', () => {
  dailyLossDirty = true;
  text('daily-loss-message', '');
});
input('daily-loss-percent').addEventListener('input', () => {
  dailyPercentDirty = true;
  text('daily-loss-message', '');
});
for (const name of rollingWindows) {
  input('rolling-' + name).addEventListener('input', () => {
    rollingDirty.add(name);
    text('daily-loss-message', '');
  });
}
$('daily-loss-form').addEventListener('submit', event => {
  event.preventDefault();
  if (savingDailyLoss || state?.mode !== mode) return;
  const selectedMode = mode;
  const amount = input('daily-loss-limit').value;
  const percent = dailyPercentDirty ? input('daily-loss-percent').value || null : undefined;
  const rolling = Object.fromEntries([...rollingDirty].map(name => ['rolling_' + name, input('rolling-' + name).value || null]));
  savingDailyLoss = true;
  text('daily-loss-message', 'Saving loss limits…');
  renderSettings();
  void command('/api/daily-loss-limit', { mode: selectedMode, amount, percent, ...rolling }).then(() => {
    dailyLossDirty = false;
    dailyPercentDirty = false;
    rollingDirty.clear();
    if (selectedMode === mode) text('daily-loss-message', 'Loss limits saved.');
  }).catch(error => {
    if (selectedMode === mode) text('daily-loss-message', message(error));
  }).finally(() => { savingDailyLoss = false; renderSettings(); });
});
$('save-exits').addEventListener('click', () => {
  if (!state?.market) return;
  try { run(command('/api/exits', { mode, slug: state.market.slug, exits: exitPayload() }, 'Exit rules saved')); }
  catch (error) { toast(message(error), true); }
});
$('limit-exit-form').addEventListener('submit', event => {
  event.preventDefault();
  const position = state?.positions.find(item => item.slug === limitExitSlug);
  if (!position) { toast('Position is no longer open.', true); return; }
  const limit = String(Number((Number(input('exit-limit-price').value) / 100).toFixed(4)));
  const fraction = $<HTMLSelectElement>('exit-fraction').value;
  $<HTMLDialogElement>('limit-exit').close();
  run(review({ mode, slug: position.slug, side: position.side, action: 'sell', kind: 'limit', limit, fraction }));
});
input('secret-key').addEventListener('input', () => {
  text('connect-account', input('secret-key').value.trim() ? 'Verify and save key' : 'Connect with saved key');
});
$('settings-dialog').addEventListener('close', () => {
  input('secret-key').value = '';
  text('connect-account', 'Connect with saved key');
});
$('account-form').addEventListener('submit', event => {
  event.preventDefault();
  if (!csrf || connectingAccount || state?.demo) return;
  connectingAccount = true;
  renderSettings();
  const secret = input('secret-key').value.trim();
  input('secret-key').value = '';
  text('settings-message', 'Checking account buying power…');
  void api<{ saved: boolean }>('/api/account', { key_id: input('key-id').value.trim(), ...(secret ? { secret_key: secret } : {}) })
    .then(({ saved }) => {
      text('settings-message', saved ? 'Key saved and account connected.' : 'Account connected.');
      return refresh();
    })
    .catch(error => text('settings-message', message(error)))
    .finally(() => {
      connectingAccount = false;
      renderSettings();
      text('connect-account', input('secret-key').value.trim() ? 'Verify and save key' : 'Connect with saved key');
    });
});
$('approval').addEventListener('close', () => { currentPreview = undefined; });
$('confirm').addEventListener('click', () => {
  const preview = currentPreview;
  if (!preview || pendingPreview) return;
  pendingPreview = true;
  $<HTMLButtonElement>('confirm').disabled = true;
  text('approval-clock', '');
  text('approval-status', 'Checking order and account…');
  void api<Order>('/api/confirm', { token: preview.token }).then(async order => {
    $<HTMLDialogElement>('approval').close();
    toast(`${order.mode === 'paper' ? 'Paper order' : 'Funded order'} · ${order.state}${order.message ? ' · ' + order.message : ''}`,
      ['rejected', 'uncertain'].includes(order.state));
    await refresh();
  }).catch(error => {
    currentPreview = undefined;
    text('approval-status', message(error));
  }).finally(() => {
    pendingPreview = false;
  });
});
input('spread-limit').addEventListener('change', () => {
  const spread = input('spread-limit');
  if (state?.mode === 'paper' && spread.value && spread.reportValidity()) run(command('/api/paper-strategy-spread', {
    spread: (spread.valueAsNumber / 100).toFixed(2),
  }));
});
const shortcutSetting = input('keyboard-shortcuts');
let shortcutDefault = shortcutSetting.defaultChecked;
try { shortcutDefault = localStorage.getItem('roundline.keyboard-shortcuts') !== 'off'; }
catch { /* The toggle is still available for this page. */ }
rememberCheckbox(shortcutSetting, shortcutDefault);
function showShortcutState() {
  document.documentElement.classList.toggle('shortcuts-off', !shortcutSetting.checked);
  $('shortcut-guide').hidden = !shortcutSetting.checked;
}
shortcutSetting.addEventListener('change', showShortcutState);
showShortcutState();

pressed('[data-market]', 'market', key, 'selected');
renderMode();
pressed('[data-chart]', 'chart', selectedChart);
pressed('[data-range]', 'range', selectedRange);
pressed('[data-tab]', 'tab', tab);

document.addEventListener('keydown', event => {
  if (!shortcutSetting.checked || event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey || event.repeat || document.querySelector('dialog[open]') ||
      (event.target as HTMLElement)?.matches('input, textarea, select, [contenteditable]')) return;
  const shortcut = event.key.toLowerCase();
  if (shortcut === 's' || shortcut === 'h') {
    const current = state?.positions.find(position => position.slug === state?.market?.slug);
    if (current) run(cashOut(current.slug, shortcut === 'h' ? '0.5' : '1'));
  }
  if (shortcut === 'k' && !$<HTMLButtonElement>('gate').disabled) $('gate').click();
});

void api<{ token: string; login_required?: boolean; can_restart_worker?: boolean; can_check_updates?: boolean; saved_key_id?: string | null }>('/api/session').then(session => {
  csrf = session.token;
  if (session.saved_key_id && !input('key-id').value) input('key-id').value = session.saved_key_id;
  $('sign-out').hidden = !session.login_required;
  restartButton.hidden = !session.can_restart_worker;
  renderSettings();
  connect();
  if (session.can_check_updates) setupUpdates(api, waitForWorker, workerChanged);
})
  .catch(error => {
    sessionUnavailable = true;
    render();
    toast(`Unable to connect · ${message(error)}`, true);
  });
window.setInterval(tick, 350);

input('paper-slow-reversal').addEventListener('change', () => {
  if (savingPaperSlowReversal) return;
  const enabled = input('paper-slow-reversal').checked;
  savingPaperSlowReversal = true;
  renderSignals();
  run(command('/api/paper-late-trend-slow-reversal', { enabled }, enabled ? 'Slow-reversal exit enabled' : 'Slow-reversal exit disabled')
    .finally(() => { savingPaperSlowReversal = false; renderSignals(); }));
});
for (const { id, label } of paperStrategyTests) {
  input(id).addEventListener('change', () => {
    if (savingPaperStrategyTests.has(id)) return;
    const enabled = input(id).checked;
    savingPaperStrategyTests.add(id);
    renderSignals();
    run(command(`/api/${id}`, { enabled }, `${label} ${enabled ? 'enabled' : 'disabled'}`)
      .finally(() => { savingPaperStrategyTests.delete(id); renderSignals(); }));
  });
}
