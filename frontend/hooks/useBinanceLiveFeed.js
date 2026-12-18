import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { dealFillKey } from '../lib/dealRows';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { buildBundleFromM30Bars } from '../lib/marketBundle';
import { DEFAULT_CHART_SYMBOL, sanitizeFuturesSymbol } from '../lib/futuresSymbol';
import { roundFuturesMid } from '../lib/futuresPrice';
import { DISPLAY_PIP_SIZE } from '../security/deskConstants';
import { liveFloatingTotal, liveLegProfit, mergeStickyAccount, MAX_MARK_REL_MOVE } from '../lib/liveFloatingPnl';
import {
  fetchBinanceBarsM30,
  fetchBinanceDeals,
  fetchBinancePositions,
  fetchBinanceSymbolSpec,
  fetchBinanceTick,
  binanceFetch,
  pickReachableBinanceBridgeUrl,
} from '../broker/binanceFuturesApi';
import { subscribeBinanceTickStream } from '../broker/binanceTickStream';
import { formatBinanceNetworkError } from '../utils/binanceApiUrl';
import { rewriteLocalhostBridgeUrl } from '../utils/bridgeLanUrl';

const PIP = DISPLAY_PIP_SIZE;
/** Minimum M30 bars for engine gates on first paint (~1 day). */
const STARTUP_BARS = 48;
/** Deeper history loaded in background after UI is interactive. */
const FULL_BARS = 240;
const CACHE_KEY = '@bilshenz_v1/binanceFeedCache';
const DEALS_CACHE_KEY = '@bilshenz_v1/brokerDealsCache';
const ACCOUNT_CACHE_KEY = '@bilshenz_v1/brokerAccountCache';
const CACHE_TTL_MS = 20 * 60 * 1000;

const lastSavedJson = new Map();
/** Write a cache key only when its JSON changed (saves a disk write every poll). */
function saveIfChanged(key, value) {
  let json;
  try {
    json = JSON.stringify(value);
  } catch {
    return;
  }
  if (lastSavedJson.get(key) === json) return;
  lastSavedJson.set(key, json);
  void AsyncStorage.setItem(key, json).catch(() => {});
}

function sameContent(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a) && a.length !== b.length) return false;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

/** Wrap a useState setter so identical content keeps the previous object (no re-render). */
export function sameContentSetter(rawSet) {
  return (next) =>
    rawSet((prev) => {
      const value = typeof next === 'function' ? next(prev) : next;
      return sameContent(prev, value) ? prev : value;
    });
}
const STALE_CACHE_MS = 24 * 60 * 60 * 1000;
const MIN_CACHE_BARS = 12;
const STARTUP_TIMEOUT_MS = 4500;
const STARTUP_RETRIES = 1;
const BROKER_DEALS_MAX = 200;
/** After CLOSE_OK, ignore sticky ghosts for this symbol while REST cools. */
const CLOSE_TOMBSTONE_MS = 45000;

// Per-fill key — order id collapsed multi-fill closes to one piece (see lib/dealRows.js).
function dealRowKey(d) {
  return dealFillKey(d);
}

/** Merge poll results with last-known rows — never drop seeded close fills on partial /api/logs. */
function mergeBrokerDeals(prev, incoming, { stale = false, maxLen = BROKER_DEALS_MAX } = {}) {
  // Permanent union — never drop prior history when a poll returns a partial snapshot.
  const out = [];
  const seen = new Set();
  const push = (row) => {
    if (!row || typeof row !== 'object') return;
    const key = dealRowKey(row);
    if (key) {
      if (seen.has(key)) return;
      seen.add(key);
    }
    out.push(row);
  };
  // Prefer freshest incoming rows first, then keep every previous row not already seen.
  for (const row of incoming || []) push(row);
  for (const row of prev || []) push(row);
  out.sort((a, b) => (Number(b.time) || 0) - (Number(a.time) || 0));
  return out.slice(0, maxLen);
}

async function fetchStatusAccount(base) {
  try {
    const res = await binanceFetch(base, '/api/status', {}, 12000);
    if (!res.ok) return { connected: false, account: null, stale: true };
    const j = await res.json();
    const acct = j.account && typeof j.account === 'object' ? j.account : null;
    return {
      connected: !!j.connected,
      account: acct,
      stale: !!j.stale || !!acct?.stale,
      restCoolS: Number(j.rest_cool_s) || 0,
      warning: j.warning || acct?.warning || null,
    };
  } catch {
    return { connected: false, account: null, stale: true };
  }
}

