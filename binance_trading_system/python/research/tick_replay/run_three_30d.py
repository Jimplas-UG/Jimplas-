"""30-day 1-second replay of the three candidate families. Research only.

Window: last 30 complete days in the tick archive (2026-10-10 .. 2026-11-09, Oct 28 missing).
Desk: $100 partition, one slot, short $250 notional, taker 5 bps, fill next tick + 3 bps.

  python run_three_30d.py

Family 1 — rare wide trend (fade a stretched 24h pump, wide TP/SL)
  live 15m ≥5% + 0.7% retrace, 24h change ≥ +25%, 24h quote vol ≥ $15M, TP 10% / SL 8%

Family 2 — mostly flat (stacked bars; skip the daily junk)
  15m ≥12% + 0.7% retrace, 24h change ≥ +40%, 24h quote vol ≥ $25M, TP 10% / SL 8%, 24h time stop

Family 3 — funding persistence (not a 15m fade)
  previous 8h funding ≥ +0.10%, short 10 minutes before the next settlement, collect that
  settlement (short receives when rate > 0), exit 2 minutes after or SL 8%
"""
from __future__ import annotations

import datetime as D
import glob
import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

import common
import fetch_ticks
import ticksim as T

HERE = common.HERE
DATA = common.DATA
OUT = os.path.join(DATA, "three_30d.json")
FUND_CACHE = os.path.join(DATA, "funding_rates.json")

FEE = 0.0005
SLIP = 0.0003
NOTIONAL = 250.0
FUND_MIN = 0.0010  # 0.10% per 8h
ENTER_BEFORE = 600
EXIT_AFTER = 120
FUND_SL = 8.0


def complete_days():
    jobs = json.load(open(os.path.join(DATA, "tick_jobs.json")))
    have = {k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "ok"}
    return sorted(have)


def window_days():
    days = complete_days()
    return days[-30:]


def tick_files(days):
    want = set(days)
    return [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if f[-14:-4] in want]


def fmt(s):
    return (
        f"trades {s.get('trades', 0):4d}  net ${s.get('net' ,0):+9.2f}  "
        f"win {s.get('win_pct', 0)}%  PF {s.get('profit_factor')}  "
        f"avg ${s.get('avg', 0):+.2f}  maxDD ${s.get('max_drawdown', 0)}  "
        f"green_days {s.get('green_days', 0)}/{s.get('days', 0)}  "
        f"best ${s.get('best_day', 0)}  worst ${s.get('worst_day', 0)}  "
        f"hold_min {s.get('avg_hold_min', 0)}  "
        f"by {s.get('by_reason', {})}"
    )


def kline_symbols():
    return [os.path.basename(f)[:-4] for f in sorted(glob.glob(os.path.join(common.KL, "*.npz")))]


def fetch_funding(syms, t0_ms, t1_ms):
    if os.path.exists(FUND_CACHE):
        raw = json.load(open(FUND_CACHE, encoding="utf-8"))
        if raw.get("t0") == t0_ms and raw.get("t1") == t1_ms and len(raw.get("rows") or []) > 100:
            print(f"funding cache {len(raw['rows'])} rows", flush=True)
            return raw["rows"]

    def one(sym):
        url = (
            "https://fapi.binance.com/fapi/v1/fundingRate"
            f"?symbol={sym}&startTime={t0_ms}&endTime={t1_ms}&limit=1000"
        )
        for _ in range(4):
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    rows = json.loads(r.read())
                out = []
                for x in rows:
                    out.append((sym, int(x["fundingTime"]), float(x["fundingRate"])))
                return out
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(1.5)
                    continue
                if e.code in (400, 404):
                    return []
                time.sleep(0.4)
            except Exception:
                time.sleep(0.4)
        return []

    rows = []
    n = 0
    with ThreadPoolExecutor(12) as ex:
        futs = {ex.submit(one, s): s for s in syms}
        for fut in as_completed(futs):
            n += 1
            part = fut.result() or []
            rows.extend(part)
            if n % 80 == 0:
                print(f"funding {n}/{len(syms)} rows={len(rows)}", flush=True)
    rows.sort(key=lambda r: (r[1], r[0]))
    json.dump({"t0" : t0_ms, "t1": t1_ms, "rows": rows}, open(FUND_CACHE, "w"))
    print(f"funding fetched {len(rows)} from {len(syms)} symbols", flush=True)
    return rows


