#!/usr/bin/env python3
"""Deploy live band_20_40: 15m 5%/0.7% short, 24h 20-40%, TP 10 / SL 8, hedges off.

  python deploy/scripts/deploy-band-20-40.py         # refuses if a position is open
  python deploy/scripts/deploy-band-20-40.py --force # deploy even with a position open
"""
import os
import sys
from pathlib import Path

import paramiko

HOST = os.environ.get("VPS_HOST", "159.223.29.223")
KEY = Path.home() / ".ssh" / "id_ed25519"
ROOT = Path(__file__).resolve().parents[2]
REMOTE = "/opt/bilshenz/binance_trading_system/python"
PY = f"{REMOTE}/.venv/bin/python"
FORCE = "--force" in sys.argv

FILES = [
    "binance_trading_system/python/frozen_strategy.py",
    "binance_trading_system/python/momentum_scanner.py",
    "binance_trading_system/python/test_band_20_40.py",
    "binance_trading_system/python/test_hedges_off.py",
    "binance_trading_system/python/test_frozen_strategy.py",
]

PRECHECK = r"""
python3 - <<'PY'
import json, urllib.request
h = json.loads(urllib.request.urlopen('http://127.0.0.1:8766/health', timeout=8).read())
sc = h.get('scanner') or {}
print('MODE', h.get('mode') or ('testnet' if h.get('testnet') else '?'), 'ACTIVE', sc.get('active_symbol'),
      'OPEN', sc.get('active_strategies'))
print('BUSY' if sc.get('active_symbol') else 'FLAT')
PY
"""

CMD = rf"""
set -e
ENVF=/etc/bilshenz.env
pin() {{
  local k="$1" v="$2"
  if grep -q "^$k=" "$ENVF"; then
    sed -i "s/^$k=.*/$k=$v/" "$ENVF"
  else
    echo "$k=$v" >> "$ENVF"
  fi
}}
pin SCANNER_VARIANT band_20_40
pin SCANNER_RECOVERY_HEDGES 0
grep -E '^(SCANNER_VARIANT|SCANNER_RECOVERY_HEDGES)=' "$ENVF"

cd {REMOTE}
{PY} -m py_compile frozen_strategy.py momentum_scanner.py
{PY} - <<'PY'
from frozen_strategy import assert_frozen_contract
c = assert_frozen_contract()
print("CONTRACT_OK", c.get("strategy_variant"), c["tp"]["short_pct"], c["recovery"]["invalidation_pct"])
PY
SCANNER_VARIANT=band_20_40 SCANNER_RECOVERY_HEDGES=0 {PY} test_band_20_40.py 2>&1 | tail -n 8
SCANNER_VARIANT=band_20_40 SCANNER_RECOVERY_HEDGES=0 {PY} test_hedges_off.py 2>&1 | tail -n 4
systemctl restart bilshenz-binance-api
sleep 12
systemctl is-active bilshenz-binance-api
{PY} - <<'PY'
import json, time, urllib.request
for i in range(30):
    try:
        h = json.loads(urllib.request.urlopen('http://127.0.0.1:8766/health', timeout=5).read())
    except Exception as e:
        print(i, 'health not ready', e); time.sleep(2); continue
    sc = h.get('scanner') or {{}}
    print(i, 'connected', h.get('connected'), 'tracked', sc.get('symbols_tracked'),
          'variant', sc.get('scanner_variant'), 'tp', sc.get('short_tp_pct'),
          'min24', sc.get('min_pct_24h'), 'max24', sc.get('max_pct_24h'),
          'hedges', sc.get('recovery_hedges_enabled'), 'can', sc.get('can_execute'),
          'block', sc.get('exec_block'))
    if sc.get('symbols_tracked', 0) > 50 and sc.get('scanner_variant') is not None:
        assert sc.get('scanner_variant') == 'band_20_40', sc.get('scanner_variant')
        assert abs(float(sc.get('short_tp_pct') or 0) - 10.0) < 1e-9, sc.get('short_tp_pct')
        assert abs(float(sc.get('min_pct_24h') or 0) - 20.0) < 1e-9
        assert abs(float(sc.get('max_pct_24h') or 0) - 40.0) < 1e-9
        assert sc.get('recovery_hedges_enabled') in (False, 'False', 0)
        print('LIVE_OK band_20_40 TP10 24h 20-40 hedges off')
        break
    time.sleep(2)
else:
    raise SystemExit('running process never reported band_20_40')
PY
"""


def run(c, cmd, timeout=240):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    print(out)
    if err.strip():
        print("STDERR", err[-2000:])
    return out


def main():
    print("VPS_HOST", HOST)
    pkey = paramiko.Ed25519Key.from_private_key_file(str(KEY))
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, username="root", pkey=pkey, timeout=45, look_for_keys=False, allow_agent=False)
    pre = run(c, PRECHECK, timeout=30)
    if (not FORCE) and "BUSY" in pre.splitlines()[-1]:
        raise SystemExit("desk has an open symbol — pass --force to deploy anyway")
    sftp = c.open_sftp()
    for rel in FILES:
        sftp.put(str(ROOT / rel), f"/opt/bilshenz/{rel}")
        print("uploaded", rel)
    sftp.close()
    run(c, CMD, timeout=240)
    c.close()


if __name__ == "__main__":
    main()