function applyTickState(tk, setters) {
  if (!tk) return;
  const { setBid, setAsk, setPrice, setSpreadPips, setResolvedSymbol } = setters;
  if (Number.isFinite(tk.bid)) setBid(tk.bid);
  if (Number.isFinite(tk.ask)) setAsk(tk.ask);
  const mid = Number.isFinite(tk.bid) && Number.isFinite(tk.ask) ? (tk.bid + tk.ask) / 2 : null;
  if (Number.isFinite(mid)) setPrice(roundFuturesMid(mid));
  if (Number.isFinite(tk.bid) && Number.isFinite(tk.ask)) {
    setSpreadPips(parseFloat(((tk.ask - tk.bid) / PIP).toFixed(2)));
  }
  if (tk.symbol) setResolvedSymbol(sanitizeFuturesSymbol(tk.symbol, DEFAULT_CHART_SYMBOL));
}

async function readBarCache(sym) {
  try {
    const raw = await AsyncStorage.getItem(CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed?.bars?.length || parsed.sym !== sym) return null;
    const age = Date.now() - (parsed.ts ?? 0);
    if (age > STALE_CACHE_MS) return null;
    return { bars: parsed.bars, stale: age > CACHE_TTL_MS };
  } catch {
    return null;
  }
}

async function writeBarCache(sym, bars) {
  if (!bars?.length) return;
  try {
    await AsyncStorage.setItem(
      CACHE_KEY,
      JSON.stringify({ ts: Date.now(), sym, bars: bars.slice(-FULL_BARS) }),
    );
  } catch {
    /* ignore */
  }
}

/**
 * Live Binance Futures quotes, account, and M30 history.
 */
