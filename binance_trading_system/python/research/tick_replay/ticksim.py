"""1-second replay of the short_first_v1 rules on real trades. Research only; never imported by the bot.

Why this exists: on 1m bars the entry is taken 0.7% under the bar's final high. Live, the scanner sees a
tick each second and shorts the first 0.7% dip inside the pump minute, earlier and lower. Sep 11 - Nov 9
2026, same costs, one position at a time: 1m bars said +$1,692 for the hard-TP ladder, this replay -$1,342.

Feed: last trade price per second (what `!miniTicker@arr` delivers). A decision taken on a tick is filled
at the NEXT tick's price plus `slip`, so a stop that gaps is filled where the market actually was.

mode 0  ladder, hedged SHORT_TP closes even when the episode is net red (before 5f0db6b)
mode 1  ladder, hedged SHORT_TP deferred until the episode nets >= $0.80 (5f0db6b)
mode 2  plain short with take-profit / stop-loss / optional time stop, no recovery longs
mode 4  LONG the same signal (momentum continuation) with take-profit / stop-loss / optional time stop
mode 3  the code that ran Sep 23-25 2026 (commit 2948cfe): Long 2 full $400, hedged SHORT_TP always
        closes the pair, Long 1 / Long 2 may TP or trail out alone while the short is in profit,
        SMART_EXIT has no short-in-profit condition, no PARTITION_LOSS, a flat 5-minute cool-off

Ladder sizing is the live $100 partition: short $250 (5x), Long 1 $400 (10x) at +2%, Long 2 clipped to
$100 (10x) at +4%. Both longs share one isolated LONG position, which the exchange liquidates about 9.5%
under its average entry; the bot then flattens the naked short. Funding is not included.
"""
import datetime as D
import os

import numba as nb
import numpy as np

import common

REASONS = {0: "SHORT_TP", 1: "SHORT_PULLBACK", 2: "RESCUE", 3: "INVALIDATION/STOP", 4: "SMART_EXIT",
           5: "PARTITION_LOSS", 6: "DAY_END_MARK", 8: "TIME", 10: "LONG_LIQUIDATED", 11: "HEDGE_STOP"}

DEFAULTS = dict(mode=1, tp=2.5, sl=6.5, maxhold=0, fee=0.0005, slip=0.0003, gain=5.0, retrace=0.7, frac=0.45,
                min_24h=-1e9, min_vol=10e6, notional=250.0, stop_cooldown=1200, force=-1, hedge_stop=0, hedge_stop_value=0.0, max_24h=1e9, inv_naked_only=0, stale_24h=0)


