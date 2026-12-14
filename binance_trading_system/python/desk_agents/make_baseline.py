"""Write the edge auditor's forecast (baseline.json) from the band_20_40 tick replay.

    python -m desk_agents.make_baseline            → $DESK_AGENTS_DIR/baseline.json

Per-trade std is rebuilt from the replay's win/loss split (the replay stores totals, not each trade):
    E[x²] = (Σ_wins w̄² · n_w + Σ_losses l̄² · n_l + …) / n ,  std = sqrt(E[x²] − mean²)
"""
from __future__ import annotations

import math
import sys

from . import common as C

# research/tick_replay README + data/band_20_40_60_60.json (Jul 28 – Nov 24 2026, 1-second ticks,
# fee 5 bps, slip 3 bps, $250 notional, TP 10 / SL 8, 24h band 20–40%, vol ≥ $15M, one slot).
REPLAYS = {
    "live_feed_180s": {
        "label": "24h % read every 180 s, as the live bot reads it",
        "window": "2026-07-28..2026-11-24",
        "days": 113,
        "trades": 518,
        "net": 158.75,
        "profit_factor": 1.03,
        "max_drawdown": 500.35,
        # split not stored for this run; std taken from the every-tick split below (same exits)
    },
    "every_tick": {
        "label": "24h % from every tick",
        "window": "2026-07-28..2026-11-24",
        "days": 113,
        "trades": 495,
        "net": 593.32,
        "profit_factor": 1.11,
        "max_drawdown": 395.33,
        "win_pct": 48.5,
        "by_reason": {"SHORT_TP": [230, 5853.86], "STOP": [253, -5305.52], "DAY_END_MARK": [12, 44.98]},
    },
    "cand_a_2m": {
        "label": "fixed CAND_A (3% pullback, $30M vol, 22-40% band, 24h coin block), 1s replay",
        "window": "2026-10-14..2026-12-13",
        "days": 61,
        "trades": 214,
        "net": 535.03,
        "profit_factor": 1.24,
        "max_drawdown": 272.76,
        "win_pct": 51.9,
        "by_reason": {"SHORT_TP": [103, 2623.21], "STOP": [102, -2194.23], "DAY_END_MARK": [9, 106.03]},
    },
}


def _std_from_split(by_reason: dict[str, list[float]], n: int, mean: float) -> float:
    ex2 = 0.0
    for cnt, tot in by_reason.values():
        if cnt:
            avg = tot / cnt
            ex2 += cnt * avg * avg
    return math.sqrt(max(ex2 / n - mean * mean, 1e-9))


def build() -> dict:
    import os
    if os.environ.get("SCANNER_VARIANT", "").strip().lower() == "cand_a":
        r = REPLAYS["cand_a_2m"]
        mean = r["net"] / r["trades"]
        std = _std_from_split(r["by_reason"], r["trades"], mean)
        sr = r["by_reason"]
        return {
            "strategy": "cand_a", "notional_usd": 250.0, "per_trade_std": round(std, 3), "primary": "cand_a_2m",
            "replays": {"cand_a_2m": {**{k: v for k, v in r.items() if k != "by_reason"},
                                      "mean_per_trade": round(mean, 4), "trades_per_day": round(r["trades"] / r["days"], 2)}},
            "tp_share": round(sr["SHORT_TP"][0] / r["trades"], 3),
            "avg_win": round(sr["SHORT_TP"][1] / sr["SHORT_TP"][0], 2),
            "avg_loss": round(sr["STOP"][1] / sr["STOP"][0], 2),
            "note": (f"CAND_A edge is thin: PF {r['profit_factor']} in the replay. ~"
                     f"{int((2 * std / max(mean, 1e-9)) ** 2)} trades are needed before live results can show "
                     "a positive edge at 2σ."),
        }
    et = REPLAYS["every_tick"]
    et_mean = et["net"] / et["trades"]
    std = _std_from_split(et["by_reason"], et["trades"], et_mean)
    out = {"strategy": "band_20_40", "notional_usd": 250.0, "per_trade_std": round(std, 3), "replays": {}}
    for k, r in REPLAYS.items():
        mean = r["net"] / r["trades"]
        out["replays"][k] = {
            **{kk: vv for kk, vv in r.items() if kk != "by_reason"},
            "mean_per_trade": round(mean, 4),
            "trades_per_day": round(r["trades"] / r["days"], 2),
        }
    sr = et["by_reason"]
    out["tp_share"] = round(sr["SHORT_TP"][0] / et["trades"], 3)
    out["avg_win"] = round(sr["SHORT_TP"][1] / sr["SHORT_TP"][0], 2)
    out["avg_loss"] = round(sr["STOP"][1] / sr["STOP"][0], 2)
    out["primary"] = "live_feed_180s"
    out["note"] = ("Backtest edge is thin: PF 1.03 as the bot reads the 24h feed. ~"
                   f"{int((2 * std / max(out['replays']['live_feed_180s']['mean_per_trade'], 1e-9)) ** 2)} trades "
                   "are needed before live results can show a positive edge at 2σ.")
    return out


def main() -> int:
    b = build()
    C.save_json(C.agent_dir() / "baseline.json", b)
    print(C.agent_dir() / "baseline.json")
    print(b["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