export function useBinanceLiveFeed({
  baseUrl,
  connected,
  enabled = true,
  symbol = DEFAULT_CHART_SYMBOL,
  pollTicks = true,
  loadBars = true,
  /** When true, load public quotes/bars even if API session is not logged in. */
  publicQuotes = true,
  /** Slow REST/UI churn without tearing WebSocket (e.g. Profile tab). */
  pauseFeedUi = false,
  onBridgeUrlResolved,
}) {
  const [price, setPrice] = useState(null);
  const [bid, setBid] = useState(null);
  const [ask, setAsk] = useState(null);
  const [spreadPips, setSpreadPips] = useState(null);
  const [account, setAccountRaw] = useState(null);
  const [marketBundle, setMarketBundle] = useState(null);
  const [resolvedSymbol, setResolvedSymbol] = useState(symbol);
  const [brokerDeals, setBrokerDealsRaw] = useState([]);
  const [positions, setPositionsRaw] = useState([]);
  // Polls return fresh objects every few seconds even when nothing changed. Each new object
  // redraws the whole app from the root, which is what made taps feel slow: keep the old
  // object when the content is identical so React skips the redraw.
  const setAccount = useMemo(() => sameContentSetter(setAccountRaw), []);
  const setBrokerDeals = useMemo(() => sameContentSetter(setBrokerDealsRaw), []);
  const setPositions = useMemo(() => sameContentSetter(setPositionsRaw), []);
  const [positionsStale, setPositionsStale] = useState(false);
  const [positionsCoolS, setPositionsCoolS] = useState(0);
  const [symbolSpec, setSymbolSpec] = useState(null);
  const [feedError, setFeedError] = useState('');
  const [feedReady, setFeedReady] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);
  const symRef = useRef(symbol);
  const bgLoadRef = useRef(false);
  const everReadyRef = useRef(false);
  const positionsRef = useRef([]);
  const accountRef = useRef(null);
  const dealsRef = useRef([]);
  const emptyPosStreakRef = useRef(0);
  /** @type {React.MutableRefObject<Map<string, number>>} */
  const closeTombstoneRef = useRef(new Map());
  const pauseFeedUiRef = useRef(pauseFeedUi);
  pauseFeedUiRef.current = pauseFeedUi;
  const lastTickUiAtRef = useRef(0);

  const markCloseTombstone = useCallback((symbol) => {
    const sym = String(symbol || '').toUpperCase();
    if (!sym) return;
    if (sym === '*') {
      closeTombstoneRef.current.set('*', Date.now());
      return;
    }
    closeTombstoneRef.current.set(sym, Date.now());
  }, []);

  const filterTombstonedPositions = useCallback((rows) => {
    const now = Date.now();
    const map = closeTombstoneRef.current;
    // Expire old tombstones.
    for (const [k, ts] of [...map.entries()]) {
      if (now - ts > CLOSE_TOMBSTONE_MS) map.delete(k);
    }
    if (!map.size) return Array.isArray(rows) ? rows : [];
    if (map.has('*')) return [];
    return (Array.isArray(rows) ? rows : []).filter((p) => {
      const sym = String(p?.symbol || '').toUpperCase();
      return !sym || !map.has(sym);
    });
  }, []);

  const zeroAccountFloatingIfFlat = useCallback((openLen) => {
    if (openLen > 0) return;
    const prev = accountRef.current;
    if (!prev) return;
    if (Number(prev.profit) === 0) return;
    const next = {
      ...prev,
      profit: 0,
      equity: prev.balance != null ? Number(prev.balance) : prev.equity,
    };
    accountRef.current = next;
    setAccount(next);
  }, []);

  const commitAccount = useCallback((next) => {
    const merged = mergeStickyAccount(accountRef.current, next);
    if (merged === accountRef.current && next && !next.stale) {
      // Still refresh profit from live positions when present.
    }
    // If book is flat locally, never keep a non-zero sticky floating from cool account.
    if ((positionsRef.current || []).length === 0 && merged && Number(merged.profit) !== 0) {
      const flatAcct = {
        ...merged,
        profit: 0,
        equity: merged.balance != null ? Number(merged.balance) : merged.equity,
      };
      accountRef.current = flatAcct;
      setAccount(flatAcct);
      if (flatAcct.balance != null || flatAcct.equity != null) {
        saveIfChanged(ACCOUNT_CACHE_KEY, flatAcct);
      }
      return;
    }
    accountRef.current = merged;
    setAccount(merged);
    if (merged && (merged.balance != null || merged.equity != null)) {
      saveIfChanged(ACCOUNT_CACHE_KEY, merged);
    }
  }, []);

  const commitDeals = useCallback((result) => {
    const incoming = Array.isArray(result?.deals) ? result.deals : Array.isArray(result) ? result : [];
    const stale = !!(result && typeof result === 'object' && result.stale);
    const prev = dealsRef.current || [];
    // Never clear previous history — empty/failed polls keep what we already show.
    if (!incoming.length) {
      if (prev.length > 0) return;
      return;
    }
    const merged = mergeBrokerDeals(prev, incoming, { stale });
    dealsRef.current = merged;
    setBrokerDeals(merged);
    saveIfChanged(DEALS_CACHE_KEY, merged);
  }, []);

  const applyLiveMarkToPositions = useCallback((mark, symbolHint) => {
    const markN = Number(mark);
    if (!(markN > 0)) return;
    const sym = String(symbolHint || '').toUpperCase();
    // Refuse unmarked ticks — never paint chart/scanner mid onto every open leg.
    if (!sym) return;
    const prev = positionsRef.current || [];
    if (!prev.length) return;
    let changed = false;
    const next = prev.map((p) => {
      if (String(p.symbol || '').toUpperCase() !== sym) return p;
      const entry = Number(p.price_open ?? p.entryPrice ?? 0);
      // Hard reject cross-instrument marks (e.g. QNT mid on USUSDT entry).
      if (entry > 0 && Math.abs(markN - entry) / entry > MAX_MARK_REL_MOVE) return p;
      const profit = liveLegProfit(p, markN, sym);
      if (
        Math.abs(profit - Number(p.profit ?? 0)) < 1e-6 &&
        Number(p.price_current) === markN
      ) {
        return p;
      }
      changed = true;
      return { ...p, profit, price_current: markN };
    });
    if (!changed) return;
    positionsRef.current = next;
    setPositions(next);
    const floatSum = liveFloatingTotal(next, markN, sym);
    const acct = accountRef.current;
    if (acct) {
      const patched = { ...acct, profit: floatSum, stale: !!acct.stale };
      accountRef.current = patched;
      setAccount(patched);
    }
  }, []);

  // Instant paint: restore last-known floating + history while REST reconnects.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [acctRaw, dealsRaw] = await Promise.all([
          AsyncStorage.getItem(ACCOUNT_CACHE_KEY),
          AsyncStorage.getItem(DEALS_CACHE_KEY),
        ]);
        if (cancelled) return;
        if (acctRaw && !accountRef.current) {
          const acct = JSON.parse(acctRaw);
          if (acct && typeof acct === 'object') {
            // Never restore sticky floating from disk — positions may already be flat.
            const safe = {
              ...acct,
              profit: 0,
              equity: acct.balance != null ? Number(acct.balance) : acct.equity,
            };
            accountRef.current = safe;
            setAccount(safe);
          }
        }
        if (dealsRaw && !dealsRef.current.length) {
          const deals = JSON.parse(dealsRaw);
          if (Array.isArray(deals) && deals.length) {
            dealsRef.current = deals;
            setBrokerDeals(deals);
          }
        }
      } catch {
        /* ignore cache */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const sessionActive = !!connected;
  const bridgeActive = enabled && !!baseUrl?.trim() && (publicQuotes || sessionActive);
  const quotesActive = bridgeActive;
  const barsActive = bridgeActive && loadBars;

  const applyBars = useCallback((bars) => {
    if (!bars?.length) return false;
    setMarketBundle(buildBundleFromM30Bars(bars));
    const last = bars[bars.length - 1];
    if (last?.c != null) setPrice(roundFuturesMid(last.c));
    setFeedReady(true);
    everReadyRef.current = true;
    setFeedError('');
    return true;
  }, []);

  const loadM30Bars = useCallback(
    async (count, { background = false } = {}) => {
      const b = baseUrl?.trim();
      if (!b || !barsActive) return false;
      if (background && bgLoadRef.current) return false;
      if (background) bgLoadRef.current = true;
      try {
        const sym = symRef.current;
        const result = await fetchBinanceBarsM30(b, sym, count, background ? undefined : STARTUP_TIMEOUT_MS, {
          retries: background ? 2 : STARTUP_RETRIES,
        });
        if (!result.ok || !result.bars.length) {
          if (!background) {
            setFeedError(result.error || 'No M30 bars from Binance');
          }
          return false;
        }
        applyBars(result.bars);
        void writeBarCache(sym, result.bars);
        if (sessionActive) {
          const st = await fetchStatusAccount(b);
          if (st.account) commitAccount(st.account);
        }
        return true;
      } catch (e) {
        if (!background) setFeedError(e instanceof Error ? e.message : String(e));
        return false;
      } finally {
        if (background) bgLoadRef.current = false;
      }
    },
    [baseUrl, barsActive, sessionActive, applyBars],
  );

  useEffect(() => {
    symRef.current = sanitizeFuturesSymbol(symbol, DEFAULT_CHART_SYMBOL);
    setResolvedSymbol(symRef.current);
  }, [symbol]);

  useEffect(() => {
    if (!enabled || !baseUrl?.trim()) {
      if (!enabled) {
        setFeedReady(false);
        everReadyRef.current = false;
        if (!sessionActive) {
          // Keep trade history permanently — never clear prior fills on disconnect.
          setPositions([]);
          positionsRef.current = [];
          setPositionsStale(false);
          emptyPosStreakRef.current = 0;
        }
      }
      return;
    }
    if (!loadBars) {
      let cancelled = false;
      const tickSetters = { setBid, setAsk, setPrice, setSpreadPips, setResolvedSymbol };
      setFeedReady(true);
      everReadyRef.current = true;

      void (async () => {
        let b = rewriteLocalhostBridgeUrl(baseUrl.trim());
        if (b !== baseUrl.trim()) {
          onBridgeUrlResolved?.(b);
        }
        const sym = symRef.current;
        if (pollTicks) {
          const tk = await fetchBinanceTick(b, sym);
          if (!cancelled) applyTickState(tk, tickSetters);
        }
        if (sessionActive) {
          const st = await fetchStatusAccount(b);
          if (!cancelled && st.account) commitAccount(st.account);
        }
        const spec = await fetchBinanceSymbolSpec(b, sym);
        if (!cancelled && spec?.symbol) {
          const clean = sanitizeFuturesSymbol(spec.symbol, sym);
          symRef.current = clean;
          setResolvedSymbol(clean);
          setSymbolSpec(spec);
        }
      })();

      return () => {
        cancelled = true;
      };
    }
    let cancelled = false;
    const tickSetters = { setBid, setAsk, setPrice, setSpreadPips, setResolvedSymbol };

    (async () => {
      let b = rewriteLocalhostBridgeUrl(baseUrl.trim());
      if (b !== baseUrl.trim()) {
        onBridgeUrlResolved?.(b);
      }

      const cachedPromise = readBarCache(symbol);
      const barsPromise = fetchBinanceBarsM30(b, symbol, STARTUP_BARS, STARTUP_TIMEOUT_MS, {
        retries: STARTUP_RETRIES,
      });
      const tickPromise = fetchBinanceTick(b, symbol);

      const cached = await cachedPromise;
      if (!cancelled && cached?.bars?.length >= MIN_CACHE_BARS) {
        applyBars(cached.bars);
      }

      let [barsResult, tk] = await Promise.all([barsPromise, tickPromise]);

      if (!barsResult.ok || !barsResult.bars.length) {
        try {
          const health = await binanceFetch(b, '/health', {}, 2500);
          if (!health.ok) {
            const picked = await pickReachableBinanceBridgeUrl(b, symbol);
            if (picked && picked !== b) {
              b = picked;
              onBridgeUrlResolved?.(picked);
              [barsResult, tk] = await Promise.all([
                fetchBinanceBarsM30(b, symbol, STARTUP_BARS, STARTUP_TIMEOUT_MS, { retries: STARTUP_RETRIES }),
                fetchBinanceTick(b, symbol),
              ]);
            }
          }
        } catch {
          const picked = await pickReachableBinanceBridgeUrl(b, symbol);
          if (picked && picked !== b) {
            b = picked;
            onBridgeUrlResolved?.(picked);
            [barsResult, tk] = await Promise.all([
              fetchBinanceBarsM30(b, symbol, STARTUP_BARS, STARTUP_TIMEOUT_MS, { retries: STARTUP_RETRIES }),
              fetchBinanceTick(b, symbol),
            ]);
          }
        }
      }

      if (cancelled) return;

      applyTickState(tk, tickSetters);

      if (barsResult.ok && barsResult.bars.length) {
        applyBars(barsResult.bars);
        void writeBarCache(symRef.current, barsResult.bars);
      } else if (!cached?.bars?.length) {
        setFeedError(
          formatBinanceNetworkError(barsResult.error || 'No M30 bars — bridge may be offline.', b),
        );
      }

      void (async () => {
        const spec = await fetchBinanceSymbolSpec(b, symbol);
        if (cancelled) return;
        if (spec) {
          setSymbolSpec(spec);
          if (spec?.symbol) {
            const clean = sanitizeFuturesSymbol(spec.symbol, symRef.current);
            symRef.current = clean;
            setResolvedSymbol(clean);
          }
        }
        if (sessionActive) {
          const st = await fetchStatusAccount(b);
          if (!cancelled && st.account) commitAccount(st.account);
        }
        if (!cancelled && barsResult.ok && barsResult.bars.length) {
          void loadM30Bars(FULL_BARS, { background: true });
        }
      })();
    })();

    return () => {
      cancelled = true;
    };
  }, [enabled, loadBars, pollTicks, sessionActive, baseUrl, symbol, applyBars, reloadNonce, onBridgeUrlResolved]);

  const refreshFeed = useCallback(() => {
    setFeedError('');
    bgLoadRef.current = false;
    setReloadNonce((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!sessionActive || !enabled || !baseUrl?.trim()) return undefined;
    const b = baseUrl.trim();
    const sym = symRef.current;
    let cancelled = false;

    const refreshAccount = async () => {
      const st = await fetchStatusAccount(b);
      if (!cancelled) {
        if (st.account) commitAccount(st.account);
        else if (!st.connected && !accountRef.current) commitAccount(null);
      }
    };

    const refreshDeals = async () => {
      const d = await fetchBinanceDeals(b, 100);
      if (!cancelled) commitDeals(d);
    };

    const applyPositionsResult = (result) => {
      if (!result || typeof result !== 'object' || !('positions' in result)) {
        // Legacy callers may still pass a bare array — ignore clearing.
        if (Array.isArray(result)) {
          const filtered = filterTombstonedPositions(result);
          if (filtered.length) {
            positionsRef.current = filtered;
            setPositions(filtered);
            setPositionsStale(false);
            emptyPosStreakRef.current = 0;
          }
        }
        return;
      }
      const next = filterTombstonedPositions(Array.isArray(result.positions) ? result.positions : []);
      const cool = Number(result.restCoolS) || 0;
      setPositionsCoolS(cool);
      // Never claim FLAT while REST is cooling — sticky last-good may be empty payload.
      // But tombstoned ghosts are already filtered — empty after filter is real flat.
      if (cool >= 0.5 && next.length === 0) {
        if (positionsRef.current.length > 0 && !result.positionsCleared) {
          // Keep UI flat if we already optimistically cleared after CLOSE_OK.
          if (emptyPosStreakRef.current >= 2) {
            positionsRef.current = [];
            setPositions([]);
            setPositionsStale(true);
            zeroAccountFloatingIfFlat(0);
            return;
          }
          setPositionsStale(true);
          return;
        }
        positionsRef.current = [];
        setPositions([]);
        setPositionsStale(!!cool);
        emptyPosStreakRef.current = 2;
        zeroAccountFloatingIfFlat(0);
        return;
      }
      if (result.ok && next.length === 0 && !result.stale && cool < 0.5) {
        emptyPosStreakRef.current += 1;
        // Require two consecutive confirmed-empty polls before FLAT (avoids flicker).
        if (emptyPosStreakRef.current >= 2 || positionsRef.current.length === 0) {
          positionsRef.current = [];
          setPositions([]);
          setPositionsStale(false);
          zeroAccountFloatingIfFlat(0);
        } else {
          setPositionsStale(true);
        }
        return;
      }
      if (next.length > 0) {
        emptyPosStreakRef.current = 0;
        positionsRef.current = next;
        setPositions(next);
        setPositionsStale(!!result.stale || cool > 0.5 || result.ok === false);
        return;
      }
      // Error / cool with empty payload — keep last known only if not tombstoned-flat.
      if (positionsRef.current.length > 0) {
        setPositionsStale(true);
        return;
      }
      setPositionsStale(!!result.stale || result.ok === false);
    };

    const refreshPositions = async () => {
      const result = await fetchBinancePositions(b);
      if (!cancelled) applyPositionsResult(result);
    };

    void refreshAccount();
    void refreshDeals();
    void refreshPositions();

    // Active desk: fast position sync. Profile pause: slow REST, keep connection.
    const posMs = pauseFeedUi ? 15000 : 3000;
    const acctMs = pauseFeedUi ? 20000 : 8000;
    const dealsMs = pauseFeedUi ? 45000 : 20000;
    const acctId = setInterval(refreshAccount, acctMs);
    const dealsId = setInterval(refreshDeals, dealsMs);
    const posId = setInterval(refreshPositions, posMs);

    return () => {
      cancelled = true;
      clearInterval(acctId);
      clearInterval(dealsId);
      clearInterval(posId);
    };
  }, [sessionActive, enabled, baseUrl, pauseFeedUi, commitAccount, commitDeals, filterTombstonedPositions, zeroAccountFloatingIfFlat]);

  const refreshBrokerSnapshot = useCallback(async () => {
    if (!sessionActive || !enabled || !baseUrl?.trim()) return;
    const b = baseUrl.trim();
    const [st, d, posResult] = await Promise.all([
      fetchStatusAccount(b),
      fetchBinanceDeals(b, 100),
      fetchBinancePositions(b),
    ]);
    if (st.account) commitAccount(st.account);
    else if (!st.connected && !accountRef.current) commitAccount(null);
    commitDeals(d);
    const next = filterTombstonedPositions(Array.isArray(posResult?.positions) ? posResult.positions : []);
    const cool = Number(posResult?.restCoolS) || 0;
    setPositionsCoolS(cool);
    // Confirmed exchange snapshot (ok, not stale, not cooling) always wins — including empty after close.
    if (posResult?.ok && !posResult?.stale && cool < 0.5) {
      positionsRef.current = next;
      setPositions(next);
      setPositionsStale(false);
      emptyPosStreakRef.current = next.length === 0 ? 2 : 0;
      zeroAccountFloatingIfFlat(next.length);
    } else if (next.length > 0) {
      positionsRef.current = next;
      setPositions(next);
      setPositionsStale(!!posResult?.stale || cool > 0.5 || posResult?.ok === false);
      emptyPosStreakRef.current = 0;
    } else if (positionsRef.current.length > 0 && emptyPosStreakRef.current >= 2) {
      positionsRef.current = [];
      setPositions([]);
      setPositionsStale(true);
      zeroAccountFloatingIfFlat(0);
    } else if (positionsRef.current.length > 0) {
      setPositionsStale(true);
    } else {
      setPositionsStale(!!posResult?.stale || posResult?.ok === false);
    }
  }, [sessionActive, enabled, baseUrl, commitAccount, commitDeals, filterTombstonedPositions, zeroAccountFloatingIfFlat]);

  const applyOptimisticClose = useCallback(({ symbol, positionSide = null, closePair = false, closed = null, dealsHead = null, verifiedFlat = false, positionsSnapshot = null } = {}) => {
    // Paint trade history immediately from close fills (do not wait for /api/logs poll).
    if (Array.isArray(dealsHead) && dealsHead.length) {
      commitDeals({ ok: true, deals: dealsHead, stale: false });
    } else if (Array.isArray(closed) && closed.length) {
      const nowMs = Date.now();
      const rows = closed
        .map((leg) => {
          if (!leg || typeof leg !== 'object') return null;
          const sym = String(leg.symbol || symbol || '').toUpperCase();
          if (!sym) return null;
          const posSide = String(leg.position_side || leg.side || positionSide || '').toUpperCase();
          const exitType = posSide === 'SHORT' || posSide === 'SELL' ? 'BUY' : 'SELL';
          const vol = Number(leg.volume ?? 0);
          const px = Number(leg.fill_price ?? leg.price ?? 0);
          const rpnl = Number(leg.realized_pnl ?? leg.profit ?? 0);
          return {
            ticket: leg.order || `close-${sym}-${nowMs}`,
            order_id: leg.order,
            symbol: sym,
            type: exitType,
            volume: vol,
            price: px,
            quote_qty: vol * px,
            profit: rpnl,
            realized_pnl: rpnl,
            commission: Number(leg.commission ?? 0),
            position_side: posSide,
            time: nowMs,
            is_close: true,
          };
        })
        .filter(Boolean);
      if (rows.length) {
        const merged = mergeBrokerDeals(dealsRef.current || [], rows, { stale: false });
        commitDeals({ ok: true, deals: merged, stale: false });
      }
    }

    if (symbol === '*') {
      markCloseTombstone('*');
      positionsRef.current = [];
      setPositions([]);
      setPositionsStale(false);
      emptyPosStreakRef.current = 2;
      zeroAccountFloatingIfFlat(0);
      return;
    }
    const sym = String(symbol || '').toUpperCase();
    if (!sym) return;
    const flattenSym =
      !!verifiedFlat || !!closePair || String(positionSide || '').toUpperCase() === 'SHORT';
    // Tombstone whenever this symbol leaves the open book (incl. LONG-only flat).
    if (flattenSym) markCloseTombstone(sym);
    else if (Array.isArray(positionsSnapshot)) {
      const stillOpen = positionsSnapshot.some(
        (p) => String(p?.symbol || '').toUpperCase() === sym && Number(p?.volume || 0) > 0,
      );
      if (!stillOpen) markCloseTombstone(sym);
    }

    // Prefer server snapshot when present (authoritative after CLOSE_OK).
    if (Array.isArray(positionsSnapshot)) {
      let next = filterTombstonedPositions(positionsSnapshot);
      if (flattenSym) {
        next = next.filter((p) => String(p.symbol || '').toUpperCase() !== sym);
      }
      positionsRef.current = next;
      setPositions(next);
      setPositionsStale(false);
      emptyPosStreakRef.current = next.length === 0 ? 2 : 0;
      zeroAccountFloatingIfFlat(next.length);
      return;
    }
    const prev = positionsRef.current || [];
    let next;
    if (flattenSym || !positionSide) {
      next = prev.filter((p) => String(p.symbol || '').toUpperCase() !== sym);
    } else {
      const ps = String(positionSide).toUpperCase();
      next = prev.filter((p) => {
        if (String(p.symbol || '').toUpperCase() !== sym) return true;
        const leg = String(p.positionSide || p.leg || (p.type === 'SELL' ? 'SHORT' : 'LONG')).toUpperCase();
        return leg !== ps;
      });
    }
    positionsRef.current = next;
    setPositions(next);
    setPositionsStale(false);
    emptyPosStreakRef.current = next.length === 0 ? 2 : 0;
    zeroAccountFloatingIfFlat(next.length);
  }, [commitDeals, markCloseTombstone, filterTombstonedPositions, zeroAccountFloatingIfFlat]);

  const refreshAfterClose = useCallback(async () => {
    if (!sessionActive || !enabled || !baseUrl?.trim()) return;
    // Don't block UI — one quick snapshot is enough; follow-up is fire-and-forget.
    void refreshBrokerSnapshot();
    setTimeout(() => {
      void refreshBrokerSnapshot();
    }, 220);
  }, [sessionActive, enabled, baseUrl, refreshBrokerSnapshot]);

  useEffect(() => {
    if (!quotesActive || !pollTicks) return undefined;
    let cancelled = false;
    let lastWsAt = 0;
    const tickSetters = { setBid, setAsk, setPrice, setSpreadPips, setResolvedSymbol };
    const WS_STALE_MS = 5000;
    const POLL_HEALTHY_MS = 10000;
    const POLL_STALE_MS = 3000;

    const fallbackPoll = async () => {
      if (cancelled) return;
      const wsFresh = lastWsAt > 0 && Date.now() - lastWsAt < WS_STALE_MS;
      if (wsFresh) return;
      const tk = await fetchBinanceTick(baseUrl, symRef.current);
      if (!cancelled) {
        applyTickState(tk, tickSetters);
        // Binance mark (PnL price) when the bridge streams it; mid only as fallback.
        const mid = Number(tk?.mark) > 0 ? Number(tk.mark) : tk?.bid != null && tk?.ask != null ? (Number(tk.bid) + Number(tk.ask)) / 2 : Number(tk?.price);
        if (mid > 0) applyLiveMarkToPositions(mid, tk?.symbol || symRef.current);
      }
    };

    const stopWs = subscribeBinanceTickStream(
      baseUrl,
      symRef.current,
      (tk) => {
        if (cancelled) return;
        lastWsAt = Date.now();
        // Ticks come many times a second and each one redraws from the app root: once a second is
        // enough on Trade/Risk, and other tabs do not show this price.
        const gap = pauseFeedUiRef.current ? 5000 : 1000;
        if (Date.now() - lastTickUiAtRef.current < gap) return;
        lastTickUiAtRef.current = Date.now();
        applyTickState(tk, tickSetters);
        // Binance mark (PnL price) when the bridge streams it; mid only as fallback.
        const mid = Number(tk?.mark) > 0 ? Number(tk.mark) : tk?.bid != null && tk?.ask != null ? (Number(tk.bid) + Number(tk.ask)) / 2 : Number(tk?.price);
        if (mid > 0) applyLiveMarkToPositions(mid, tk?.symbol || symRef.current);
      },
      {
        onOpen: () => {
          if (!cancelled) lastWsAt = Date.now();
        },
        onError: () => {
          lastWsAt = 0;
          void fallbackPoll();
        },
        onClose: () => {
          lastWsAt = 0;
          void fallbackPoll();
        },
      },
    );

    void fallbackPoll();
    const id = setInterval(() => {
      const stale = !lastWsAt || Date.now() - lastWsAt >= WS_STALE_MS;
      if (stale) void fallbackPoll();
    }, POLL_STALE_MS);
    const slowId = setInterval(fallbackPoll, POLL_HEALTHY_MS);

    return () => {
      cancelled = true;
      stopWs();
      clearInterval(id);
      clearInterval(slowId);
    };
  }, [quotesActive, pollTicks, baseUrl, reloadNonce, applyLiveMarkToPositions]);

  return useMemo(
    () => ({
      price,
      bid,
      ask,
      spreadPips,
      dxy: null,
      us10y: null,
      account,
      marketBundle,
      resolvedSymbol,
      brokerDeals,
      positions,
      positionsStale,
      positionsCoolS,
      feedError,
      feedReady,
      symbolSpec,
      refreshFeed,
      refreshBrokerSnapshot,
      refreshAfterClose,
      applyOptimisticClose,
    }),
    [
      price,
      bid,
      ask,
      spreadPips,
      account,
      marketBundle,
      resolvedSymbol,
      brokerDeals,
      positions,
      positionsStale,
      positionsCoolS,
      feedError,
      feedReady,
      symbolSpec,
      refreshFeed,
      refreshBrokerSnapshot,
      refreshAfterClose,
      applyOptimisticClose,
    ],
  );
}
