export type MreaObservation = { event: 'SUPPORT_CROSS' | 'RESISTANCE_CROSS'; ticker: string; interval: '5' | '15'; timestamp: number };

export function parseMreaObservation(message: string): MreaObservation {
  if (message.length > 4096) throw new Error('Paste one MREA alert message at a time.');
  const payload = JSON.parse(message);
  if (!payload || payload.source !== 'MREA' || !['SUPPORT_CROSS', 'RESISTANCE_CROSS'].includes(payload.event)
      || typeof payload.ticker !== 'string' || !/^(?:[A-Z0-9_]+:)?(?:BTC|ETH)USDT?$/.test(payload.ticker)
      || !['5', '15'].includes(payload.interval) || typeof payload.timestamp !== 'string'
      || !/(?:Z|[+-]\d{2}:\d{2})$/.test(payload.timestamp)) {
    throw new Error('Paste the JSON from a triggered BTC or ETH MREA alert in the TradingView log.');
  }
  const timestamp = Date.parse(payload.timestamp) / 1000;
  if (!Number.isFinite(timestamp) || timestamp <= 0 || timestamp > Date.now() / 1000 + 300) {
    throw new Error('The TradingView alert timestamp is invalid.');
  }
  return { event: payload.event, ticker: payload.ticker, interval: payload.interval, timestamp };
}
