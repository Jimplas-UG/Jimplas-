"""Step 2 - aggTrades for every "hot" symbol-day, reduced to one price per second.

  python fetch_ticks.py

A symbol-day is hot when, on the 1m klines, some minute shows a 15m gain of 4.5% or more while 24h quote
volume is at least $10M - a superset of everything the 5% scanner gate can fire on. The last trade in each
second is what the live `!miniTicker@arr` feed delivers, so that is what the replay is fed.

About 19 GB of zips for 60 days. The archive throttles each connection, so 32 run in parallel. Files are
parsed in chunks (one day of a hot coin can be 3 GB of CSV). Output: data/ticks/<SYM>_<day>.npz and
data/tick_jobs.json (which days are complete).
"""
import io, json, os, time, urllib.error, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from common import DATA, NB, TICKS, bar, day, days, load

os.makedirs(TICKS, exist_ok=True)
JOBS = os.path.join(DATA, "tick_jobs.json")


def hot_jobs():
    syms, H, L, C, V, O = load()
    jobs = []
    for d in days():
        a = bar(d)
        for s, sym in enumerate(syms):
            h = H[s][a:a + 1440]; base = C[s][a - 15:a + 1440 - 15]; v = V[s][a:a + 1440]
            with np.errstate(invalid="ignore", divide="ignore"):
                gain = (h / base - 1) * 100
            gain = np.where((v >= 10e6) & np.isfinite(gain), gain, -1.0)
            if gain.max() >= 4.5:
                jobs.append((sym, d))
    return jobs


def one(job):
    sym, d = job
    path = os.path.join(TICKS, f"{sym}_{d}.npz")
    if os.path.exists(path):
        return "ok"
    url = f"https://data.binance.vision/data/futures/um/daily/aggTrades/{sym}/{sym}-aggTrades-{d}.zip"
    for _ in range(4):
        try:
            raw = urllib.request.urlopen(url, timeout=180).read()
            z = zipfile.ZipFile(io.BytesIO(raw))
            px = np.full(86400, np.nan); lo = np.full(86400, np.nan)
            day0 = None
            with z.open(z.namelist()[0]) as fh:
                first = True
                while True:
                    chunk = fh.read(48 << 20)
                    if not chunk:
                        break
                    chunk += fh.readline()
                    if first and not chunk[:1].isdigit():  # header row
                        chunk = chunk[chunk.index(b"\n") + 1:]
                    first = False
                    if not chunk.strip():
                        continue
                    arr = np.loadtxt(io.BytesIO(chunk), delimiter=",", usecols=(1, 5), dtype=np.float64, ndmin=2)
                    t = arr[:, 1]
                    if t.max() > 1e14:  # microseconds
                        t = t / 1000.0
                    if day0 is None:
                        day0 = (t[0] // 86_400_000) * 86_400_000
                    sec = np.clip(((t - day0) // 1000).astype(np.int64), 0, 86399)
                    px[sec] = arr[:, 0]  # rows are in time order, so the last trade of the second wins
                    np.fmin.at(lo, sec, arr[:, 0])
            np.savez_compressed(path + ".tmp.npz", px=px, lo=lo)
            os.replace(path + ".tmp.npz", path)
            return "ok"
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return "404"
            time.sleep(2)
        except Exception as e:  # noqa: BLE001
            print("retry", sym, d, repr(e)[:80], flush=True)
            time.sleep(2)
    return "fail"


def main():
    jobs = hot_jobs()
    print("symbol-days", len(jobs), flush=True)
    status = {}
    with ThreadPoolExecutor(32) as ex:
        for i, (job, r) in enumerate(zip(jobs, ex.map(one, jobs))):
            status[f"{job[0]}_{job[1]}"] = r
            if i % 100 == 0:
                print(i, job[1], flush=True)
    json.dump(status, open(JOBS, "w"))
    bad = sorted(k for k, v in status.items() if v == "fail")
    print("DONE ok", sum(v == "ok" for v in status.values()), "missing on archive", sum(v == "404" for v in status.values()),
          "failed", len(bad), bad[:10], flush=True)


if __name__ == "__main__":
    main()
