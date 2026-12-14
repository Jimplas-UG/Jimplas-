/** Scanner execution queue helpers — Watching / Pending short entries. */

export const RETRACE_ENTRY_PCT = 0.7;
export const GAIN_THRESHOLD_PCT = 5.0;

/** Live entry rules from the scanner status (fallback: legacy constants). */
export function scannerRules(meta) {
  const num = (v, d) => (Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : d);
  return {
    variant: meta?.scanner_variant || null,
    retracePct: num(meta?.retrace_entry_pct, RETRACE_ENTRY_PCT),
    maxRetracePct: num(meta?.max_retrace_entry_pct, null),
    gainPct: num(meta?.gain_threshold_pct, GAIN_THRESHOLD_PCT),
    min24h: num(meta?.min_pct_24h, null),
    max24h: num(meta?.max_pct_24h, null),
    minVolUsd: num(meta?.min_quote_vol_24h, null),
    tpPct: num(meta?.short_tp_pct, null),
    stopPct: num(meta?.invalidation_pct, null),
    blockHours: num(meta?.invalidation_cooldown_s, 0) / 3600,
    hedges: meta?.recovery_hedges_enabled !== false,
  };
}

/** Live trade statuses from the Python scanner (Short → Long 1 → Long 2). */
export const ACTIVE_TRADE_STATUSES = new Set(['Short', 'Long 1', 'Long 2']);

const STATUS_RANK = {
  Pending: 0,
  Watching: 1,
  Short: 2,
  'Long 1': 3,
  'Long 2': 4,
};

const QUEUE_STATUSES = new Set(['Watching', 'Pending']);

/** Normalize legacy scanner status strings for display and sorting. */
export function normalizeScannerStatus(status) {
  const s = String(status || '');
  if (s === 'Short 1' || s === 'Short1' || s === 'SHORT') return 'Short';
  if (s === 'Long1' || s === 'Long' || s === 'LONG') return 'Long 1';
  if (s === 'Short 2' || s === 'Short2' || s === 'Long2') return 'Long 2';
  return s;
}

export function isActiveTradeStatus(status) {
  return ACTIVE_TRADE_STATUSES.has(normalizeScannerStatus(status));
}

export function isExecutionQueueStatus(status) {
  return QUEUE_STATUSES.has(String(status || ''));
}

export function pickExecutionCandidates(rows) {
  return (rows || [])
    .filter((r) => isExecutionQueueStatus(r.status))
    .sort((a, b) => {
      const ra = STATUS_RANK[a.status] ?? 9;
      const rb = STATUS_RANK[b.status] ?? 9;
      if (ra !== rb) return ra - rb;
      return Number(b.pctGain ?? 0) - Number(a.pctGain ?? 0);
    });
}

export function pickPrimaryExecutionCandidate(rows, scannerMeta) {
  const candidates = pickExecutionCandidates(rows);
  if (candidates.length) return candidates[0];
  const sym = scannerMeta?.best_pending || scannerMeta?.active_symbol;
  if (!sym) return null;
  return (rows || []).find((r) => r.symbol === sym) || null;
}

export function executionStatusHint(row, meta) {
  if (!row) return '';
  const entryPct = scannerRules(meta).retracePct;
  if (row.status === 'Pending') {
    return `Retrace ${Number(row.retracePct ?? 0).toFixed(2)}% ≥ ${entryPct}% — armed for short entry`;
  }
  if (row.status === 'Watching') {
    const retrace = Number(row.retracePct ?? 0);
    const need = Math.max(0, entryPct - retrace);
    return `+${Number(row.pctGain ?? 0).toFixed(2)}% on ${row.timeframe || 'tick'} — waiting ${need.toFixed(2)}% more retrace`;
  }
  return '';
}

export function formatScannerStatus(status) {
  return normalizeScannerStatus(status);
}
