#!/usr/bin/env bash
# Build the release APK on this Contabo server and publish it at https://HOST/download.
# URLs come from PUBLIC_URL (set by https-caddy.sh). The desk key is read from /etc/bilshenz.env at
# build time — never committed. BRIDGE_TOKEN is NOT put in the app (phones only use the desk proxy).
#   sudo bash /opt/bilshenz/deploy/contabo/build-apk.sh      (20-40 min the first time)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
APP_DIR=/opt/bilshenz
FRONTEND="$APP_DIR/frontend"
DIST="$FRONTEND/dist"
SDK=/opt/android-sdk
LOG=/var/log/bilshenz/apk-build.log

env_val() { grep -E "^$1=" /etc/bilshenz.env | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'"; }
PUBLIC_URL="$(env_val PUBLIC_URL)"
DESK_KEY="$(env_val DESK_API_KEY)"
[[ "$PUBLIC_URL" == https://* ]] || { echo "PUBLIC_URL missing: run https-caddy.sh first"; exit 1; }
[[ -d "$FRONTEND" ]] || { echo "$FRONTEND missing: the bundle must include frontend/"; exit 1; }

mkdir -p "$DIST" /var/log/bilshenz
echo "Building APK for $PUBLIC_URL — log: $LOG"
exec > >(tee -a "$LOG") 2>&1
echo "=== Contabo APK build $(date -Is) ==="

if [[ ! -x "$SDK/cmdline-tools/latest/bin/sdkmanager" ]]; then
  apt-get update -qq
  apt-get install -y -qq openjdk-17-jdk-headless wget unzip
  TMP="$(mktemp -d)"
  wget -q https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip -O "$TMP/c.zip"
  unzip -q "$TMP/c.zip" -d "$TMP"
  mkdir -p "$SDK/cmdline-tools/latest"
  mv "$TMP"/cmdline-tools/* "$SDK/cmdline-tools/latest/"
  rm -rf "$TMP"
fi
export ANDROID_HOME="$SDK" ANDROID_SDK_ROOT="$SDK"
export PATH="$SDK/cmdline-tools/latest/bin:$SDK/platform-tools:$PATH"
yes | sdkmanager --licenses >/dev/null || true
sdkmanager "platform-tools" "platforms;android-35" "build-tools;35.0.0" >/dev/null
export JAVA_HOME="$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")"

cd "$FRONTEND"
umask 077
cat > .env <<EOF
EXPO_PUBLIC_DESK_API_URL=$PUBLIC_URL
EXPO_PUBLIC_BINANCE_API_URL=$PUBLIC_URL/v1/binance
EXPO_PUBLIC_DESK_API_KEY=$DESK_KEY
EXPO_PUBLIC_DESK_REMOTE=1
EXPO_PUBLIC_BROKER_MODE=binance
EOF
umask 022
export EXPO_PUBLIC_DESK_API_URL="$PUBLIC_URL" EXPO_PUBLIC_BINANCE_API_URL="$PUBLIC_URL/v1/binance"
export EXPO_PUBLIC_DESK_API_KEY="$DESK_KEY" EXPO_PUBLIC_DESK_REMOTE=1 EXPO_PUBLIC_BROKER_MODE=binance
unset EXPO_PUBLIC_BRIDGE_TOKEN BRIDGE_TOKEN
export NODE_ENV=production BABEL_ENV=production

npm ci --no-audit --no-fund 2>/dev/null || npm install --no-audit --no-fund
rm -rf android .expo
npx expo prebuild --platform android --non-interactive --clean

cd android
chmod +x gradlew
export GRADLE_OPTS="-Xmx3g -XX:MaxMetaspaceSize=768m -Dorg.gradle.daemon=false"
./gradlew assembleRelease --no-daemon --max-workers=2

APK_SRC="$(find app/build/outputs/apk/release -name '*.apk' | head -1)"
[[ -n "$APK_SRC" ]] || { echo "APK not produced"; exit 1; }
cp -f "$APK_SRC" "$DIST/bilshenz.apk"
cp -f "$APK_SRC" "$DIST/bilshenz-release.apk"
SHA="$(sha256sum "$DIST/bilshenz.apk" | cut -d' ' -f1)"
GIT="$(cat "$APP_DIR/BUNDLE_SHA" 2>/dev/null | tr -d '\n' || echo unknown)"
VNAME="$(grep -oP "APP_VERSION = '\K[^']+" "$FRONTEND/app.config.js")"
VCODE="$(grep -oP 'VERSION_CODE = \K[0-9]+' "$FRONTEND/app.config.js")"
cp -f "$APK_SRC" "$DIST/bilshenz-v$VCODE.apk"
cat > "$DIST/release-manifest.json" <<EOF
{"apkFile":"bilshenz-v$VCODE.apk","versionName":"$VNAME","versionCode":$VCODE,"sha256":"$SHA","gitShort":"$GIT","buildTime":"$(date -Is)","deskUrl":"$PUBLIC_URL"}
EOF
rm -f "$FRONTEND/.env"
echo "APK_BUILD_OK  v$VNAME ($VCODE)  $PUBLIC_URL/download/bilshenz-v$VCODE.apk  sha256=$SHA"