@nb.njit(cache=True)
def sim_day(ts, px, lo, mode, tpp, slp, maxhold, fee, slip, G, R, FRAC, SN, entry_end, c24, v24, MIN24, MINVOL, STOPCD, FORCE, HSK, HSV, MAX24, INVN, STALE24, out):
    n = len(ts); k = 0
    status = 0  # 0 scanning, 1 watching / pending
    highest = 0.0; qual = 0.0; pend = False
    j0 = 0
    cool_until = -1
    ch_ref = -1e9; next_ref = -1  # live 24h %: REST refresh every STALE24 s, constant in between
    i = 0
    while i < n - 2:
        t = ts[i]; p = px[i]
        if t >= entry_end:
            break
        if STALE24 > 0 and t >= next_ref:
            mm = t // 60
            ch_ref = (p / c24[mm] - 1) * 100.0 if c24[mm] > 0 else -1e9
            next_ref = (t // STALE24 + 1) * STALE24
        while ts[j0] < t - 900:
            j0 += 1
        pct = (p - px[j0]) / px[j0] * 100.0  # rolling 15m %, as momentum_scanner._rolling_pcts
        fire = False
        if status == 0:
            if pct >= G:
                status = 1; highest = p; qual = max(qual, pct)
        else:
            if pct >= G and pct > qual:
                qual = pct
            if p > highest:
                highest = p
            retr = (highest - p) / highest * 100.0
            if pend and (pct < 2.0 or retr > 12.0):
                pend = False; qual = 0.0
            elif pend and retr < R:
                pend = False
            floor = max(2.0, qual * FRAC)
            if qual >= G and pct >= floor and R <= retr <= 12.0:
                pend = True
                if t >= cool_until:
                    m = t // 60
                    ch = (p / c24[m] - 1) * 100.0 if c24[m] > 0 else -1e9
                    if STALE24 > 0:
                        ch = ch_ref
                    if ch >= MIN24 and ch <= MAX24 and v24[m] >= MINVOL:
                        fire = True
        if FORCE >= 0:  # replay a known entry: short at the first tick at or after FORCE, once
            fire = t >= FORCE and k == 0
            if t >= FORCE and k > 0:
                break
        if not fire:
            i += 1
            continue
        # ---- open at the next tick (short, or long in mode 4) ----
        i += 1
        ent = px[i] * (1 + slip) if mode == 4 else px[i] * (1 - slip); t_in = ts[i]
        sq = SN / ent; fees = SN * fee
        tp = ent * (1 - tpp / 100.0)
        sl = ent * (1 + slp / 100.0)
        l1 = False; l2 = False; l1e = 0.0; l2e = 0.0; l1q = 0.0; l2q = 0.0
        l1done = False; l2done = False; l1pk = 0.0; l2pk = 0.0; real = 0.0
        L2N = 400.0 if mode == 3 else 100.0
        trough = ent; rs = 6; pnl = 0.0; done = False
        i += 1
        while i < n - 1:
            p = px[i]; nx = px[i + 1]
            if p < trough:
                trough = p
            adv = (p - ent) / ent * 100.0
            if mode == 4:
                why = -1
                if p <= ent * (1 - slp / 100.0):
                    why = 3
                elif p >= ent * (1 + tpp / 100.0):
                    why = 0
                elif maxhold > 0 and ts[i] - t_in >= maxhold:
                    why = 8
                if why >= 0:
                    x = nx * (1 - slip); pnl = (x - ent) * sq; fees += x * sq * fee; rs = why; done = True
            elif mode == 2:
                why = -1
                if p >= sl:
                    why = 3
                elif p <= tp:
                    why = 0
                elif maxhold > 0 and ts[i] - t_in >= maxhold:
                    why = 8
                if why >= 0:
                    x = nx * (1 + slip); pnl = (ent - x) * sq; fees += x * sq * fee; rs = why; done = True
            elif mode == 3:
                # ---- Sep 24 code, in its own order ----
                sp = (ent - p) * sq; lp = 0.0; Q = 0.0; S = 0.0
                if l1:
                    lp += (p - l1e) * l1q; Q += l1q; S += l1e * l1q
                if l2:
                    lp += (p - l2e) * l2q; Q += l2q; S += l2e * l2q
                up = sp + lp; hedged = l1 or l2
                eligible = ((not l1) and (not l1done)) or ((not l2) and (not l2done))
                why = -1
                if hedged and lo[i] <= S / Q * 0.905:
                    pnl = (ent - nx * (1 + slip)) * sq - S * 0.095; fees += nx * sq * fee; rs = 10; done = True
                elif up >= 6.8 and not (eligible and not hedged):
                    why = 4
                if not done and why < 0:
                    if (not l1) and (not l1done) and adv >= 2.0 and ts[i] - t_in >= 3:
                        l1 = True; l1e = nx * (1 + slip); l1q = 400.0 / l1e; fees += 400.0 * fee; l1pk = p
                    if (not l2) and (not l2done) and (l1 or l1done) and adv >= 4.0:
                        l2 = True; l2e = nx * (1 + slip); l2q = L2N / l2e; fees += L2N * fee; l2pk = p
                    if l1 and p > l1pk:
                        l1pk = p
                    if l2 and p > l2pk:
                        l2pk = p
                    sp = (ent - p) * sq; lp = 0.0; Q = 0.0; S = 0.0
                    if l1:
                        lp += (p - l1e) * l1q; Q += l1q; S += l1e * l1q
                    if l2:
                        lp += (p - l2e) * l2q; Q += l2q; S += l2e * l2q
                    up = sp + lp; hedged = l1 or l2
                    if adv >= 6.5 and not (INVN > 0 and hedged):
                        why = 3
                    elif hedged and sp < 0 and lp >= -sp + 1.0:
                        why = 2
                    elif hedged and p >= ent:
                        pass  # paired hold while the short is losing
                    else:
                        xl = nx * (1 - slip)
                        if l1 and (p >= l1e * 1.025 or (l1pk - p) / l1pk * 100.0 >= 0.5):
                            real += (xl - l1e) * l1q; fees += xl * l1q * fee; l1 = False; l1done = True
                        if l2 and (p >= l2e * 1.025 or (l2pk - p) / l2pk * 100.0 >= 0.5):
                            real += (xl - l2e) * l2q; fees += xl * l2q * fee; l2 = False; l2done = True
                    if why < 0:
                        hedged = l1 or l2
                        eligible = ((not l1) and (not l1done)) or ((not l2) and (not l2done))
                        lp = 0.0; Q = 0.0; S = 0.0
                        if l1:
                            lp += (p - l1e) * l1q; Q += l1q; S += l1e * l1q
                        if l2:
                            lp += (p - l2e) * l2q; Q += l2q; S += l2e * l2q
                        up = (ent - p) * sq + lp
                        if p <= tp:
                            why = 0
                        elif (p < ent and (ent - trough) / ent * 100.0 >= 1.5 and (p - trough) / trough * 100.0 >= 1.5
                              and not (eligible and not hedged) and ((not hedged) or up >= 0.8)):
                            why = 1
                if why >= 0 and not done:
                    xs = nx * (1 + slip); xl = nx * (1 - slip)
                    pnl = (ent - xs) * sq + real; fees += xs * sq * fee
                    if l1 or l2:
                        Q = 0.0; S = 0.0
                        if l1:
                            Q += l1q; S += l1e * l1q
                        if l2:
                            Q += l2q; S += l2e * l2q
                        pnl += xl * Q - S; fees += xl * Q * fee
                    rs = why; done = True
                elif done:
                    pnl += real
            else:
                if (not l1) and 2.0 <= adv < 6.5 and ts[i] - t_in >= 3:
                    l1 = True; l1e = nx * (1 + slip); l1q = 400.0 / l1e; fees += 400.0 * fee
                elif l1 and (not l2) and 4.0 <= adv < 6.5:
                    l2 = True; l2e = nx * (1 + slip); l2q = 100.0 / l2e; fees += 100.0 * fee
                sp = (ent - p) * sq; lp = 0.0; Q = 0.0; S = 0.0
                if l1:
                    lp += (p - l1e) * l1q; Q += l1q; S += l1e * l1q
                if l2:
                    lp += (p - l2e) * l2q; Q += l2q; S += l2e * l2q
                up = sp + lp; hedged = l1 or l2
                why = -1
                if hedged and lo[i] <= S / Q * 0.905:
                    pnl = (ent - nx * (1 + slip)) * sq - S * 0.095; fees += nx * sq * fee; rs = 10; done = True
                elif hedged and HSK == 1 and p <= ent * (1 - HSV / 100.0):
                    why = 11  # price back at (or HSV% under) the short entry with longs open
                elif hedged and HSK == 2 and (S / Q - p) / (S / Q) * 100.0 >= HSV:
                    why = 11  # longs HSV% under their average entry (liquidation is ~9.5%)
                elif hedged and HSK == 3 and up <= -HSV:
                    why = 11  # pair floating loss reached HSV dollars
                elif up <= -100.0:
                    why = 5
                elif adv >= 6.5 and not (INVN > 0 and hedged):
                    why = 3
                elif hedged and sp < 0 and lp >= -sp + 1.0:
                    why = 2
                elif hedged and p < ent and up >= 6.8:
                    why = 4
                elif p <= tp and ((not hedged) or mode == 0 or up >= 0.8):
                    why = 0
                elif (hedged and p < ent and up >= 0.8 and (ent - trough) / ent * 100.0 >= 1.5
                      and (p - trough) / trough * 100.0 >= 1.5):
                    why = 1
                if why >= 0:
                    xs = nx * (1 + slip); xl = nx * (1 - slip)
                    pnl = (ent - xs) * sq; fees += xs * sq * fee
                    if hedged:
                        pnl += xl * Q - S; fees += xl * Q * fee
                    rs = why; done = True
            if done:
                break
            i += 1
        if not done and mode == 4:
            x = px[n - 1] * (1 - slip); pnl = (x - ent) * sq; fees += x * sq * fee
        elif not done:  # still open when the data ends: mark to the last price
            x = px[n - 1]
            pnl = (ent - x * (1 + slip)) * sq + real; fees += x * sq * fee
            if l1:
                pnl += (x - l1e) * l1q; fees += x * l1q * fee
            if l2:
                pnl += (x - l2e) * l2q; fees += x * l2q * fee
        t_out = ts[min(i + 1, n - 1)]
        if k < out.shape[0]:
            out[k, 0] = t_in; out[k, 1] = t_out; out[k, 2] = rs; out[k, 3] = pnl - fees
            out[k, 4] = 1.0 if (l1 or l1done) else 0.0
            k += 1
        cd = 300
        if mode != 3:
            if rs == 3:
                cd = STOPCD
            if rs == 2 or rs == 5 or rs == 10 or rs == 11:
                cd = 600
        cool_until = t_out + cd
        status = 0; highest = 0.0; qual = 0.0; pend = False
        i += 2
    return k


def _next_day(path):
    sym, d = os.path.basename(path)[:-4].rsplit("_", 1)
    nd = (D.datetime.strptime(d, "%Y-%m-%d") + D.timedelta(days=1)).strftime("%Y-%m-%d")
    return os.path.join(os.path.dirname(path), f"{sym}_{nd}.npz")


def _series(path):
    """Ticks of the day, followed by the next day when that file exists so a trade can run past midnight."""
    z = np.load(path); p = z["px"]; low = z["lo"]
    if np.isfinite(p).sum() < 500:
        return None
    nxt = _next_day(path)
    if os.path.exists(nxt):
        z2 = np.load(nxt); p = np.concatenate([p, z2["px"]]); low = np.concatenate([low, z2["lo"]])
    m = np.isfinite(p)
    return np.nonzero(m)[0].astype(np.int64), p[m].astype(np.float64), low[m].astype(np.float64)


_K = {}


def _context(path):
    """Per minute: the close 24h earlier and the rolling 24h quote volume (what the live ticker reports)."""
    if not _K:
        d = common.load(); _K["d"] = d; _K["i"] = {s: i for i, s in enumerate(d[0])}
    syms, H, L, C, V, O = _K["d"]
    sym, d = os.path.basename(path)[:-4].rsplit("_", 1)
    c24 = np.zeros(2880); v24 = np.zeros(2880)
    s = _K["i"].get(sym)
    if s is None:
        return c24, v24
    b = common.bar(d)
    lo_m = max(0, 1441 - b); hi_m = min(2880, common.NB - b + 1)
    idx = b + np.arange(lo_m, hi_m) - 1
    prev = C[s][idx - 1440].astype(np.float64)
    c24[lo_m:hi_m] = np.where(prev > 0, prev, 0.0)
    v24[lo_m:hi_m] = V[s][idx]
    return c24, v24


def replay(files, configs):
    """Every config on every file. Each file is loaded once and released (a full window does not fit in RAM).
    Returns one list of trades per config: (symbol, day, reason, pnl_usd, hedged, t_in, t_out) with absolute seconds."""
    outs = [[] for _ in configs]
    buf = np.zeros((2000, 5))
    for path in files:
        s = _series(path)
        if s is None:
            continue
        c24, v24 = _context(path)
        sym, d = os.path.basename(path)[:-4].rsplit("_", 1)
        base = D.datetime.strptime(d, "%Y-%m-%d").toordinal() * 86400
        for ci, cfg in enumerate(configs):
            p = dict(DEFAULTS); p.update(cfg)
            k = sim_day(s[0], s[1], s[2], p["mode"], p["tp"], p["sl"], p["maxhold"], p["fee"], p["slip"], p["gain"],
                        p["retrace"], p["frac"], p["notional"], 86400, c24, v24, p["min_24h"], p["min_vol"], p["stop_cooldown"], p["force"],
                        p["hedge_stop"], p["hedge_stop_value"], p["max_24h"],
                        p["inv_naked_only"], p["stale_24h"], buf)
            for r in buf[:k]:
                outs[ci].append((sym, d, REASONS[int(r[2])], float(r[3]), bool(r[4]), base + int(r[0]), base + int(r[1])))
    return outs


def one_slot(trades):
    """The desk holds one position at a time: keep trades in entry order, drop any that start while one is open."""
    out = []; busy_until = -1
    for r in sorted(trades, key=lambda r: r[5]):
        if r[5] <= busy_until:
            continue
        out.append(r); busy_until = r[6]
    return out


def stats(trades):
    if not trades:
        return dict(trades=0, net=0.0)
    trades = sorted(trades, key=lambda r: r[6])
    p = np.array([r[3] for r in trades])
    by = {}; days = {}
    for r in trades:
        b = by.setdefault(r[2], [0, 0.0]); b[0] += 1; b[1] += r[3]
        days[r[1]] = days.get(r[1], 0.0) + r[3]
    eq = np.concatenate([[0.0], np.cumsum(p)])
    gw = float(p[p > 0].sum()); gl = float(-p[p <= 0].sum())
    return dict(
        trades=len(trades), net=round(float(p.sum()), 2), win_pct=round(float((p > 0).mean() * 100), 1),
        profit_factor=round(gw / gl, 2) if gl > 0 else None, avg=round(float(p.mean()), 3),
        worst_trade=round(float(p.min()), 2), max_drawdown=round(float((np.maximum.accumulate(eq) - eq).max()), 2),
        green_days=sum(v > 0 for v in days.values()), days=len(days),
        worst_day=round(min(days.values()), 2), best_day=round(max(days.values()), 2),
        avg_hold_min=round(float(np.mean([(r[6] - r[5]) / 60 for r in trades])), 1),
        by_reason={k: (v[0], round(v[1], 2)) for k, v in sorted(by.items())},
    )
