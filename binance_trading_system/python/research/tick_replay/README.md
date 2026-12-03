# Tick replay — the backtest to trust for short_first_v1

Research only. Nothing here is imported by the bot.

## Why the 1m backtests cannot be trusted

`run_short_first_backtest.py`, `sim/replay_history.py` and `research/full_market_replay.py` replay 1m bars.
A 1m bar does not say when its high printed, so those replays short 0.7% under the bar's *final* high.
Live, the scanner gets a price every second (`!miniTicker@arr`) and shorts the first 0.7% dip inside the
pump minute — earlier, lower, and more often into a pump that is still running.

Same window, same $100 partition, one position at a time, taker 0.05%:

| Sep 11 – Nov 9 2026 | 1m bars | 1-second ticks |
|---|---|---|
| Ladder, hard hedged SHORT_TP (before `5f0db6b`) | +$1,692.45 | **−$1,342.23** |
| Ladder, deferred hedged SHORT_TP (`5f0db6b`, live) | +$771.07 | **−$1,124.95** |

## Result at 1-second resolution

59 days (Oct 28 is missing from Binance's public archive), 2,145 symbol-days, 9,970 live-rule signals.
Backtest = Sep 11 – Oct 10, forward = Oct 11 – Nov 9. Fills at the next tick + 3 bps, funding excluded.

| Rules | Backtest | Forward | 60d | PF | Green days |
|---|---|---|---|---|---|
| Ladder, hard hedged SHORT_TP | −$741.11 | −$601.12 | −$1,342.23 | 0.80 | 20 / 59 |
| Ladder, deferred hedged SHORT_TP (live) | −$746.66 | −$378.29 | −$1,124.95 | 0.74 | 11 / 59 |
| Live + 24h volume ≥ $25M | −$644.70 | −$252.11 | −$896.80 | 0.80 | 23 / 59 |
| Plain short TP 1% / SL 3% | −$1,031.18 | −$1,072.86 | −$2,104.04 | 0.82 | 14 / 59 |
| Plain short TP 2.5% / SL 3% | −$510.48 | −$569.29 | −$1,079.78 | 0.89 | 25 / 59 |
| Plain short TP 2.5% / SL 6.5% (ladder without hedges) | −$338.19 | −$290.72 | −$628.90 | 0.91 | 24 / 59 |
| Plain short, 15m gain ≥ 12%, TP 7% / SL 5% | −$256.55 | −$694.15 | −$950.70 | 0.83 | 20 / 58 |
| Plain short, 24h change ≥ 40%, TP 10% / SL 8% | +$546.26 | −$40.35 | +$505.91 | 1.09 | 33 / 58 |
| Plain short, 24h change ≥ 25%, TP 10% / SL 8% | +$268.14 | +$52.18 | +$320.32 | 1.08 | 32 / 57 |

Reading it:

- Both ladder versions lose in both halves. With the deferral, 170 episodes ended with the 10x long
  liquidated (−$4,008.70); without it, 1,195 SHORT_TP exits netted −$1,241.89 because the hedged ones
  close net red.
- The entry has no edge. Over all 9,970 signals a short with TP 2.5% / SL 5% averages −0.24% of notional
  per trade in the backtest month and −0.38% in the forward month, after 0.16% round-trip cost.
- Requiring the coin to be up 25–40% on the day brings the short to about break-even. It is not a
  result: the best backtest pick of a 12-cell grid (24h ≥ 40%, 24h stop cool-off, PF 1.32) made
  −$152.39 (PF 0.89) forward.

No setting tested is profitable in both halves by a margin that survives a different month.

## Were the September winning days real?

The desk calendar showed Sep 23–29 2026 at +$279.63 (+5.51, +61.81, +76.01, −11.49, 0, +147.79, 0).
That account was on **testnet** (`BINANCE_TESTNET=1`, `BINANCE_FORCE_TESTNET=1`). The strategy knobs then
were the same as today; `september_check.py` replays both the code that ran (commit `2948cfe`) and the
exact shorts the testnet bot opened, on real prices:

| Sep 23–29 | P&L |
|---|---|
| Testnet calendar | +$279.63 |
| Same 73 testnet trades, real prices, Sep exit rules | −$12.43 |
| Sep code (`2948cfe`) run on real prices | −$237.56 (1 green day of 7) |
| Sep code over all 59 days | −$3,035.83 (vs −$1,124.95 for today's code) |

The testnet entries were real pumps (69 of 79 met the ≥5% rule on mainnet); what differed was how the
testnet filled and closed them (39 of 81 Sep 23–25 pair closes were `SHORT_GONE_EXCHANGE`, positions the
testnet closed itself). The September profit does not carry over to the real market, and restoring the
September code makes the real-market result worse.

Trade-level check (Sep 23 NILUSDT, entry 22:27:02): the real price hit +6.69% at +334s, where the 6.5%
stop should have closed it. Testnet logged 1,672 INVALIDATION retries on Sep 23–25 (closes blocked by
Binance 418 bans); the price kept rising, the $800 of longs outgrew the $250 short, and SMART_EXIT booked
+$12.44 at +353s. Real prices with a working stop: −$4.53. Part of the September profit was stops that
failed to execute. Making that a rule (stop only while the short is unhedged) gives −$1,001.70 over 59
days with today's code and −$2,597.19 with the September code — it does not reproduce the streak.

## Fixes tried after the leak diagnosis (Nov 23 2026)

- **Hedge stop** (close the pair before the 10x long is liquidated; 9 variants: back at short entry,
  longs 3–7% under entry, pair loss $10–$20). Every variant lost more than today's code over 59 days
  (−$1,107.04 to −$2,210.49 vs −$1,124.95). It cuts each liquidation from about −$23 to −$11, but frees
  the one-position slot sooner, so the bot takes up to 2.5x more no-edge entries.
- **Long the same signal** (momentum continuation; 24 pre-declared configs: 24h-change cap none/20%/10%,
  TP/SL 5/3, 8/4, 10/5, 10/10, with and without a 4h time stop). Best backtest pick: TP 8 / SL 4,
  +$113.06 backtest, **−$403.76** forward. The forward-positive configs were the backtest's worst.

Conclusion: the 15m-pump signal has no edge in either direction after taker costs. Exit, hedge and
filter changes only move the loss around.

## Reproduce

```
pip install numpy numba
python fetch_klines.py      # ~0.8 GB, 1m klines for every USDT perpetual
python fetch_ticks.py       # ~19 GB download, kept as ~0.7 GB of 1-second series
python report.py --all
python september_check.py
```

Window and data folder: `TICK_START`, `TICK_END`, `TICK_DATA` (see `common.py`). `data/` is git-ignored.

Any future rule change should pass here, on a forward month it was not tuned on, before it is trusted.

## Current live logic over 120 days (re-run Dec 3 2026)

band_20_40 (commit `582397e`): 15m ≥5% + 0.7% retrace, 24h change 20–40%, volume ≥ $15M, TP 10 / SL 8,
hedges off, one slot. Jul 28 – Nov 24 2026, all 120 days, `run_band_20_40_60_60.py` / `raw_report.py`.

| 24h % feed | Jul 28–Aug 26 | Aug 27–Sep 25 | Sep 26–Oct 25 | Oct 26–Nov 24 | 120 days | PF | Max DD |
|---|---|---|---|---|---|---|---|
| Every tick | +$76.64 | +$122.83 | +$296.99 | +$96.86 | **+$593.32** (495 trades) | 1.11 | $395.33 |
| Every 180 s (as the live bot reads it) | +$4.89 | +$320.62 | −$22.25 | −$144.50 | **+$158.75** (518 trades) | 1.03 | $500.35 |

Two filters found on Sep 26 – Nov 24 (no re-short for 24h after a stop; skip entries when BTC's
trailing 24h range > 3.5%) were tested on Jul 28 – Sep 25 and did not hold up. Neither is in the bot.
