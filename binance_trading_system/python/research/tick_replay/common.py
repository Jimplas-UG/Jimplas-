"""Shared window, paths and the 1m kline cache for the tick replay. Research only; never imported by the bot.

Window is [START, END) in UTC days. One extra day before START is loaded so 24h volume / 24h change exist
on the first test day. Data lives in TICK_DATA (default: ./data next to this file, git-ignored).
"""
import os, glob, pickle, datetime as D
import numpy as np

START = os.environ.get("TICK_START", "2026-09-11")
END = os.environ.get("TICK_END", "2026-11-10")
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("TICK_DATA", os.path.join(HERE, "data"))
KL = os.path.join(DATA, "kl")
TICKS = os.path.join(DATA, "ticks")


def _ms(day):
    return int(D.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=D.timezone.utc).timestamp() * 1000)


T0 = _ms(START) - 86_400_000
T1 = _ms(END)
NB = int((T1 - T0) // 60000)


def bar(s):
    return int((_ms(s) - T0) // 60000)


def day(i):
    return D.datetime.fromtimestamp((T0 + i * 60000) / 1000, D.timezone.utc).strftime("%Y-%m-%d")


def days():
    return [day(i) for i in range(1440, NB, 1440)]


def load(dirp=None, min_peak_vol=10e6):
    dirp = dirp or KL
    cache = os.path.join(DATA, f'cache_{START}_{END}.pkl')
    if os.path.exists(cache):
        return pickle.load(open(cache, 'rb'))
    syms = []; H = []; L = []; C = []; V = []; O = []
    for f in sorted(glob.glob(os.path.join(dirp, '*.npz'))):
        z = np.load(f); t = z['t']
        if t.max() > 10 ** 14:  # microsecond stamps
            t = t // 1000
        idx = ((t - T0) // 60000).astype(np.int64); m = (idx >= 0) & (idx < NB); idx = idx[m]
        if len(idx) < 3000:
            continue
        v = np.zeros(NB); v[idx] = z['qv'][m]
        cs = np.concatenate([[0], np.cumsum(v)]); w = 1440
        r = np.zeros(NB); r[w:] = cs[w + 1:] - cs[1:NB - w + 1]
        r[:w] = cs[1:w + 1] * (1440.0 / np.maximum(1, np.arange(1, w + 1)))
        if r.max() < min_peak_vol:
            continue
        h = np.full(NB, np.nan, dtype=np.float32); l = h.copy(); c = h.copy(); op = h.copy()
        op[idx] = z['o'][m]; h[idx] = z['h'][m]; l[idx] = z['l'][m]; c[idx] = z['c'][m]
        syms.append(os.path.basename(f)[:-4]); H.append(h); L.append(l); C.append(c); O.append(op)
        V.append(r.astype(np.float32))
    data = (syms, np.array(H), np.array(L), np.array(C), np.array(V), np.array(O))
    pickle.dump(data, open(cache, 'wb'), protocol=4)
    return data
