"""Walk-forward search using ONLY knobs already in ticksim / the live scanner.

Lesson from the three failed families: 24h>=40% / 15m>=12% kept going (family 2, -$763).
Unbounded 24h>=25% was a coin-flip (family 1, +$59 / PF 1.03) because it includes those names.
So the next composition is the same 15m short with a 24h BAND (min AND max) plus live exits
or wide TP/SL, then add settled funding while the short is open.

  python search_from_existing.py

Backtest: complete days < 2026-10-11. Forward: >= 2026-10-11. One slot, $250, 5bps, 3bps.
A config is a candidate only if net > 0 in BOTH halves.
"""
from __future__ import annotations

import datetime as D
import glob
import json
import os

import common
import ticksim as T
from run_three_30d import fetch_funding, kline_symbols

DATA = common.DATA
OUT = os.path.join(DATA, "search_from_existing.json")
CUT = "2026-10-11"
FEE, SLIP, SN = 0.0005, 0.0003, 250.0

# Pre-declared. No fitting after looking at results.
GRID = [
    ("live_control", dict(mode=2, tp=2.5, sl=6.5, gain=5.0, min_24h=-1e9, max_24h=1e9, min_vol=10e6)),
    ("fam1_unbounded", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=1e9, min_vol=15e6)),
    ("band_25_40_tp10sl8", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_35_tp10sl8", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=35.0, min_vol=15e6)),
    ("band_20_40_tp10sl8", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=20.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_40_live_exits", dict(mode=2, tp=2.5, sl=6.5, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_40_tp5sl8", dict(mode=2, tp=5.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_40_tp7sl5", dict(mode=2, tp=7.0, sl=5.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_40_vol25M", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=25e6)),
    ("band_15_30_tp10sl8", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=15.0, max_24h=30.0, min_vol=15e6)),
    ("band_25_40_tp2.5sl8", dict(mode=2, tp=2.5, sl=8.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6)),
    ("band_25_40_hold4h", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=25.0, max_24h=40.0, min_vol=15e6, maxhold=14400)),
    ("band_30_45_tp10sl8", dict(mode=2, tp=10.0, sl=8.0, gain=5.0, min_24h=30.0, max_24h=45.0, min_vol=15e6)),
]


def days_ok():
    jobs = json.load(open(os.path.join(DATA, "tick_jobs.json")))
    return sorted({k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "ok"})


def load_funding():
    days = days_ok()
    t0 = int(D.datetime.strptime(days[0], "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000) - 86_400_000
    t1 = int(D.datetime.strptime(days[-1], "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000) + 86_400_000
    rows = fetch_funding(kline_symbols(), t0, t1)
    by = {}
    for sym, ts, rate in rows:
        by.setdefault(sym, []).append((ts, rate))
    for sym in by:
        by[sym].sort()
    return by


def last_rate(by, sym, t_ms):
    s = by.get(sym) or []
    r = 0.0
    for ts, rate in s:
        if ts > t_ms:
            break
        r = rate
    return r


def funding_collected(by, sym, t_in, t_out):
    s = by.get(sym) or []
    tot = 0.0
    t0, t1 = t_in * 1000, t_out * 1000
    for ts, rate in s:
        if ts <= t0:
            continue
        if ts > t1:
            break
        tot += SN * rate
    return tot


def with_funding(trades, by):
    out = []
    for r in trades:
        extra = funding_collected(by, r[0], r[5], r[6])
        out.append((r[0], r[1], r[2], r[3] + extra, r[4], r[5], r[6]))
    return out


def squeeze_skip(raw, by, max_fund=0.0010):
    kept = [r for r in raw if last_rate(by, r[0], r[5] * 1000) < max_fund]
    return T.one_slot(kept)


def carry_only(raw, by, min_fund=0.0):
    kept = [r for r in raw if last_rate(by, r[0], r[5] * 1000) >= min_fund]
    return T.one_slot(kept)


def split(trades):
    bt = [r for r in trades if r[1] < CUT]
    fw = [r for r in trades if r[1] >= CUT]
    return bt, fw


def row(name, trades):
    bt, fw = split(trades)
    sb, sf, sa = T.stats(bt), T.stats(fw), T.stats(trades)
    both = (sb.get("net", 0) > 0) and (sf.get("net", 0) > 0)
    return {
        "name": name,
        "both_green": both,
        "bt": sb,
        "fw": sf,
        "all": sa,
    }


def show(rec):
    b, f, a = rec["bt"], rec["fw"], rec["all"]
    mark = "BOTH_GREEN" if rec["both_green"] else "fail"
    print(
        f"{rec['name']:28s} {mark:10s}  "
        f"BT {b.get('trades',0):4d} ${b.get('net',0):+8.2f} PF {b.get('profit_factor')}  "
        f"FW {f.get('trades',0):4d} ${f.get('net',0):+8.2f} PF {f.get('profit_factor')}  "
        f"ALL {a.get('trades',0):4d} ${a.get('net',0):+8.2f} PF {a.get('profit_factor')} "
        f"DD ${a.get('max_drawdown',0)} green {a.get('green_days',0)}/{a.get('days',0)}",
        flush=True,
    )


def main():
    days = days_ok()
    files = [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if f[-14:-4] in set(days)]
    print(f"days {days[0]}..{days[-1]} n={len(days)} files={len(files)} cut={CUT}", flush=True)
    cfgs = []
    for _n, p in GRID:
        q = dict(fee=FEE, slip=SLIP, notional=SN, retrace=0.7)
        q.update(p)
        cfgs.append(q)
    print(f"replaying {len(cfgs)} configs ...", flush=True)
    raws = T.replay(files, cfgs)
    print("loading funding ...", flush=True)
    by = load_funding()

    recs = []
    extras = []
    for (name, _p), raw in zip(GRID, raws):
        slot = T.one_slot(raw)
        rec = row(name, slot)
        recs.append(rec)
        show(rec)
        rec_f = row(name + "+funding", with_funding(slot, by))
        extras.append(rec_f)
        show(rec_f)
        rec_sq = row(name + "+skip_fund>=10bp", squeeze_skip(raw, by, 0.0010))
        extras.append(rec_sq)
        show(rec_sq)
        rec_c = row(name + "+require_funding>=0", carry_only(raw, by, 0.0))
        extras.append(rec_c)
        show(rec_c)

    all_recs = recs + extras
    winners = [r for r in all_recs if r["both_green"]]
    print("\n=== BOTH HALVES GREEN ===", flush=True)
    if not winners:
        print("NONE", flush=True)
    else:
        winners.sort(key=lambda r: r["fw"].get("net", 0) + r["bt"].get("net", 0), reverse=True)
        for r in winners:
            show(r)
    payload = {"cut": CUT, "days": [days[0], days[-1]], "grid": recs, "overlays": extras, "winners": winners}
    json.dump(payload, open(OUT, "w"), indent=1, default=str)
    print("WROTE", OUT, flush=True)


if __name__ == "__main__":
    main()
