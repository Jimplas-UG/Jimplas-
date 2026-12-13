#!/usr/bin/env bash
# Publish an over-the-air (OTA) app update: phones with the same runtimeVersion pick it up on next open.
# Only JS/asset changes go out this way. Native changes (new native modules, permissions, app.config
# plugins, RUNTIME_VERSION bump) need a new APK via build-apk.sh.
#   sudo bash /opt/bilshenz/deploy/contabo/publish-update.sh            publish current frontend/
#   sudo bash /opt/bilshenz/deploy/contabo/publish-update.sh --list     show published updates
#   sudo bash /opt/bilshenz/deploy/contabo/publish-update.sh --rollback remove the newest update
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
APP_DIR=/opt/bilshenz
FRONTEND="$APP_DIR/frontend"
OTA_DIR=/var/lib/bilshenz/ota
KEEP=10

RV="$(grep -oP "RUNTIME_VERSION = '\K[^']+" "$FRONTEND/app.config.js")"
[[ -n "$RV" ]] || { echo "RUNTIME_VERSION not found in app.config.js"; exit 1; }
BASE="$OTA_DIR/$RV"

case "${1:-}" in
  --list) ls -1 "$BASE" 2>/dev/null | sort -n | while read -r d; do echo "$d  $(date -d @"$((d/1000))" -Is)  $(cat "$BASE/$d/NOTE" 2>/dev/null)"; done; exit 0 ;;
  --rollback)
    LAST="$(ls -1 "$BASE" 2>/dev/null | sort -n | tail -1)"
    [[ -n "$LAST" ]] || { echo "nothing to roll back"; exit 1; }
    rm -rf "${BASE:?}/$LAST"; echo "ROLLED_BACK $LAST (phones get the previous update / APK bundle on next open)"; exit 0 ;;
esac
NOTE="${1:-}"

env_val() { grep -E "^$1=" /etc/bilshenz.env | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'"; }
PUBLIC_URL="$(env_val PUBLIC_URL)"
DESK_KEY="$(env_val DESK_API_KEY)"
[[ "$PUBLIC_URL" == https://* ]] || { echo "PUBLIC_URL missing"; exit 1; }

cd "$FRONTEND"
export EXPO_PUBLIC_DESK_API_URL="$PUBLIC_URL" EXPO_PUBLIC_BINANCE_API_URL="$PUBLIC_URL/v1/binance"
export EXPO_PUBLIC_DESK_API_KEY="$DESK_KEY" EXPO_PUBLIC_DESK_REMOTE=1 EXPO_PUBLIC_BROKER_MODE=binance
unset EXPO_PUBLIC_BRIDGE_TOKEN BRIDGE_TOKEN
export NODE_ENV=production BABEL_ENV=production
[[ -d node_modules/expo-updates ]] || npm ci --no-audit --no-fund 2>/dev/null || npm install --no-audit --no-fund

STAMP="$(date +%s%3N)"
OUT="$BASE/$STAMP"
TMP="$(mktemp -d)"
npx expo export --platform android --output-dir "$TMP/dist" --clear >/dev/null
npx expo config --json --type public > "$TMP/dist/expoConfig.json"
[[ -f "$TMP/dist/metadata.json" ]] || { echo "export produced no metadata.json"; rm -rf "$TMP"; exit 1; }
mkdir -p "$BASE"
mv "$TMP/dist" "$OUT"
rm -rf "$TMP"
GIT="$(cat "$APP_DIR/BUNDLE_SHA" 2>/dev/null | tr -d '\n' || true)"
echo "${NOTE:-update} ${GIT}" > "$OUT/NOTE"
chown -R bilshenz:bilshenz "$OTA_DIR" 2>/dev/null || true

# keep the newest $KEEP
ls -1 "$BASE" | sort -n | head -n -"$KEEP" | while read -r old; do rm -rf "${BASE:?}/$old"; done

CODE="$(curl -s -o /dev/null -w '%{http_code}' -H 'expo-platform: android' -H "expo-runtime-version: $RV" \
  -H 'expo-protocol-version: 1' "$PUBLIC_URL/v1/updates/manifest")"
echo "OTA_PUBLISHED runtime=$RV update=$STAMP manifest_http=$CODE"
