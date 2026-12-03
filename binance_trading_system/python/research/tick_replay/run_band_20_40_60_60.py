"""Exact live band_20_40 on 1-second ticks: 60d backtest + 60d forward.

Window via TICK_START / TICK_END (default 2026-07-28 .. 2026-11-25 exclusive).
Cut 2026-09-26: BT [start, cut), FW [cut, end). Same desk as live:
  15m >=5% + 0.7% retrace, 24h in [20, 40], vol >= $15M, TP 10 / SL 8,
  $250 short, one slot, taker 5 bps, next-tick + 3 bps. Hedges off.

  python run_band_20_40_60_60.py
"""
from __future__ import annotations

import glob
import json
import os

os.environ.setdefault("TICK_START", "2026-07-28")
os.environ.setdefault("TICK_END", "2026-11-25")

import common
import ticksim as T

CUT = os.environ.get("TICK_CUT", "2026-09-26")
CFG = dict(
    mode=2, tp=10.0, sl=8.0, gain=5.0, retrace=0.7, frac=0.45,
    min_24h=20.0, max_24h=40.0, min_vol=15e6,
    fee=0.0005, slip=0.0003, notional=250.0,
)
OUT = os.path.join(common.DATA, "band_20_40_60_60.json")


def days_with_ticks():
    jobs_path = os.path.join(common.DATA, "tick_jobs.json")
    if not os.path.isfile(jobs_path):
        files = glob.glob(os.path.join(common.TICKS, "*.npz"))
        return sorted({os.path.basename(f)[-14:-4] for f in files})
    jobs = json.load(open(jobs_path))
    return sorted({k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "ok"})


def daily(trades):
    d = {}
    for r in trades:
        d[r[1]] = round(d.get(r[1], 0.0) + r[3], 2)
    return d


def show(label, days_span, trades, archive_days):
    s = T.stats(trades)
    dd = daily(trades)
    print(f"\n===== {label} {days_span[0]} .. {days_span[-1]}  calendar_days={len(days_span)} =====")
    print(
        f"trades {s.get('trades',0)}  net ${s.get('net',0):+.2f}  win {s.get('win_pct')}%  "
        f"PF {s.get('profit_factor')}  avg ${s.get('avg',0):+.3f}  "
        f"worst_trade ${s.get('worst_trade')}  maxDD ${s.get('max_drawdown')}  "
        f"green_days {s.get('green_days')}/{s.get('days')}  "
        f"best_day ${s.get('best_day')}  worst_day ${s.get('worst_day')}  "
        f"avg_hold_min {s.get('avg_hold_min')}  by {s.get('by_reason')}"
    )
    print("DAILY")
    cum = 0.0
    for day in days_span:
        p = dd.get(day)
        if p is None:
            tag = "no archive" if day not in archive_days else "no fill"
            print(f"  {day}  ({tag})")
            continue
        cum = round(cum + p, 2)
        print(f"  {day}  {p:+8.2f}  cum {cum:+8.2f}")
    print("TRADES")
    for r in sorted(trades, key=lambda x: x[5]):
        hold = (r[6] - r[5]) / 60.0
        print(f"  {r[1]} {r[0]:16s} {r[2]:18s} ${r[3]:+8.2f}  hold_min {hold:.1f}")
    return s, dd


def main():
    cal = common.days()
    archive = set(days_with_ticks())
    bt_days = [d for d in cal if d < CUT]
    fw_days = [d for d in cal if d >= CUT]
    files = [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if f[-14:-4] in set(cal)]
    print("RULES band_20_40  15m>=5% retrace=0.7  24h [20,40] vol>=15e6 TP10 SL8")
    print("DESK $100 partition  one slot  notional $250  fee 5bps  slip 3bps  hedges OFF")
    print(f"ARCHIVE {cal[0]} .. {cal[-1]}  calendar_days={len(cal)}  days_with_ticks={len(archive)}  tick_files={len(files)}")
    print(f"SPLIT cut={CUT}  BT_calendar={len(bt_days)}  FW_calendar={len(fw_days)}")
    print("replaying ...", flush=True)
    raw = T.replay(files, [CFG])[0]
    slot = T.one_slot(raw)
    bt = [r for r in slot if r[1] < CUT]
    fw = [r for r in slot if r[1] >= CUT]
    sb, db = show("BACKTEST", bt_days, bt, archive)
    sf, df = show("FORWARD", fw_days, fw, archive)
    sa, da = show("ALL", cal, slot, archive)
    payload = {
        "rules": CFG,
        "cut": CUT,
        "start": common.START,
        "end": common.END,
        "calendar": cal,
        "archive_days": sorted(archive),
        "bt_days": bt_days,
        "fw_days": fw_days,
        "bt": sb,
        "fw": sf,
        "all": sa,
        "daily_bt": db,
        "daily_fw": df,
        "daily_all": da,
        "n_trades": {"bt": len(bt), "fw": len(fw), "all": len(slot)},
    }
    json.dump(payload, open(OUT, "w"), indent=1, default=str)
    print("WROTE", OUT, flush=True)


if __name__ == "__main__":
    main()
