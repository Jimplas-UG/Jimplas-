#!/usr/bin/env bash
# Read-only checks from the Contabo instance. Sends no orders and prints no secrets.
#   sudo bash /opt/bilshenz/deploy/contabo/preflight.sh
set -uo pipefail

APP_DIR="/opt/bilshenz"
ENV_FILE="/etc/bilshenz.env"
PY="$APP_DIR/binance_trading_system/python/.venv/bin/python"
fail=0
ok() { echo "OK   $1"; }
bad() { echo "FAIL $1"; fail=1; }
warn() { echo "WARN $1"; }

env_val() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'"; }

echo "== Environment file"
if [[ -f "$ENV_FILE" ]]; then
  [[ "$(stat -c %a "$ENV_FILE")" == "600" ]] && ok "$ENV_FILE is mode 600" || bad "$ENV_FILE must be mode 600"
  for k in BINANCE_API_KEY BINANCE_API_SECRET BRIDGE_TOKEN DESK_API_KEY AUTH_JWT_SECRET SESSION_ENC_KEY; do
    [[ -n "$(env_val "$k")" ]] && ok "$k is set" || bad "$k is empty"
  done
  [[ "$(env_val SCANNER_EXEC)" == "0" ]] && ok "SCANNER_EXEC=0 (trading off)" || warn "SCANNER_EXEC is not 0: trading is armed"
  [[ "$(env_val SCANNER_VARIANT)" == "band_20_40" ]] && ok "SCANNER_VARIANT=band_20_40" || bad "SCANNER_VARIANT=$(env_val SCANNER_VARIANT) (want band_20_40)"
  [[ "$(env_val SCANNER_RECOVERY_HEDGES)" == "0" ]] && ok "hedges off" || bad "SCANNER_RECOVERY_HEDGES=$(env_val SCANNER_RECOVERY_HEDGES)"
  [[ "$(env_val SCANNER_SHORT_TP_PCT)" == "10.0" || "$(env_val SCANNER_SHORT_TP_PCT)" == "10" ]] && ok "TP 10" || bad "SCANNER_SHORT_TP_PCT=$(env_val SCANNER_SHORT_TP_PCT)"
  [[ "$(env_val SCANNER_INVALIDATION_PCT)" == "8.0" || "$(env_val SCANNER_INVALIDATION_PCT)" == "8" ]] && ok "SL 8" || bad "SCANNER_INVALIDATION_PCT=$(env_val SCANNER_INVALIDATION_PCT)"
  [[ "$(env_val BINANCE_TESTNET)" == "1" ]] && warn "BINANCE_TESTNET=1 (testnet)" || warn "BINANCE_TESTNET=$(env_val BINANCE_TESTNET) (mainnet if 0)"
  sek="$(env_val SESSION_ENC_KEY)"
  [[ ${#sek} -ge 32 ]] && ok "SESSION_ENC_KEY is at least 32 chars" || bad "SESSION_ENC_KEY must be at least 32 chars (saved login is not stored otherwise)"
  [[ -n "$(env_val BINANCE_OWNER_EMAILS)$(env_val BINANCE_OWNER_USER_IDS)" ]] && ok "owner allowlist set" || bad "BINANCE_OWNER_EMAILS empty: owner singleton :8766 has no login"
  mu="$(env_val MULTIUSER_ENABLED)"
  [[ -z "$mu" || "$mu" == "1" ]] && ok "MULTIUSER_ENABLED=${mu:-1} (APK traders get workers)" || warn "MULTIUSER_ENABLED=$mu (owner-only desk)"
  shost="$(env_val SUPERVISOR_HOST)"
  [[ "$shost" == "127.0.0.1" || "$shost" == "::1" || -z "$shost" ]] && ok "SUPERVISOR_HOST=${shost:-127.0.0.1} (loopback)" || bad "SUPERVISOR_HOST=$shost must be 127.0.0.1"
  ok "BINANCE_ROUTE_AUTH=$(env_val BINANCE_ROUTE_AUTH)"
else
  bad "$ENV_FILE missing"
fi

echo "== Data stores (must live in /var/lib/bilshenz, not the code tree)"
for k in AUTH_DATA_DIR BINANCE_SESSION_FILE SCANNER_RISK_CONFIG_PATH TRADE_HISTORY_CACHE_FILE REST_BAN_FILE BRIDGE_LOCK_FILE MULTIUSER_DATA_DIR; do
  v="$(env_val "$k")"
  if [[ "$v" == /var/lib/bilshenz/* ]]; then ok "$k=$v"; else bad "$k=${v:-unset} (run pin-live-env.sh)"; fi
done
[[ "$(stat -c %a /var/lib/bilshenz 2>/dev/null)" == "700" ]] && ok "/var/lib/bilshenz is mode 700" || bad "/var/lib/bilshenz must be mode 700"
MU_DIR="$(env_val MULTIUSER_DATA_DIR)"
if [[ -d "${MU_DIR:-/var/lib/bilshenz/multiuser}" ]]; then
  ok "multiuser dir ${MU_DIR:-/var/lib/bilshenz/multiuser}"
else
  warn "multiuser dir missing (pin-live-env.sh creates it)"
fi
AUTH_DIR="$(env_val AUTH_DATA_DIR)"
if [[ -s "$AUTH_DIR/users.json" ]]; then
  n="$("$PY" -c "import json,sys; print(len(json.load(open(sys.argv[1])).get('items', [])))" "$AUTH_DIR/users.json" 2>/dev/null)"
  ok "user accounts present ($n users in $AUTH_DIR)"
else
  warn "no users.json in ${AUTH_DIR:-AUTH_DATA_DIR}: copy /opt/bilshenz/backend/auth/data from the old server, or register again"
fi
[[ -s /var/lib/bilshenz/binance-session.json ]] && ok "saved Binance login present" || warn "no saved Binance login yet (log in from the app)"

echo "== Binance reachability from this IP"
for url in https://fapi.binance.com/fapi/v1/time https://testnet.binancefuture.com/fapi/v1/time; do
  code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$url")"
  case "$code" in
    200) ok "$url" ;;
    451|403) bad "$url returned $code: Binance blocks this region. Rebuild in Germany." ;;
    *) bad "$url returned $code" ;;
  esac
done

echo "== Market streams"
"$PY" - <<'PYCHECK'
import asyncio
import websockets

ROUTES = [
    "wss://stream.binancefuture.com/market/ws/!miniTicker@arr",
    "wss://fstream.binance.com/market/ws/!miniTicker@arr",
]


async def probe(url):
    try:
        async with websockets.connect(url, open_timeout=8, ping_interval=None, max_size=None) as ws:
            await asyncio.wait_for(ws.recv(), 10)
            print("OK  ", url)
    except Exception as e:
        print("FAIL", url, type(e).__name__)


async def main():
    for u in ROUTES:
        await probe(u)


asyncio.run(main())
PYCHECK

echo "== Clock"
skew="$("$PY" - <<'PYCLOCK'
import json, time, urllib.request
t = json.load(urllib.request.urlopen("https://fapi.binance.com/fapi/v1/time", timeout=10))["serverTime"]
print(abs(int(time.time() * 1000) - t))
PYCLOCK
)"
if [[ -n "$skew" && "$skew" -lt 1000 ]]; then ok "clock skew ${skew}ms"; else bad "clock skew ${skew:-unknown}ms"; fi

echo "== Frozen strategy"
cd "$APP_DIR/binance_trading_system/python" || exit 1
if out="$("$PY" -c "import frozen_strategy as f; s=f.assert_frozen_contract(); print(s.get('strategy_id'), s.get('strategy_variant'), s['tp']['short_pct'], s['recovery']['invalidation_pct'])")"; then
  ok "frozen contract $out"
else
  bad "frozen contract"
fi

echo "== Supervisor (loopback only; optional until start-services.sh)"
if curl -fsS --max-time 4 http://127.0.0.1:8770/health >/dev/null 2>&1; then
  ok "supervisor http://127.0.0.1:8770/health"
else
  warn "supervisor not answering yet (start-services.sh starts it)"
fi

echo "== Firewall"
if command -v ufw >/dev/null; then
  for p in 22 443; do
    ufw status | grep -qE "^$p/tcp +ALLOW" && ok "ufw allows $p" || bad "ufw does not allow $p"
  done
  for p in 8766 8791 8770; do
    if ufw status | grep -qE "^$p(/tcp)? +ALLOW"; then bad "ufw publishes $p (must stay private)"; else ok "ufw keeps $p private"; fi
  done
else
  warn "ufw not installed"
fi

echo "== HTTPS"
pub="$(env_val PUBLIC_URL)"
if [[ "$pub" == https://* ]]; then
  code="$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$pub/download")"
  [[ "$code" == "200" ]] && ok "$pub answers with a valid certificate" || warn "$pub returned ${code:-nothing} (desk-api down or certificate pending)"
else
  bad "PUBLIC_URL not set: run https-caddy.sh"
fi
[[ "$(env_val BINANCE_ROUTE_AUTH)" == "owner_jwt" ]] && ok "BINANCE_ROUTE_AUTH=owner_jwt" || bad "BINANCE_ROUTE_AUTH must be owner_jwt (desk key is inside the APK)"

echo
if [[ $fail -eq 0 ]]; then echo "PREFLIGHT PASSED"; else echo "PREFLIGHT FAILED"; fi
exit $fail
