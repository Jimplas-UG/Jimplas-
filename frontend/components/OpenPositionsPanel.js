import React, { useCallback, useMemo, useRef, useState } from 'react';
import { ActivityIndicator, Alert, Pressable, StyleSheet, Text, View } from 'react-native';
import { useBilshenzTheme } from '../contexts/ThemeContext';
import { formatFuturesPrice } from '../lib/futuresPrice';
import { displayDealPnl, isCloseDeal } from '../lib/dealPnl';
import { postBinanceClosePosition, postBinanceCloseAllPositions } from '../broker/binanceFuturesApi';
import { formatPairLabel } from '../lib/futuresSymbol';
import { liveFloatingTotal, liveLegProfit, resolveLegMark } from '../lib/liveFloatingPnl';

function fmtPx(n) {
  return formatFuturesPrice(n);
}

function fmtUsd(n) {
  const x = Number(n);
  if (!Number.isFinite(x)) return '—';
  const sign = x >= 0 ? '+' : '-';
  return `${sign}$${Math.abs(x).toFixed(2)}`;
}

function fmtVol(n) {
  const x = Number(n);
  if (!Number.isFinite(x)) return '—';
  if (x >= 1000) return x.toLocaleString(undefined, { maximumFractionDigits: 2 });
  return String(x);
}

function parseCloseError(r) {
  const raw = `${r.error || ''} ${r.bodySnippet || ''}`;
  if (/close_raised|cooling|positions_unavailable|position_query_failed/i.test(raw)) {
    return 'Binance is limiting requests right now. The position is still open with its stop and take-profit on Binance. Try again in a few seconds.';
  }
  if (r.connected === false) {
    return `No answer from the server — check your internet, then check the position before trying again. (${r.bodySnippet || 'network'})`;
  }
  if (r.error) return String(r.error);
  const s = r.bodySnippet || '';
  if (s.includes('less_than_equal') && s.includes('volume')) {
    return 'Close blocked by server — update the app or try again (volume limit).';
  }
  try {
    const j = JSON.parse(s);
    if (Array.isArray(j) && j[0]?.msg) return j[0].msg;
    if (j?.error) return String(j.error);
    if (j?.detail?.error) return String(j.detail.error);
  } catch {
    /* plain text */
  }
  return s || 'Could not close position';
}

function fmtDealTime(ms) {
  const t = Number(ms);
  if (!Number.isFinite(t) || t <= 0) return '—';
  const d = new Date(t);
  return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')} UTC`;
}

