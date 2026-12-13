#!/usr/bin/env bash
# Force live band_20_40 knobs and trading-off on /etc/bilshenz.env.
# Keeps secrets and BINANCE_TESTNET as they are. Prints no secret values.
#   sudo bash pin-live-env.sh
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/bilshenz.env}"
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE"; exit 1; }

chmod 600 "$ENV_FILE"
sed -i 's/\r$//' "$ENV_FILE"

pin() {
  local k="$1" v="$2"
  if grep -q "^${k}=" "$ENV_FILE"; then
    sed -i "s|^${k}=.*|${k}=${v}|" "$ENV_FILE"
  else
    echo "${k}=${v}" >> "$ENV_FILE"
  fi
}

pin_default() {  # set only when the key is missing, never overwrite an operator value
  local k="$1" v="$2"
  grep -q "^${k}=" "$ENV_FILE" || echo "${k}=${v}" >> "$ENV_FILE"
}

# Paths: every data store lives in /var/lib/bilshenz, outside the code tree /opt/bilshenz,
# so redeploys never touch it and one tarball of /var/lib/bilshenz backs up everything.
STATE_DIR=/var/lib/bilshenz
pin REST_BAN_FILE $STATE_DIR/rest-ban.json
pin TRADE_HISTORY_CACHE_FILE $STATE_DIR/trade-history-cache.json
pin BINANCE_SESSION_FILE $STATE_DIR/binance-session.json
pin SCANNER_RISK_CONFIG_PATH $STATE_DIR/scanner-risk.json
pin BRIDGE_LOCK_FILE $STATE_DIR/bilshenz-bridge.lock
pin AUTH_DATA_DIR $STATE_DIR/auth
pin MULTIUSER_DATA_DIR $STATE_DIR/multiuser

# User accounts (users.json, refresh tokens) used to default to /opt/bilshenz/backend/auth/data.
# Move them into the state dir once; the old copy is left in place as a backup.
install -d -m 700 "$STATE_DIR" "$STATE_DIR/auth" "$STATE_DIR/multiuser"
OLD_AUTH=/opt/bilshenz/backend/auth/data
if [[ ! -s "$STATE_DIR/auth/users.json" && -s "$OLD_AUTH/users.json" ]]; then
  cp -a "$OLD_AUTH"/*.json "$STATE_DIR/auth/"
  chmod 600 "$STATE_DIR/auth/"*.json
  echo "MOVED user accounts $OLD_AUTH -> $STATE_DIR/auth"
fi

# Phase 0 security (docs/multi-user/02-PHASE0-ROLLOUT.md). Defaults only; owner email is yours to set.
# Strict: the desk key is built into the APK, so it must never open Binance routes.
pin BINANCE_ROUTE_AUTH owner_jwt
pin_default BINANCE_REQUIRE_IP_RESTRICT 0
pin_default BINANCE_OWNER_EMAILS ""
pin_default SUBSCRIPTIONS_ENFORCED 0
pin_default PAYMENTS_LIVE_ENABLED 0
pin_default PAYMENTS_PROVIDER sandbox
pin_default USDT_PAYMENTS_PROVIDER sandbox
pin LOG_DIR /var/log/bilshenz
pin HOST 127.0.0.1   # bridge is reached only through desk-api / Caddy
pin PORT 8766
pin DESK_API_PORT 8791
pin SUPERVISOR_HOST 127.0.0.1
pin SUPERVISOR_PORT 8770
pin SUPERVISOR_URL http://127.0.0.1:8770
pin MULTIUSER_PORT_BASE 18701
pin_default MULTIUSER_ENABLED 1
pin_default MULTIUSER_MAX_WORKERS 8

# Trading stays off until arm-trading.sh on
pin SCANNER_EXEC 0
pin SCANNER_ENABLED 1

# Live contract (operator-ordered Nov 25 2026)
pin SCANNER_VARIANT band_20_40
pin SCANNER_RECOVERY_HEDGES 0
pin SCANNER_SHORT_TP_PCT 10.0
pin SCANNER_INVALIDATION_PCT 8.0
pin SCANNER_MIN_24H_PCT 20
pin SCANNER_MAX_24H_PCT 40
pin SCANNER_MIN_QUOTE_VOL_24H 15000000
pin SCANNER_GAIN_PCT 5.0
pin SCANNER_RETRACE_PCT 0.7
pin SCANNER_SMART_EXIT_PCT 6.0
pin SCANNER_SHORT_PARTITION_PCT 50
pin SCANNER_LONG1_PARTITION_PCT 40
pin SCANNER_LONG2_PARTITION_PCT 40
pin SCANNER_HEDGED_MAX_HOLD_MS 0
pin STRATEGY_FREEZE 1

echo "PINNED $ENV_FILE SCANNER_EXEC=0 variant=band_20_40 TP10 SL8 24h 20-40 hedges=0"
grep -E '^(SCANNER_EXEC|SCANNER_VARIANT|SCANNER_RECOVERY_HEDGES|SCANNER_SHORT_TP_PCT|SCANNER_INVALIDATION_PCT|SCANNER_MIN_24H_PCT|SCANNER_MAX_24H_PCT|BINANCE_TESTNET)=' "$ENV_FILE"
