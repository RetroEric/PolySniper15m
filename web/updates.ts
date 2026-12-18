type Status = {
  installed: string | null;
  available: string | null;
  checking: boolean;
  checked_at: number | null;
  check_error: string | null;
  phase: 'idle' | 'waiting' | 'preparing' | 'restarting' | 'failed';
  failure: string | null;
  notify: boolean;
  blockers: Partial<Record<'paper' | 'live', { positions: number; orders: number }>>;
};

export function setupUpdates(
  api: <T>(path: string, body?: unknown) => Promise<T>,
  waitForWorker: () => Promise<boolean>,
  workerChanged: () => Promise<boolean>,
) {
  const get = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
  const dialog = get<HTMLDialogElement>('updates-dialog');
  const check = get<HTMLButtonElement>('check-updates');
  const start = get<HTMLButtonElement>('start-upgrade');
  const cancel = get<HTMLButtonElement>('cancel-upgrade');
  const back = get<HTMLButtonElement>('return-to-trades');
  const skip = get<HTMLButtonElement>('skip-update');
  const remind = get<HTMLButtonElement>('remind-update');
  let status: Status | undefined;
  let acting = false;
  let dismissed = '';
  let reconnecting = false;
  let requestNumber = 0;
  const busy = () => status?.phase === 'waiting' || status?.phase === 'preparing' || status?.phase === 'restarting';
  const shorten = (revision: string) => revision.slice(0, 8);

  function showError(message: string) {
    const error = get('updates-error');
    error.textContent = message;
    error.hidden = !message;
  }

  function render() {
    const available = status?.available;
    const waiting = status?.phase === 'waiting';
    const versions = status?.installed && available
      ? `Installed ${shorten(status.installed)} · Available ${shorten(available)}` : '';
    let heading = 'Software updates';
    let detail = versions;
    let summary = status?.checking || !status ? 'Checking GitHub and downloading any update…' :
      status.check_error || (available ? 'Choose Start Upgrade to pause new entries.' : 'PolySniper15m is up to date.');

    if (available && !busy() && !status?.checking) {
      heading = 'Update downloaded';
      detail += ' The upgrade waits for open positions and unresolved orders in both modes. Expired trades continue settlement after restart. Paper bots and funded automation restart paused.';
    }
    if (waiting) {
      heading = 'Waiting for trades to finish';
      summary = 'New entries are paused. Exits and settlements continue. The upgrade starts automatically once open positions expire or close and all orders resolve.';
      const counts = (['paper', 'live'] as const).map(mode => {
        const exposure = status?.blockers[mode];
        return exposure && `${mode === 'paper' ? 'Paper' : 'Funded'} · ${exposure.positions} open positions, ${exposure.orders} active or unresolved orders`;
      }).filter(Boolean);
      detail = counts.join(' | ') + ' Back to trades keeps the upgrade queued. Cancel upgrade removes the entry pause.';
    } else if (status?.phase === 'preparing') {
      heading = 'Preparing upgrade';
      summary = 'Building the new version and backing up the trade ledger. The worker will restart and sign you out.';
    } else if (status?.phase === 'restarting') {
      heading = 'Restarting worker';
      summary = 'Waiting for PolySniper15m to come back…';
    }

    get('updates-title').textContent = heading;
    get('updates-status').textContent = summary;
    get('updates-detail').textContent = detail;
    check.textContent = busy() ? 'Upgrade progress' : 'Check for Updates';
    start.hidden = skip.hidden = remind.hidden = !available || busy() || !!status?.checking;
    cancel.hidden = back.hidden = !waiting;
    for (const button of [start, skip, remind, cancel]) button.disabled = acting;
  }

  async function reconnect() {
    if (reconnecting) return;
    reconnecting = true;
    if (status) status.phase = 'restarting';
    render();
    if (!dialog.open && !document.querySelector('dialog[open]')) dialog.showModal();
    if (!await waitForWorker()) {
      showError('PolySniper15m is taking longer to respond. Refresh the page to check again.');
      reconnecting = false;
    }
  }

  function receive(next: Status) {
    status = next;
    render();
    showError(next.failure || '');
    if (!next.notify) dismissed = '';
    if (next.phase === 'restarting') void reconnect();
    if (!next.checking && next.notify && next.available !== dismissed && !busy() && !document.querySelector('dialog[open]')) {
      dialog.showModal();
    }
  }

  async function poll() {
    if (!acting && !reconnecting) {
      const request = requestNumber;
      try {
        const next = await api<Status>('/api/updates');
        if (request === requestNumber) receive(next);
      } catch {
        // The old worker may exit between two status polls.
        if (request === requestNumber && busy() && await workerChanged()) window.location.reload();
      }
    }
    window.setTimeout(poll, busy() ? 1_500 : 15_000);
  }

  async function act(path: string, body: object = {}) {
    if (acting) return;
    acting = true;
    requestNumber++;
    showError('');
    render();
    if (path === 'check') get('updates-status').textContent = 'Checking GitHub and downloading any update…';
    try {
      receive(await api<Status>(`/api/updates/${path}`, body));
      if (path === 'notice') dialog.close();
    } catch (error) {
      showError(error instanceof Error ? error.message : String(error));
    } finally {
      acting = false;
      render();
    }
  }

  check.hidden = false;
  check.addEventListener('click', () => {
    if (!dialog.open) dialog.showModal();
    if (!busy()) void act('check');
  });
  dialog.addEventListener('close', () => { dismissed = status?.notify ? status.available ?? '' : ''; });
  get('close-updates').addEventListener('click', () => dialog.close());
  back.addEventListener('click', () => dialog.close());
  cancel.addEventListener('click', () => void act('cancel'));
  start.addEventListener('click', () => void act('start', { revision: status?.available }));
  skip.addEventListener('click', () => void act('notice', { revision: status?.available, choice: 'skip' }));
  remind.addEventListener('click', () => void act('notice', { revision: status?.available, choice: 'later' }));
  void poll();
}
