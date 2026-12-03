"""Raw P&L table for the live band_20_40 logic (commit 582397e) on 1-second real prices.

  python raw_report.py                       # Sep 11 - Nov 9 data (data/)
  TICK_START=2026-11-10 TICK_END=2026-11-25 TICK_DATA=data_nov python raw_report.py   # unseen days

Live rules: 15m >= 5% + 0.7% retrace, 24h change 20-40%, 24h volume >= $15M, short $250 at 5x,
take-profit 10%, stop 8%, no hedges, one position at a time, 5 min cool-off (20 min after a stop).
Costs: taker 0.05% per side + 3 bps slippage per fill, filled at the tick after the trigger. No funding.
"""
import glob, json, os, sys
import numpy as np
import common, ticksim as T

LIVE = dict(mode=2, tp=10.0, sl=8.0, gain=5.0, retrace=0.7, frac=0.45, min_24h=20.0, max_24h=40.0,
            min_vol=15e6, fee=0.0005, slip=0.0003, notional=250.0, stop_cooldown=1200)
CONFIGS = [("band_20_40, 24h % per tick", dict(LIVE)),
           ("band_20_40, 24h % refreshed every 180 s (as live)", dict(LIVE, stale_24h=180))]


def table(trades):
    if not trades:
        return dict(trades=0)
    tr = sorted(trades, key=lambda r: r[6])
    p = np.array([r[3] for r in tr])
    w, l = p[p > 0], p[p <= 0]
    eq = np.concatenate([[0.0], np.cumsum(p)])
    days = {}
    for r in tr:
        days[r[1]] = days.get(r[1], 0.0) + r[3]
    by = {}
    for r in tr:
        b = by.setdefault(r[2], [0, 0.0]); b[0] += 1; b[1] += r[3]
    return dict(trades=len(p), gross_profit=round(float(w.sum()), 2), gross_loss=round(float(l.sum()), 2),
                net=round(float(p.sum()), 2), wins=int(len(w)), losses=int(len(l)),
                win_pct=round(100 * len(w) / len(p), 1),
                profit_factor=round(float(w.sum() / -l.sum()), 2) if l.sum() < 0 else None,
                avg_trade=round(float(p.mean()), 2), avg_win=round(float(w.mean()), 2) if len(w) else 0.0,
                avg_loss=round(float(l.mean()), 2) if len(l) else 0.0,
                best_trade=round(float(p.max()), 2), worst_trade=round(float(p.min()), 2),
                max_drawdown=round(float((np.maximum.accumulate(eq) - eq).max()), 2),
                days_traded=len(days), green_days=sum(v > 0 for v in days.values()),
                red_days=sum(v <= 0 for v in days.values()),
                worst_day=round(min(days.values()), 2), best_day=round(max(days.values()), 2),
                by_exit={k: [v[0], round(v[1], 2)] for k, v in sorted(by.items())},
                daily={k: round(v, 2) for k, v in sorted(days.items())})


def main():
    jobs = json.load(open(os.path.join(common.DATA, "tick_jobs.json")))
    bad = {k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "fail"}
    days = sorted({k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "ok"} - bad)
    files = [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if f[-14:-4] in set(days)]
    windows = [w for w in (s.split(":") for s in sys.argv[1:])] or [("ALL", days[0], days[-1])]
    outs = T.replay(files, [c[1] for c in CONFIGS])
    res = {}
    for (name, _), rows in zip(CONFIGS, outs):
        for lab, a, b in windows:
            res[(name, lab)] = table(T.one_slot([r for r in rows if a <= r[1] <= b]))
    print(json.dumps({f"{k[0]} | {k[1]}": v for k, v in res.items()}))


if __name__ == "__main__":
    main()
