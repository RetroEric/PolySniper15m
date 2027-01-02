type Mode = 'paper' | 'live';
type Side = 'UP' | 'DOWN';
type Cash = string | number | null;
type Exits = { stop?: Cash; take?: Cash; trail?: Cash; timed?: number };
type Position = { slug: string; side: Side; source: string; qty: Cash; pending: boolean; exits: Exits };
type Order = { id: string; slug: string; side: Side; action: string; source: string; state: string; filled: Cash; qty: Cash; limit: Cash; message: string };
type State = {
  mode: Mode; key: string; now: number; demo: boolean; halt: boolean;
  market: { slug: string; start: number; end: number; tick: Cash } | null;
  book: { fresh: boolean; age: number } | null;
  depth: Record<Side, { buy: [Cash, Cash][]; sell: [Cash, Cash][] }>;
  positions: Position[]; orders: Order[]; per_order_limit?: Cash;
  account: { connected: boolean }; stats: { daily_loss_reached: boolean; daily_risk_remaining?: Cash; risk_remaining?: Cash };
};
type Context = { mode: Mode; key: string; state?: State; fresh: boolean; now: number };
type Options = {
  context: () => Context;
  api: <T>(path: string, body?: unknown) => Promise<T>;
  refresh: () => Promise<void>;
  changeMode: (mode: Mode) => void;
};

const active = new Set(['working', 'partial', 'submitted', 'submitting', 'uncertain']);
const el = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const field = (id: string) => el<HTMLInputElement>(id);
const buttons = (selector: string) => [...document.querySelectorAll<HTMLButtonElement>(selector)];
const cents = (price: Cash | undefined) => price == null ? '––' : `${Number((Number(price) * 100).toFixed(2))}¢`;
const put = (id: string, value: string) => { el(id).textContent = value; };
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