export default function OpenPositionsPanel({
  positions = [],
  positionsStale = false,
  positionsCoolS = 0,
  brokerDeals = [],
  livePrice,
  livePriceSymbol,
  bid,
  ask,
  binanceBaseUrl,
  brokerConnected,
  quoteSymbol,
  hideQuote = false,
  onRefresh,
  onRefreshAfterClose,
  onOptimisticClose,
  onCloseMessage,
}) {
  const { colors: C, styles: appStyles } = useBilshenzTheme();
  const [closingKeys, setClosingKeys] = useState(() => new Set());
  const closingKeysRef = useRef(new Set());
  const pairLabel = formatPairLabel(
    quoteSymbol || (positions.length === 1 ? positions[0]?.symbol : null) || 'BTCUSDT',
  );
  // Only overlay a live tick when we know which symbol it belongs to.
  const markSym = String(livePriceSymbol || '').toUpperCase() || null;
  const markPx = Number.isFinite(Number(livePrice)) && Number(livePrice) > 0 ? Number(livePrice) : null;

  const watchDeals = useMemo(() => {
    const rows = Array.isArray(brokerDeals) ? [...brokerDeals] : [];
    return rows.sort((a, b) => (b.time ?? 0) - (a.time ?? 0)).slice(0, 8);
  }, [brokerDeals]);

  const totalFloating = useMemo(
    () => liveFloatingTotal(positions, markSym ? markPx : null, markSym),
    [positions, markPx, markSym],
  );

  const isBusy = useCallback((key) => closingKeys.has(key), [closingKeys]);

  const markBusy = useCallback((key, on) => {
    const next = new Set(closingKeysRef.current);
    if (on) next.add(key);
    else next.delete(key);
    closingKeysRef.current = next;
    setClosingKeys(next);
  }, []);

  const legSide = (pos) =>
    String(pos.positionSide || pos.leg || (pos.type === 'SELL' ? 'SHORT' : 'LONG')).toUpperCase();

  const legLabel = (pos) => {
    const ps = legSide(pos);
    return ps === 'SHORT' ? 'SHORT' : 'LONG';
  };

  const runClose = useCallback(
    async ({ symbol, positionSide, closePair, label }) => {
      if (!brokerConnected || !binanceBaseUrl?.trim()) {
        Alert.alert('Not connected', 'Connect Binance in Profile first.');
        return;
      }
      const key = closePair ? `pair-${symbol}` : `${symbol}-${positionSide}`;
      if (closingKeysRef.current.has(key) || closingKeysRef.current.has('__all__')) return;
      markBusy(key, true);
      const closeOperationId = `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

      // Never optimistic-clear before exchange ACK — premature tombstone hid failures
      // and skipped verifiedFlat tombstones on LONG-only closes.
      onCloseMessage?.(`Closing ${label}…`);

      try {
        const r = await postBinanceClosePosition(binanceBaseUrl, {
          symbol,
          positionSide: closePair ? null : positionSide,
          closePair,
          closeOperationId,
        });
        if (r.ok) {
          onOptimisticClose?.({
            symbol,
            positionSide,
            closePair,
            closed: Array.isArray(r.closed) ? r.closed : [],
            dealsHead: Array.isArray(r.dealsHead) ? r.dealsHead : [],
            verifiedFlat: !!r.verifiedFlat || !!r.positionsCleared,
            positionsSnapshot: Array.isArray(r.positionsSnapshot) ? r.positionsSnapshot : null,
          });
          const closedLegs = Array.isArray(r.closed) ? r.closed : [];
          const closed = closedLegs[0];
          let msg;
          if (r.closePending) {
            msg = `Close pending — verifying ${label} on exchange…`;
          } else if (closePair && closedLegs.length > 1) {
            const pnl = closedLegs.reduce((s, x) => s + Number(x?.realized_pnl ?? x?.profit ?? 0), 0);
            msg = `Closed pair ${symbol}: ${closedLegs.length} legs · P&L ${fmtUsd(pnl)}`;
          } else if (closed) {
            const realized = Number(closed?.realized_pnl ?? closed?.profit ?? 0);
            msg = `Closed ${label} ${fmtVol(closed.volume)} @ ${fmtPx(closed.fill_price)} · P&L ${fmtUsd(realized)}`;
          } else if (r.verifiedFlat) {
            msg = `${label} closed (exchange flat)`;
          } else {
            msg = `${label} closed`;
          }
          if (r.latencyMs != null) msg += ` · ${Math.round(r.latencyMs)}ms`;
          onCloseMessage?.(msg);
          void onRefreshAfterClose?.();
        } else if (r.error === 'close_in_progress') {
          onCloseMessage?.('Close already in progress…');
          void onRefreshAfterClose?.();
        } else {
          void onRefreshAfterClose?.();
          Alert.alert('Close failed', parseCloseError(r));
        }
      } catch (e) {
        void onRefreshAfterClose?.();
        Alert.alert('Close failed', e instanceof Error ? e.message : String(e));
      } finally {
        markBusy(key, false);
      }
    },
    [
      brokerConnected,
      binanceBaseUrl,
      markBusy,
      onRefreshAfterClose,
      onCloseMessage,
      onOptimisticClose,
    ],
  );

  // Frozen manual path (Sep 23–25 normal): confirm before interrupt — never one-tap naked closes.
  const confirmCloseLeg = useCallback(
    (pos) => {
      if (!brokerConnected || !binanceBaseUrl?.trim()) {
        Alert.alert('Not connected', 'Connect Binance in Profile first.');
        return;
      }
      const ps = legSide(pos);
      const profit = Number(pos.profit ?? 0);
      const label = legLabel(pos);
      const shortFlattens = ps === 'SHORT';
      Alert.alert(
        shortFlattens ? 'Close SHORT (full pair)?' : `Close ${label} only?`,
        shortFlattens
          ? `${label} ${fmtVol(pos.volume)} ${pos.symbol}\nEntry ${fmtPx(pos.price_open)} · Floating ${fmtUsd(profit)}\n\nClosing SHORT market-flattens this symbol (short + any recovery longs).`
          : `${label} ${fmtVol(pos.volume)} ${pos.symbol}\nEntry ${fmtPx(pos.price_open)} · Floating ${fmtUsd(profit)}\n\nOther legs on this symbol will stay open — this interrupts the paired cycle.`,
        [
          { text: 'Cancel', style: 'cancel' },
          {
            text: shortFlattens ? 'Close pair via SHORT' : `Close ${label}`,
            style: profit >= 0 ? 'default' : 'destructive',
            onPress: () => void runClose({ symbol: pos.symbol, positionSide: ps, closePair: false, label }),
          },
        ],
      );
    },
    [brokerConnected, binanceBaseUrl, runClose],
  );

  const confirmClosePair = useCallback(
    (symbol, legCount) => {
      if (!brokerConnected || !binanceBaseUrl?.trim()) return;
      Alert.alert(
        'Close full pair?',
        `Market-close all ${legCount} leg(s) on ${symbol} (short + longs).`,
        [
          { text: 'Cancel', style: 'cancel' },
          {
            text: 'Close pair',
            style: 'destructive',
            onPress: () => void runClose({ symbol, closePair: true, label: 'Pair' }),
          },
        ],
      );
    },
    [brokerConnected, binanceBaseUrl, runClose],
  );

  const positionsBySymbol = useMemo(() => {
    const map = new Map();
    for (const p of positions) {
      const sym = p.symbol || '—';
      if (!map.has(sym)) map.set(sym, []);
      map.get(sym).push(p);
    }
    return map;
  }, [positions]);

  const confirmCloseAll = useCallback(() => {
    if (!brokerConnected || !binanceBaseUrl?.trim()) {
      Alert.alert('Not connected', 'Connect Binance in Profile first.');
      return;
    }
    Alert.alert(
      'Close all positions?',
      `This will market-close all ${positions.length} open position(s) on Binance.`,
      [
        { text: 'Cancel', style: 'cancel' },
        {
          text: 'Close all',
          style: 'destructive',
          onPress: () => {
            if (closingKeysRef.current.has('__all__')) return;
            markBusy('__all__', true);
            onCloseMessage?.('Closing all…');
            void (async () => {
              try {
                const r = await postBinanceCloseAllPositions(binanceBaseUrl);
                if (r.ok) {
                  onOptimisticClose?.({
                    closePair: true,
                    symbol: '*',
                    closed: Array.isArray(r.closed) ? r.closed : [],
                    dealsHead: Array.isArray(r.dealsHead) ? r.dealsHead : [],
                    verifiedFlat: true,
                    positionsSnapshot: [],
                  });
                  onCloseMessage?.(`Closed ${r.closed?.length ?? 0} leg(s)`);
                  void onRefreshAfterClose?.();
                } else {
                  void onRefreshAfterClose?.();
                  Alert.alert('Close all failed', parseCloseError(r));
                }
              } catch (e) {
                void onRefreshAfterClose?.();
                Alert.alert('Close all failed', e instanceof Error ? e.message : String(e));
              } finally {
                markBusy('__all__', false);
              }
            })();
          },
        },
      ],
    );
  }, [
    brokerConnected,
    binanceBaseUrl,
    positions.length,
    markBusy,
    onRefreshAfterClose,
    onCloseMessage,
    onOptimisticClose,
  ]);

  return (
    <View style={st.wrap}>
      {!hideQuote ? (
        <View style={[st.panel, { borderColor: C.border, backgroundColor: C.panel }]}>
          <View style={[st.head, { borderBottomColor: C.border }]}>
            <Text style={[st.title, { color: C.text }]}>Futures quote</Text>
            <Text style={[st.badge, { color: C.accentLight }]}>{pairLabel}</Text>
          </View>
          <View style={st.watchRow}>
            <WatchCell label="BID" value={fmtPx(bid)} color={C.red} />
            <WatchCell label="MID" value={fmtPx(livePrice)} color={C.text} large />
            <WatchCell label="ASK" value={fmtPx(ask)} color={C.green} />
          </View>
          <Text style={[st.watchHint, { color: C.dim }]}>
            USDT-M perpetual · updates while Binance is connected
          </Text>
        </View>
      ) : null}

      <View style={[st.panel, { borderColor: C.border, backgroundColor: C.panel, marginTop: hideQuote ? 0 : 10 }]}>
        <View style={[st.head, { borderBottomColor: C.border }]}>
          <Text style={[st.title, { color: C.text }]}>Open positions</Text>
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
            {positions.length > 1 ? (
              <Pressable onPress={confirmCloseAll} disabled={isBusy('__all__')} hitSlop={8}>
                <Text style={{ color: C.red, fontSize: 10, fontWeight: '800' }}>
                  {isBusy('__all__') ? '…' : 'CLOSE ALL'}
                </Text>
              </Pressable>
            ) : null}
            <Text style={[st.badge, { color: positions.length ? C.green : C.dim }]}>
              {positions.length
                ? String(positions.length)
                : positionsStale || positionsCoolS > 0.5
                  ? '…'
                  : 'FLAT'}
            </Text>
          </View>
        </View>
        {positionsStale && positions.length ? (
          <Text style={[st.staleHint, { color: C.amber }]} numberOfLines={1}>
            Showing last known
            {positionsCoolS > 0.5 ? ` · REST cooling ${Math.ceil(positionsCoolS)}s` : ' · refreshing…'}
          </Text>
        ) : null}

        {!brokerConnected ? (
          <Text style={[st.empty, { color: C.dim }]}>Connect Binance in Profile to watch live positions.</Text>
        ) : !positions.length ? (
          <Text style={[st.empty, { color: C.dim }]}>
            {positionsStale || positionsCoolS > 0.5
              ? 'Waiting for position refresh…'
              : 'No open positions — flat on Binance.'}
          </Text>
        ) : (
          <>
            <View style={[st.totalRow, { borderColor: C.border }]}>
              <Text style={[st.totalLbl, { color: C.dim }]}>TOTAL FLOATING</Text>
              <Text style={[st.totalVal, { color: totalFloating >= 0 ? C.green : C.red }]}>
                {fmtUsd(totalFloating)}
              </Text>
            </View>
            {Array.from(positionsBySymbol.entries()).map(([sym, legs]) => (
              <View key={sym}>
                {legs.length > 1 ? (
                  <Pressable
                    onPress={() => confirmClosePair(sym, legs.length)}
                    disabled={isBusy(`pair-${sym}`)}
                    style={[st.pairBar, { borderColor: C.border }]}>
                    <Text style={{ color: C.amber, fontSize: 10, fontWeight: '800' }}>
                      {isBusy(`pair-${sym}`) ? 'Closing pair…' : `CLOSE PAIR · ${sym}`}
                    </Text>
                  </Pressable>
                ) : null}
                {legs.map((p, i) => {
                  const key = `${p.symbol}-${legSide(p)}-${p.price_open}-${i}`;
                  const markForLeg = resolveLegMark(p, markPx, markSym);
                  const profit = liveLegProfit(p, markForLeg, markSym);
                  const entry = Number(p.price_open ?? 0);
                  const sideCol = p.type === 'BUY' ? C.green : C.red;
                  const label = legLabel(p);
                  const dist =
                    markForLeg != null && entry > 0
                      ? formatFuturesPrice(p.type === 'BUY' ? markForLeg - entry : entry - markForLeg)
                      : '—';
                  const busy = isBusy(`${p.symbol}-${legSide(p)}`);
                  return (
                    <View key={key} style={[st.posCard, { borderColor: C.border, backgroundColor: C.panel2 }]}>
                      <View style={st.posTop}>
                        <Text style={[st.posSide, { color: sideCol }]} numberOfLines={1}>
                          {label} · {fmtVol(p.volume)} {p.symbol}
                        </Text>
                        <Text style={[st.posPnl, { color: profit >= 0 ? C.green : C.red }]}>{fmtUsd(profit)}</Text>
                      </View>
                      <View style={st.posMeta}>
                        <Text style={[st.metaTxt, { color: C.dim }]}>Entry {fmtPx(entry)}</Text>
                        <Text style={[st.metaTxt, { color: C.dim }]}>Move {dist}</Text>
                        {Number(p.exchange_leverage ?? p.leverage) > 0 ? (
                          <Text style={[st.metaTxt, { color: C.amber }]}>
                            {Number(p.exchange_leverage ?? p.leverage)}x lev
                          </Text>
                        ) : null}
                        {p.margin_type ? (
                          <Text style={[st.metaTxt, { color: p.margin_type === 'ISOLATED' ? C.green : C.red }]}>
                            {p.margin_type}
                          </Text>
                        ) : null}
                      </View>
                      <Pressable
                        onPress={() => confirmCloseLeg(p)}
                        disabled={busy}
                        style={({ pressed }) => [
                          st.closeBtn,
                          {
                            borderColor: profit >= 0 ? 'rgba(0,230,118,0.45)' : 'rgba(255,61,87,0.45)',
                            backgroundColor: profit >= 0 ? 'rgba(0,230,118,0.12)' : 'rgba(255,61,87,0.12)',
                            opacity: pressed || busy ? 0.75 : 1,
                          },
                        ]}>
                        {busy ? (
                          <ActivityIndicator size="small" color={C.accentLight} />
                        ) : (
                          <Text style={[st.closeTxt, { color: profit >= 0 ? C.green : C.red }]}>
                            CLOSE {label} ONLY
                          </Text>
                        )}
                      </Pressable>
                    </View>
                  );
                })}
              </View>
            ))}
          </>
        )}
      </View>

      <View style={[st.panel, { borderColor: C.border, backgroundColor: C.panel, marginTop: 10 }]}>
        <View style={[st.head, { borderBottomColor: C.border }]}>
          <Text style={[st.title, { color: C.text }]}>Recent fills</Text>
          <Text style={[st.badge, { color: C.teal }]}>Log</Text>
        </View>
        {!watchDeals.length ? (
          <Text style={[st.empty, { color: C.dim }]}>Recent fills appear here after trades execute.</Text>
        ) : (
          watchDeals.map((d, i) => {
            const pl = displayDealPnl(d);
            const isCloseFill = isCloseDeal(d);
            return (
              <View key={`${d.ticket ?? i}-${d.time ?? i}`} style={[st.logRow, { borderBottomColor: C.border }]}>
                <Text style={[st.logTime, { color: C.dim }]}>{fmtDealTime(d.time)}</Text>
                <Text style={[st.logSide, { color: d.type === 'BUY' ? C.green : C.red }]}>
                  {d.type} {fmtVol(d.volume)} {d.symbol ? `· ${d.symbol.replace('USDT', '')}` : ''}
                </Text>
                <Text style={[st.logPl, { color: isCloseFill ? (pl >= 0 ? C.green : C.red) : C.dim }]}>
                  {isCloseFill ? fmtUsd(pl) : `@ ${fmtPx(d.price)}`}
                </Text>
              </View>
            );
          })
        )}
      </View>
    </View>
  );
}

function WatchCell({ label, value, color, large }) {
  return (
    <View style={st.watchCell}>
      <Text style={[st.watchLab, { color }]}>{label}</Text>
      <Text style={[large ? st.watchValLg : st.watchVal, { color }]}>{value}</Text>
    </View>
  );
}

const st = StyleSheet.create({
  wrap: { marginBottom: 10 },
  panel: { borderWidth: 1, borderRadius: 16, overflow: 'hidden' },
  head: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderBottomWidth: 1,
  },
  title: { fontSize: 11, fontWeight: '800', letterSpacing: 0.6 },
  badge: { fontSize: 10, fontWeight: '800', letterSpacing: 0.4 },
  watchRow: { flexDirection: 'row', paddingHorizontal: 8, paddingTop: 12, paddingBottom: 4 },
  watchCell: { flex: 1, alignItems: 'center' },
  watchLab: { fontSize: 9, fontWeight: '700', letterSpacing: 0.5 },
  watchVal: { fontSize: 14, fontWeight: '800', marginTop: 4 },
  watchValLg: { fontSize: 18, fontWeight: '800', marginTop: 2 },
  watchHint: { fontSize: 9, textAlign: 'center', paddingBottom: 10, paddingHorizontal: 12 },
  empty: { fontSize: 11, lineHeight: 16, padding: 14 },
  staleHint: {
    fontSize: 10,
    fontWeight: '600',
    paddingHorizontal: 14,
    paddingTop: 8,
  },
  totalRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    marginHorizontal: 12,
    marginTop: 10,
    paddingBottom: 8,
    borderBottomWidth: 1,
  },
  totalLbl: { fontSize: 9, fontWeight: '700', letterSpacing: 0.4 },
  totalVal: { fontSize: 16, fontWeight: '800' },
  posCard: { marginHorizontal: 12, marginTop: 10, marginBottom: 4, borderWidth: 1, borderRadius: 14, padding: 12 },
  posTop: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  posSide: { flex: 1, minWidth: 0, fontSize: 12, fontWeight: '800' },
  posPnl: { flexShrink: 0, fontSize: 15, fontWeight: '800', textAlign: 'right' },
  posMeta: { flexDirection: 'row', flexWrap: 'wrap', gap: 10, marginTop: 8 },
  metaTxt: { fontSize: 10, fontWeight: '600' },
  closeBtn: {
    marginTop: 12,
    paddingVertical: 12,
    borderRadius: 10,
    borderWidth: 1,
    alignItems: 'center',
    justifyContent: 'center',
    minHeight: 44,
  },
  closeTxt: { fontSize: 11, fontWeight: '800', letterSpacing: 0.5 },
  pairBar: {
    marginHorizontal: 12,
    marginTop: 8,
    paddingVertical: 8,
    borderWidth: 1,
    borderRadius: 8,
    alignItems: 'center',
  },
  logRow: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderBottomWidth: StyleSheet.hairlineWidth,
    gap: 8,
  },
  logTime: { width: 62, fontSize: 9, fontWeight: '600' },
  logSide: { flex: 1, minWidth: 0, fontSize: 10, fontWeight: '700' },
  logPl: { minWidth: 72, fontSize: 11, fontWeight: '800', textAlign: 'right', fontVariant: ['tabular-nums'] },
});