def _ensure_ticks(sym, day):
    path = os.path.join(common.TICKS, f"{sym}_{day}.npz")
    if os.path.exists(path):
        return path
    r = fetch_ticks.one((sym, day))
    if r == "ok" and os.path.exists(path):
        return path
    return None


def funding_trades(rows, day0, day1):
    """Lookahead-free: previous 8h rate is the signal for the next settlement."""
    by = {}
    for sym, ts, rate in rows:
        by.setdefault(sym, []).append((ts, rate))
    t0 = int(D.datetime.strptime(day0, "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000)
    t1 = int(D.datetime.strptime(day1, "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000) + 86_400_000
    cands = []
    missing = 0
    for sym, series in by.items():
        series = sorted(series)
        for i in range(1, len(series)):
            prev_t, prev_r = series[i - 1]
            t, rate = series[i]
            if t < t0 or t >= t1:
                continue
            if prev_r < FUND_MIN:
                continue
            enter_ms = t - ENTER_BEFORE * 1000
            enter_day = D.datetime.fromtimestamp(enter_ms / 1000, D.timezone.utc).strftime("%Y-%m-%d")
            path = _ensure_ticks(sym, enter_day)
            if path is None:
                missing += 1
                continue
            cands.append((enter_ms, t, sym, path, prev_r, rate))
    cands.sort()
    print(f"funding candidates {len(cands)} (signal prev>={FUND_MIN*100:.2f}%) missing_ticks {missing}", flush=True)

    series_cache = {}
    trades = []
    busy_until = -1
    for enter_ms, fund_ms, sym, path, prev_r, rate in cands:
        enter_s = enter_ms // 1000
        if enter_s <= busy_until:
            continue
        if path not in series_cache:
            s = T._series(path)
            series_cache[path] = s
            if len(series_cache) > 40:
                # drop oldest
                series_cache.pop(next(iter(series_cache)))
        s = series_cache.get(path)
        if s is None:
            continue
        ts, px, _lo = s
        day = os.path.basename(path)[:-4].rsplit("_", 1)[1]
        base = int(D.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp())
        rel = enter_s - base
        j = int(np.searchsorted(ts, rel))
        if j >= len(ts) - 3:
            continue
        # fill next tick + slip (same as live replay)
        j += 1
        ent = px[j] * (1 - SLIP)
        t_in = base + int(ts[j])
        qty = NOTIONAL / ent
        fees = NOTIONAL * FEE
        sl = ent * (1 + FUND_SL / 100.0)
        exit_rel = (fund_ms // 1000 + EXIT_AFTER) - base
        why = "DAY_END_MARK"
        collected = 0.0
        i = j + 1
        t_out = t_in
        x = px[min(i, len(px) - 1)]
        while i < len(ts) - 1:
            p = px[i]
            t_abs = base + int(ts[i])
            if p >= sl:
                x = px[i + 1] * (1 + SLIP)
                why = "INVALIDATION/STOP"
                t_out = base + int(ts[i + 1])
                break
            if t_abs >= fund_ms // 1000 and collected == 0.0:
                collected = NOTIONAL * rate  # short receives positive funding
            if ts[i] >= exit_rel:
                x = px[i + 1] * (1 + SLIP)
                why = "TIME"
                t_out = base + int(ts[i + 1])
                break
            i += 1
        else:
            x = px[-1] * (1 + SLIP)
            t_out = base + int(ts[-1])
        fees += x * qty * FEE
        pnl = (ent - x) * qty - fees + collected
        day_in = D.datetime.fromtimestamp(t_in, D.timezone.utc).strftime("%Y-%m-%d")
        trades.append((sym, day_in, why, float(pnl), False, t_in, t_out, prev_r, rate, collected))
        busy_until = t_out
    return trades


def main():
    days = window_days()
    files = tick_files(days)
    print(f"WINDOW {days[0]} .. {days[-1]}  complete_days={len(days)}  tick_files={len(files)}", flush=True)

    cfgs = [
        dict(mode=2, tp=10.0, sl=8.0, gain=5.0, retrace=0.7, min_24h=25.0, min_vol=15e6,
             fee=FEE, slip=SLIP, notional=NOTIONAL),
        dict(mode=2, tp=10.0, sl=8.0, gain=12.0, retrace=0.7, min_24h=40.0, min_vol=25e6,
             maxhold=86400, fee=FEE, slip=SLIP, notional=NOTIONAL),
    ]
    names = [
        "1 rare_wide_trend  15m>=5% 24h>=25% vol>=15M TP10/SL8",
        "2 mostly_flat      15m>=12% 24h>=40% vol>=25M TP10/SL8 hold<=24h",
    ]
    print("replaying families 1 and 2 on 1s ticks ...", flush=True)
    outs = T.replay(files, cfgs)
    slot = [T.one_slot(o) for o in outs]
    results = {}
    for name, rows in zip(names, slot):
        s = T.stats(rows)
        results[name] = s
        print(f"\n{name}\n  {fmt(s)}", flush=True)
        rows_s = sorted(rows, key=lambda r: r[5])
        for r in rows_s[:12]:
            print(f"    {r[1]} {r[0]:16s} {r[2]:18s} ${r[3]:+8.2f}", flush=True)
        if len(rows_s) > 12:
            print(f"    ... {len(rows_s) - 12} more", flush=True)

    # control: current live short-only on the same 30d (not one of the 3; comparison only)
    print("\nreplaying LIVE short-only control on same 30d ...", flush=True)
    live = T.replay(files, [dict(mode=2, tp=2.5, sl=6.5, gain=5.0, retrace=0.7, min_vol=10e6,
                                 fee=FEE, slip=SLIP, notional=NOTIONAL)])[0]
    live_s = T.stats(T.one_slot(live))
    results["0 live_short_only  15m>=5% TP2.5/SL6.5 vol>=10M (control)"] = live_s
    print(f"CONTROL live_short_only\n  {fmt(live_s)}", flush=True)

    t0 = int(D.datetime.strptime(days[0], "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000) - 86_400_000
    t1 = int(D.datetime.strptime(days[-1], "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000) + 86_400_000
    print("\nfetching funding rates ...", flush=True)
    fund_rows = fetch_funding(kline_symbols(), t0, t1)
    ftrades = funding_trades(fund_rows, days[0], days[-1])
    # stats() expects 7-tuple; strip extras
    f7 = [(a, b, c, d, e, f, g) for a, b, c, d, e, f, g, *_ in ftrades]
    fs = T.stats(f7)
    name3 = f"3 funding_persist  prev>=0.10% enter-10m collect 8h SL8% notional ${NOTIONAL:.0f}"
    results[name3] = fs
    print(f"\n{name3}\n  {fmt(fs)}", flush=True)
    fund_collected = sum(r[9] for r in ftrades)
    price_net = fs.get("net", 0.0) - fund_collected
    print(f"  funding_collected ${fund_collected:+.2f}  price_pnl_after_fees ${price_net:+.2f}", flush=True)
    for r in ftrades[:12]:
        print(f"    {r[1]} {r[0]:16s} {r[2]:18s} ${r[3]:+8.2f} prev={r[7]*100:.3f}% got={r[8]*100:.3f}% fund${r[9]:+.2f}",
              flush=True)
    if len(ftrades) > 12:
        print(f"    ... {len(ftrades) - 12} more", flush=True)

    payload = {
        "window": [days[0], days[-1]],
        "complete_days": days,
        "tick_files": len(files),
        "desk": {"partition_usd": 100, "notional": NOTIONAL, "fee": FEE, "slip": SLIP, "one_slot": True},
        "results": results,
    }
    json.dump(payload, open(OUT, "w"), indent=1, default=str)
    print(f"\nWROTE {OUT}", flush=True)


if __name__ == "__main__":
    main()