export function setupManualDesk({ context, api, refresh, changeMode }: Options) {
  let side: Side = 'UP';
  let target = 95;
  let busy = false;
  let needsRefresh = false;
  let lastMode: Mode | undefined;
  let ordersFingerprint = '';
  const kind = el<HTMLSelectElement>('manual-kind');
  const signature = (c: Context) => `${c.mode}:${c.key}:${c.state?.market?.slug ?? ''}`;
  const rules = (): Exits => ({
    ...(field('manual-cashout').checked ? { take: (target / 100).toFixed(2) } : {}),
    ...(field('manual-rug').checked ? { stop: '0.20' } : {}),
  });
  const consent = () => context().mode === 'paper' || field('manual-live-enabled').checked;

  function render() {
    const c = context();
    const s = c.state;
    if (lastMode !== c.mode) {
      field('manual-live-enabled').checked = false;
      lastMode = c.mode;
    }
    const market = s?.market;
    const holding = s?.positions.find(p => p.slug === market?.slug);
    const manualHolding = holding?.source === 'manual_desk' && !holding.pending ? holding : undefined;
    const working = s?.orders.some(o => o.slug === market?.slug && active.has(o.state));
    const ready = Boolean(s && market && c.fresh && s.book?.fresh && c.now < market.end);
    const connected = c.mode === 'paper' || Boolean(s?.account.connected && !s.demo);
    const enabled = ready && connected && consent() && !busy && !needsRefresh && !working;
    put('manual-mode', c.mode === 'paper' ? s?.demo ? 'DEMO · PAPER' : 'PAPER' : 'FUNDED · REAL MONEY');
    el('manual-mode').classList.toggle('funded', c.mode === 'live');
    put('manual-market', `${c.key} · ${market?.slug ?? 'Waiting for round'} · selected ${side}`);
    for (const outcome of ['UP', 'DOWN'] as const) {
      const d = s?.depth[outcome];
      put(`manual-${outcome.toLowerCase()}-quote`, `ask ${cents(d?.buy[0]?.[0])} / bid ${cents(d?.sell[0]?.[0])}`);
    }
    el('manual-live-consent').hidden = c.mode !== 'live';
    el('manual-limit-field').hidden = kind.value !== 'limit';
    if (market) {
      field('manual-limit').step = String(Number(market.tick) * 100);
      field('manual-limit').min = String(Number(market.tick) * 100);
      field('manual-limit').max = String((1 - Number(market.tick)) * 100);
    }
    for (const b of buttons('[data-manual-side]')) {
      const selected = b.dataset.manualSide === side;
      b.classList.toggle('on', selected); b.setAttribute('aria-pressed', String(selected)); b.disabled = busy;
    }
    for (const b of buttons('[data-manual-target]')) {
      const selected = Number(b.dataset.manualTarget) === target;
      b.classList.toggle('on', selected); b.setAttribute('aria-pressed', String(selected)); b.disabled = busy;
    }
    const remaining = s?.stats.risk_remaining ?? s?.stats.daily_risk_remaining;
    const buyCap = Math.min(Number(s?.per_order_limit ?? 10), Number(remaining ?? Infinity));
    for (const b of buttons('[data-manual-action]')) {
      const buy = b.dataset.manualAction === 'buy';
      b.disabled = !enabled || (buy
        ? Boolean(s?.halt || s?.stats.daily_loss_reached || holding || !market || market.end - c.now <= 10 || Number(b.dataset.amount) > buyCap)
        : !manualHolding || manualHolding.side !== side);
      b.textContent = `${buy ? 'Buy' : 'Sell ≈'} $${b.dataset.amount} ${side}`;
    }
    for (const id of ['manual-kind', 'manual-limit', 'manual-cashout', 'manual-rug', 'manual-live-enabled']) {
      (el(id) as HTMLInputElement).disabled = busy;
    }
    el<HTMLButtonElement>('manual-test').disabled = busy;
    el('manual-funded-preset').hidden = c.mode !== 'live';
    el<HTMLButtonElement>('manual-funded-preset').disabled = busy;
    el<HTMLButtonElement>('manual-apply-exits').disabled = busy || !connected || !consent() || !manualHolding;
    put('manual-holding', manualHolding
      ? `Holding ${Number(manualHolding.qty)} ${manualHolding.side} · cashout ${manualHolding.exits.take ? cents(manualHolding.exits.take) : 'off'} · rug guard ${manualHolding.exits.stop ? cents(manualHolding.exits.stop) : 'off'}`
      : holding ? 'This round has a strategy holding. Manage it in Positions & exits.' : 'No manual holding in this round.');
    put('manual-readiness', busy ? 'Checking order and account…'
      : needsRefresh ? 'Order status needs a fresh connection. Reload before another order.'
      : !ready ? 'Waiting for a fresh, open book.'
        : !connected ? 'Connect a funded account, or use the Paper test preset.'
          : !consent() ? 'Enable one-click real-money orders above to use this desk.'
            : working ? 'Resolve the working order for this round before another order.'
              : s?.halt ? 'New buys are paused. Exits remain available.'
                : s?.stats.daily_loss_reached ? 'Daily loss limit reached. Exits remain available.'
                  : buyCap < 2 ? 'No buy preset fits the current limits. Exits remain available.'
                  : `One click submits the selected ${side} order. Buy cap is $${buyCap.toFixed(2)}.`);
    const orders = (s?.orders ?? []).filter(o => o.source === 'manual_desk' && o.slug === market?.slug).slice(0, 5);
    const fingerprint = JSON.stringify([orders, busy, c.mode]);
    if (fingerprint !== ordersFingerprint) {
      ordersFingerprint = fingerprint;
      el('manual-orders').replaceChildren(...orders.map(o => {
        const row = document.createElement('div'); row.className = 'manual-order-status';
        const label = document.createElement('span');
        label.textContent = `${o.action} ${o.side} · ${o.state} · ${Number(o.filled)}/${Number(o.qty)} filled · limit ${cents(o.limit)}${o.message ? ` · ${o.message}` : ''}`;
        row.append(label);
        if (active.has(o.state) && o.state !== 'uncertain' && o.state !== 'submitting') {
          const cancel = document.createElement('button');
          cancel.type = 'button'; cancel.className = 'secondary'; cancel.textContent = 'Cancel'; cancel.disabled = busy;
          const orderMode = c.mode;
          cancel.onclick = () => void perform(async () => {
            await api(`/api/cancel/${orderMode}/${encodeURIComponent(o.id)}`, {});
            put('manual-result', 'Cancellation requested. Check the order status for confirmation.');
          });
          row.append(cancel);
        }
        return row;
      }));
    }
  }

  async function perform(action: () => Promise<void>) {
    if (busy) return;
    busy = true; render();
    try { await action(); }
    catch (error) { put('manual-result', `${errorText(error)}. Check Orders before trying again; no automatic retry was sent.`); }
    finally {
      // Keep controls locked until a new snapshot reflects the submission.
      try { await refresh(); needsRefresh = false; } catch { needsRefresh = true; put('manual-result', 'Unable to refresh. Check the journal before placing another order.'); }
      busy = false; render();
    }
  }

  for (const b of buttons('[data-manual-action]')) b.addEventListener('click', () => {
    render();
    if (b.disabled || !consent()) return;
    if (kind.value === 'limit' && !field('manual-limit').reportValidity()) return;
    const c = context();
    if (!c.state?.market) return;
    const action = b.dataset.manualAction!;
    const body = {
      mode: c.mode, slug: c.state.market.slug, side, action, amount: b.dataset.amount!, kind: kind.value,
      ...(kind.value === 'limit' ? { limit: (field('manual-limit').valueAsNumber / 100).toFixed(4) } : {}),
      ...(action === 'buy' ? { cashout: rules().take ?? null, rug_guard: field('manual-rug').checked } : {}),
    };
    const scope = signature(c);
    void perform(async () => {
      const preview = await api<{ token: string }>('/api/manual/preview', body);
      if (scope !== signature(context()) || !consent() || !context().fresh) {
        put('manual-result', 'Market or account changed. Order was not submitted.'); return;
      }
      const order = await api<Order>('/api/confirm', { token: preview.token });
      put('manual-result', `${body.mode === 'paper' ? 'Paper' : 'Funded'} ${action} ${body.side} · ${order.state} · ${Number(order.filled)}/${Number(order.qty)} filled${order.message ? ` · ${order.message}` : ''}`);
    });
  });
  for (const b of buttons('[data-manual-side]')) b.onclick = () => { side = b.dataset.manualSide as Side; render(); };
  for (const b of buttons('[data-manual-target]')) b.onclick = () => {
    target = Number(b.dataset.manualTarget); field('manual-cashout').checked = true; render();
  };
  for (const id of ['manual-kind', 'manual-live-enabled', 'manual-cashout', 'manual-rug']) el(id).addEventListener('change', render);
  function applyPreset(mode: Mode) {
    if (mode === 'paper') changeMode('paper');
    if (mode === 'live' && context().mode !== 'live') return;
    kind.value = 'limit'; field('manual-limit').value = '95';
    target = 99; field('manual-cashout').checked = true; field('manual-rug').checked = true;
    put('manual-result', `${mode === 'paper' ? 'Paper' : 'Funded'} preset ready. Buy at 95¢ or better, cashout at 99¢, rug guard at 20¢. No order placed.`);
    render();
  }
  el('manual-test').onclick = () => applyPreset('paper');
  el('manual-funded-preset').onclick = () => applyPreset('live');
  el('manual-apply-exits').onclick = () => {
    const c = context();
    const holding = c.state?.positions.find(p => p.slug === c.state?.market?.slug && p.source === 'manual_desk' && !p.pending);
    if (busy || !holding || !consent()) return;
    const exits = { ...holding.exits, take: null, stop: null, ...rules() };
    void perform(async () => {
      await api('/api/exits', { mode: c.mode, slug: holding.slug, exits });
      put('manual-result', 'Manual holding exit rules updated.');
    });
  };
  return { render };
}
