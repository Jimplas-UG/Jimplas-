#!/usr/bin/env bash
# Install Bilshenz on a Contabo Ubuntu 24.04 VPS from a bundle tarball.
# Installs and tests only: it does not start the bot, and trading stays off.
#
#   sudo bash install-contabo.sh /root/bilshenz-contabo-XXXX.tar.gz
set -euo pipefail

BUNDLE="${1:-}"
APP_DIR="/opt/bilshenz"
ENV_FILE="/etc/bilshenz.env"
STATE_DIR="/var/lib/bilshenz"
LOG_DIR="/var/log/bilshenz"

[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
[[ -f "$BUNDLE" ]] || { echo "Usage: sudo bash install-contabo.sh <bundle.tar.gz>"; exit 1; }
for svc in bilshenz-binance-api bilshenz-desk-api bilshenz-multiuser-supervisor; do
  if systemctl is-active --quiet "$svc" 2>/dev/null; then
    echo "$svc is running. Stop it first:"
    echo "  sudo systemctl stop bilshenz-binance-api bilshenz-desk-api bilshenz-multiuser-supervisor"
    exit 1
  fi
done

echo "==> Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates python3 python3-venv python3-pip \
  ufw logrotate chrony
if ! command -v node >/dev/null || [[ "$(node -v)" != v20* ]]; then
  curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
  apt-get install -y -qq nodejs
fi

echo "==> Code"
mkdir -p "$APP_DIR" "$STATE_DIR" "$STATE_DIR/auth" "$STATE_DIR/multiuser" "$LOG_DIR"
chmod 700 "$STATE_DIR" "$STATE_DIR/auth" "$STATE_DIR/multiuser"
tar -xzf "$BUNDLE" -C "$APP_DIR"
find "$APP_DIR/deploy" -type f \( -name '*.sh' -o -name '*.service' -o -name '*.timer' -o -name '*.template' \) \
  -exec sed -i 's/\r$//' {} +
chmod +x "$APP_DIR/deploy/contabo/"*.sh "$APP_DIR/deploy/ubuntu/healthcheck.sh" 2>/dev/null || true

echo "==> Python"
cd "$APP_DIR/binance_trading_system/python"
python3 -m venv .venv
.venv/bin/pip install -q -U pip
.venv/bin/pip install -q -r requirements.txt pytest

echo "==> Node"
cd "$APP_DIR/backend"
npm ci --no-audit --no-fund 2>/dev/null || npm install --no-audit --no-fund

echo "==> Environment"
if [[ ! -f "$ENV_FILE" ]]; then
  install -m 600 "$APP_DIR/deploy/contabo/bilshenz.env.template" "$ENV_FILE"
  echo "Created $ENV_FILE from the template. Fill secrets, or copy the old server's file then pin-live-env."
fi
bash "$APP_DIR/deploy/contabo/pin-live-env.sh"

echo "==> Firewall + HTTPS"
# Only 22, 80, 443 are public. Phones reach desk-api through Caddy (HTTPS). Raw 8766 / 8791 / 8770 /
# 18701+ stay closed: the bridge token and desk key must never be the only thing guarding the account.
ufw allow 22/tcp
ufw --force enable
bash "$APP_DIR/deploy/contabo/https-caddy.sh" "${PUBLIC_HOST:-}"


echo "==> Log retention"
cat > /etc/logrotate.d/bilshenz <<'ROTATE'
/var/log/bilshenz/*.log {
  daily
  rotate 180
  compress
  delaycompress
  missingok
  notifempty
  copytruncate
}
ROTATE

echo "==> systemd"
cp -f "$APP_DIR/deploy/systemd/bilshenz-binance-api.service" /etc/systemd/system/
cp -f "$APP_DIR/deploy/systemd/bilshenz-desk-api.service" /etc/systemd/system/
cp -f "$APP_DIR/deploy/systemd/bilshenz-multiuser-supervisor.service" /etc/systemd/system/
cp -f "$APP_DIR/deploy/contabo/bilshenz-watchdog.service" "$APP_DIR/deploy/contabo/bilshenz-watchdog.timer" /etc/systemd/system/
cp -f "$APP_DIR/deploy/contabo/bilshenz-backup.service" "$APP_DIR/deploy/contabo/bilshenz-backup.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable bilshenz-binance-api bilshenz-desk-api bilshenz-multiuser-supervisor >/dev/null

echo "==> Release gate"
cd "$APP_DIR/binance_trading_system/python"
.venv/bin/python run_all_tests.py > "$LOG_DIR/install-tests.log" 2>&1 || {
  echo "TESTS FAILED. See $LOG_DIR/install-tests.log. Do not start the bot."
  exit 1
}
tail -1 "$LOG_DIR/install-tests.log"

systemctl enable --now bilshenz-watchdog.timer >/dev/null
systemctl enable --now bilshenz-backup.timer >/dev/null

cat <<'NEXT'

INSTALL OK. The bot is not running and trading is off.
Next (see deploy/contabo/README.md):
  1. sudo bash /opt/bilshenz/deploy/contabo/setup-secrets.sh YOUR_APP_EMAIL
  2. sudo bash /opt/bilshenz/deploy/contabo/start-services.sh
  3. sudo bash /opt/bilshenz/deploy/contabo/preflight.sh
  4. sudo bash /opt/bilshenz/deploy/contabo/build-apk.sh
NEXT
