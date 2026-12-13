"""Step 1 - public USD-M 1m klines for every USDT perpetual over the window (plus one warm-up day).

  python fetch_klines.py

Source: data.binance.vision monthly files for whole months, daily files for the rest. A day the archive
does not carry (Oct 28 2026 is absent) is filled from the REST klines endpoint. Output: data/kl/<SYM>.npz
"""
import csv, datetime as D, io, json, os, time, urllib.error, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from common import KL, T0, T1

os.makedirs(KL, exist_ok=True)
BASE = "https://data.binance.vision/data/futures/um"


def _tags():
    d = D.datetime.fromtimestamp(T0 / 1000, D.timezone.utc).date()
    end = D.datetime.fromtimestamp(T1 / 1000, D.timezone.utc).date()
    today = D.datetime.now(D.timezone.utc).date()
    out = []
    while d < end:
        nxt = (d.replace(day=1) + D.timedelta(days=32)).replace(day=1)
        if nxt <= today:  # the month is over, so its monthly file exists
            out.append(("monthly", d.strftime("%Y-%m")))
            d = nxt
        else:
            out.append(("daily", d.strftime("%Y-%m-%d")))
            d += D.timedelta(days=1)
    return out


def _archive(sym, kind, tag):
    url = f"{BASE}/{kind}/klines/{sym}/1m/{sym}-1m-{tag}.zip"
    for _ in range(4):
        try:
            z = zipfile.ZipFile(io.BytesIO(urllib.request.urlopen(url, timeout=90).read()))
            rows = []
            for p in csv.reader(io.TextIOWrapper(z.open(z.namelist()[0]))):
                if p and p[0].isdigit():
                    rows.append((int(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[7])))
            return rows
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            time.sleep(1.5)
        except Exception:
            time.sleep(1.5)
    return None


def _rest_day(sym, day_ms):
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=1m&startTime={day_ms}&limit=1440"
    for k in range(4):
        try:
            rows = json.load(urllib.request.urlopen(url, timeout=30))
            return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7])) for r in rows
                    if day_ms <= int(r[0]) < day_ms + 86_400_000]
        except Exception:
            time.sleep(3 + 3 * k)
    return []


def _covers(path):
    try:
        z = np.load(path)
        t = z["t"]
        if t.max() > 10**14:
            t = t // 1000
        return int(t.min()) <= T0 + 60_000 and int(t.max()) >= T1 - 180_000
    except Exception:
        return False


def _tag_end_ms(kind, tag):
    if kind == "monthly":
        y, m = map(int, tag.split("-"))
        nxt = (D.date(y, m, 1) + D.timedelta(days=32)).replace(day=1)
        return int(D.datetime(nxt.year, nxt.month, nxt.day, tzinfo=D.timezone.utc).timestamp() * 1000)
    d = D.datetime.strptime(tag, "%Y-%m-%d").replace(tzinfo=D.timezone.utc)
    return int(d.timestamp() * 1000) + 86_400_000


def one(sym):
    path = os.path.join(KL, sym + ".npz")
    rows = []
    have_max = None
    if os.path.exists(path):
        z = np.load(path)
        t = z["t"].astype(np.int64)
        if int(t.max()) > 10**14:
            t = t // 1000
        if _covers(path):
            return 1
        rows = list(
            zip(
                t.tolist(),
                z["o"].astype(float).tolist(),
                z["h"].astype(float).tolist(),
                z["l"].astype(float).tolist(),
                z["c"].astype(float).tolist(),
                z["qv"].astype(float).tolist(),
            )
        )
        have_max = int(t.max()) if len(t) else None
    for kind, tag in _tags():
        if have_max is not None and _tag_end_ms(kind, tag) <= have_max + 60_000:
            continue
        got = _archive(sym, kind, tag)
        if got is None:
            return 0
        rows += got
    rows = [r for r in rows if T0 <= r[0] < T1]
    by_t = {int(r[0]): r for r in rows}
    rows = [by_t[k] for k in sorted(by_t)]
    if len(rows) < 2000:
        return 0
    have = {r[0] // 86_400_000 for r in rows}
    first = min(have)
    for d in range(first, T1 // 86_400_000):
        if d not in have:  # archive hole
            rows += _rest_day(sym, d * 86_400_000)
            time.sleep(0.3)
    a = np.array(sorted(rows), dtype=np.float64)
    np.savez_compressed(path, t=a[:, 0].astype(np.int64), o=a[:, 1], h=a[:, 2], l=a[:, 3], c=a[:, 4], qv=a[:, 5])
    return 1


def main():
    info = json.load(urllib.request.urlopen("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=30))
    syms = sorted(
        s["symbol"] for s in info["symbols"]
        if s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT" and s["symbol"].isascii()
    )
    print("symbols", len(syms), "files per symbol", len(_tags()), flush=True)
    ok = 0
    with ThreadPoolExecutor(12) as ex:
        for i, r in enumerate(ex.map(one, syms)):
            ok += r
            if i % 50 == 0:
                print(i, ok, flush=True)
    print("DONE", ok, flush=True)


if __name__ == "__main__":
    main()
