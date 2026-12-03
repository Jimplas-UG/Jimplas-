"""Were the Sep 23-29 2026 winning days the strategy or the testnet?

  python september_check.py

1. Replays the code that ran then (commit 2948cfe, ticksim mode 3) on real 1-second mainnet prices.
2. Replays the exact shorts the testnet bot opened (deploy/scripts/_forensic_detail.txt) on the same prices.
Both are compared with the testnet calendar P&L the desk showed for those days.
"""
import collections, datetime as D, glob, os, re

import common
import ticksim as T

TESTNET = {"2026-09-23": 5.51, "2026-09-24": 61.81, "2026-09-25": 76.01, "2026-09-26": -11.49,
           "2026-09-27": 0.0, "2026-09-28": 147.79, "2026-09-29": 0.0}
FORENSIC = os.path.join(common.HERE, "..", "..", "..", "..", "deploy", "scripts", "_forensic_detail.txt")


def main():
    days = sorted(TESTNET)
    files = [f for f in sorted(glob.glob(os.path.join(common.TICKS, "*.npz"))) if days[0] <= f[-14:-4] <= days[-1]]
    sep = T.one_slot(T.replay(files, [dict(mode=3, min_vol=0.0)])[0])
    pat = re.compile(r"^(2026-09-2[3-9]T\S+) SHORT (\S+) notional")
    entries = []
    for line in open(FORENSIC, encoding="utf-8", errors="replace"):
        m = pat.match(line.strip())
        if m and (m.group(1), m.group(2)) not in entries:
            entries.append((m.group(1), m.group(2)))
    same = collections.defaultdict(float); missing = 0
    for ts, sym in entries:
        t = D.datetime.fromisoformat(ts); d = t.strftime("%Y-%m-%d")
        f = os.path.join(common.TICKS, f"{sym}_{d}.npz")
        out = T.replay([f], [dict(mode=3, min_vol=0.0, force=t.hour * 3600 + t.minute * 60 + t.second)])[0] if os.path.exists(f) else []
        if out:
            same[d] += out[0][3]
        else:
            missing += 1
    print(f"{'day':12s} {'testnet':>9s} {'Sep code, real prices':>22s} {'testnet trades, real prices':>28s}")
    for d in days:
        print(f"{d:12s} {TESTNET[d]:+9.2f} {sum(r[3] for r in sep if r[1] == d):+22.2f} {same[d]:+28.2f}")
    print(f"{'TOTAL':12s} {sum(TESTNET.values()):+9.2f} {sum(r[3] for r in sep):+22.2f} {sum(same.values()):+28.2f}")
    print(f"testnet shorts {len(entries)}, replayed {len(entries) - missing} (no mainnet tick file for {missing})")


if __name__ == "__main__":
    main()
