/**
 * Trade-history rows from the bridge (/api/logs deals) are per FILL. One market order can fill in
 * several pieces (a SAPIEN stop-loss close swept 5 book levels). Keying rows by order id kept only
 * one piece — the desk showed a −$20.06 close as −$0.007.
 */

/** Unique per fill: Binance trade id first, order id only for rows that have no trade id. */
export function dealFillKey(d) {
  const t = d?.ticket ?? d?.id ?? d?.tradeId;
  if (t != null && String(t) !== '') return `t:${t}`;
  const o = d?.order_id ?? d?.orderId ?? d?.order;
  if (o != null && String(o) !== '') return `o:${o}`;
  return '';
}

/** Permanent union of fill rows, newest first — never drops prior rows on a partial poll. */
export function mergeDealRows(prev, incoming, maxLen = 200) {
  const out = [];
  const seen = new Set();
  const push = (row) => {
    if (!row || typeof row !== 'object') return;
    const key = dealFillKey(row);
    if (key) {
      if (seen.has(key)) return;
      seen.add(key);
    }
    out.push(row);
  };
  for (const row of incoming || []) push(row);
  for (const row of prev || []) push(row);
  out.sort((a, b) => (Number(b.time) || 0) - (Number(a.time) || 0));
  return out.slice(0, maxLen);
}

/** Leg the fill belongs to: SHORT/LONG from position side, never from BUY/SELL alone. */
export function dealLeg(d) {
  const ps = String(d?.position_side ?? d?.positionSide ?? '').toUpperCase();
  if (ps === 'SHORT' || ps === 'LONG') return ps;
  const s = String(d?.side ?? d?.type ?? '').toUpperCase();
  if (s.includes('SHORT')) return 'SHORT';
  if (s.includes('LONG')) return 'LONG';
  // One-way mode: an opening SELL is a short; a closing BUY also belongs to a short.
  if (s === 'SELL') return d?.is_close === true ? 'LONG' : 'SHORT';
  if (s === 'BUY') return d?.is_close === true ? 'SHORT' : 'LONG';
  return s || '—';
}

/** One row per order: fills summed (qty, PnL, fees), price volume-weighted. */
export function groupDealsByOrder(rows) {
  const groups = new Map();
  const out = [];
  for (const d of rows || []) {
    const oid = d?.order_id ?? d?.orderId ?? d?.order;
    if (oid == null || String(oid) === '') {
      out.push({ ...d, fills: 1 });
      continue;
    }
    const key = `${String(d.symbol || '').toUpperCase()}|${oid}`;
    let g = groups.get(key);
    if (!g) {
      g = { ...d, volume: 0, quote_qty: 0, profit: 0, realized_pnl: 0, commission: 0, fills: 0, time: 0 };
      groups.set(key, g);
      out.push(g);
    }
    const qty = Number(d.volume ?? d.qty ?? 0) || 0;
    const px = Number(d.price ?? 0) || 0;
    g.volume += qty;
    g.quote_qty += Number(d.quote_qty ?? qty * px) || 0;
    g.profit += Number(d.profit ?? d.realized_pnl ?? 0) || 0;
    g.realized_pnl = g.profit;
    g.commission += Number(d.commission ?? 0) || 0;
    g.fills += 1;
    g.time = Math.max(Number(g.time) || 0, Number(d.time) || 0);
    if (d.is_close === true) g.is_close = true;
  }
  for (const g of out) {
    if (g.fills > 1 && g.volume > 0 && g.quote_qty > 0) g.price = g.quote_qty / g.volume;
    if (g.fills > 1) g.volume = Math.round(g.volume * 1e8) / 1e8;
  }
  out.sort((a, b) => (Number(b.time) || 0) - (Number(a.time) || 0));
  return out;
}
