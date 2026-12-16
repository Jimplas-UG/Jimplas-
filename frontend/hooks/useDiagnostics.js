import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchBinanceDiagnostics } from '../broker/binanceFuturesApi';

const FAST_RETRY_MS = 2500;
/** Last answer, so the panel opens filled in instead of blank. */
let lastDiagnostics = null;

function streamsUp(d) {
  return !!(
    d?.ok &&
    (d.user_data_stream?.ws_connected || d.scanner_stream?.ws_connected || d.tick_stream?.ws_connected)
  );
}

/** Live VPS/Binance diagnostics. Re-checks every 2.5 s until streams are up, then slow interval. */
export function useDiagnostics(baseUrl, { enabled = true, intervalMs = 12000 } = {}) {
  const [data, setData] = useState(lastDiagnostics);
  const [loading, setLoading] = useState(false);
  const mounted = useRef(true);

  const refresh = useCallback(async () => {
    if (!enabled || !baseUrl?.trim()) return;
    setLoading(true);
    try {
      const j = await fetchBinanceDiagnostics(baseUrl);
      if (j?.ok) lastDiagnostics = j;
      if (mounted.current) setData(j);
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, [baseUrl, enabled]);

  useEffect(() => {
    mounted.current = true;
    if (!enabled || !baseUrl?.trim()) return undefined;
    let timer = null;
    let stopped = false;
    const tick = async () => {
      let j = null;
      if (!enabled || !baseUrl?.trim()) return;
      setLoading(true);
      try {
        j = await fetchBinanceDiagnostics(baseUrl, 6000);
        if (j?.ok) lastDiagnostics = j;
        if (mounted.current && !stopped) setData(j);
      } finally {
        if (mounted.current) setLoading(false);
      }
      if (stopped) return;
      timer = setTimeout(tick, streamsUp(j) ? intervalMs : FAST_RETRY_MS);
    };
    void tick();
    return () => {
      stopped = true;
      mounted.current = false;
      if (timer) clearTimeout(timer);
    };
  }, [baseUrl, enabled, intervalMs]);

  return { diagnostics: data, loading, refresh };
}
