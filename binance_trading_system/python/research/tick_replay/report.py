"""Step 3 - backtest (first half of the window) and forward test (second half) at 1-second resolution.

  python report.py            # the two ladder versions
  python report.py --all      # plus the variants that were tried and rejected

Only days whose every hot symbol downloaded are replayed. Results go to data/tick_report.json.
"""
import datetime as D, glob, json, os, sys

import common
import ticksim as T

CONFIGS = [
    ("ladder, hard hedged SHORT_TP (before 5f0db6b)", dict(mode=0)),
    ("ladder, deferred hedged SHORT_TP (5f0db6b, live)", dict(mode=1)),
]
REJECTED = [
    ("live + 24h volume >= $25M", dict(mode=1, min_vol=25e6)),
    ("plain short TP 1% / SL 3%", dict(mode=2, tp=1.0, sl=3.0)),
    ("plain short TP 2.5% / SL 3%", dict(mode=2, tp=2.5, sl=3.0)),
    ("plain short TP 2.5% / SL 6.5% (ladder without hedges)", dict(mode=2, tp=2.5, sl=6.5)),
    ("plain short, 15m gain >= 12%, TP 7% / SL 5%", dict(mode=2, tp=7.0, sl=5.0, gain=12.0)),
    ("plain short, 24h change >= 40%, TP 10% / SL 8%", dict(mode=2, tp=10.0, sl=8.0, min_24h=40.0, min_vol=15e6)),
    ("plain short, 24h change >= 25%, TP 10% / SL 8%", dict(mode=2, tp=10.0, sl=8.0, min_24h=25.0, min_vol=15e6)),
]


def complete_days():
    jobs = json.load(open(os.path.join(common.DATA, "tick_jobs.json")))
    bad = {k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "fail"}
    have = {k.rsplit("_", 1)[1] for k, v in jobs.items() if v == "ok"}
    return sorted(have - bad)


def main():
    cfgs = CONFIGS + (REJECTED if "--all" in sys.argv else [])
    days = complete_days()
    files = [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if f[-14:-4] in set(days)]
    half = (D.datetime.strptime(common.END, "%Y-%m-%d") - D.datetime.strptime(common.START, "%Y-%m-%d")) / 2
    cut = (D.datetime.strptime(common.START, "%Y-%m-%d") + half).strftime("%Y-%m-%d")
    print(f"{len(days)} complete days, {len(files)} symbol-days; backtest < {cut} <= forward", flush=True)
    outs = T.replay(files, [c[1] for c in cfgs])
    report = {"days": days, "forward_from": cut, "results": {}}
    for (name, _), rows in zip(cfgs, outs):
        slot = report["results"][name] = {}
        for label, keep in (("backtest", lambda d: d < cut), ("forward", lambda d: d >= cut), ("all", lambda d: True)):
            s = slot[label] = T.stats(T.one_slot([r for r in rows if keep(r[1])]))
            print(f"{name:52s} {label:8s} trades {s['trades']:5d}  net ${s['net']:+9.2f}  PF {s.get('profit_factor')}  "
                  f"win {s.get('win_pct')}%  maxDD ${s.get('max_drawdown')}  green days {s.get('green_days')}/{s.get('days')}",
                  flush=True)
    json.dump(report, open(os.path.join(common.DATA, "tick_report.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
