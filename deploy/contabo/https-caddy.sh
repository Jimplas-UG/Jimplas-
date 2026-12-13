#!/usr/bin/env bash
# HTTPS in front of desk-api. Caddy gets a free Let's Encrypt certificate for <ip-with-dashes>.sslip.io,
# so no domain purchase is needed. Phones use https://HOST and https://HOST/v1/binance (wss:// for streams).
# Raw ports 8766 / 8791 / 8770 stay closed to the internet; only 22, 80 and 443 are open.
#
#   sudo bash https-caddy.sh                # host from this server's public IPv4
#   sudo bash https-caddy.sh my.domain.com  # your own domain (A record -> this server)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }

HOST="${1:-}"
if [[ -z "$HOST" ]]; then
  IP="$(curl -4 -fsS --max-time 10 https://api.ipify.org)"
  [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Could not detect public IPv4"; exit 1; }
  HOST="${IP//./-}.sslip.io"
fi

if ! command -v caddy >/dev/null; then
  apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https gnupg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy
fi

cat > /etc/caddy/Caddyfile <<CADDY
$HOST {
	encode gzip
	reverse_proxy 127.0.0.1:8791
	log {
		output file /var/log/caddy/bilshenz.log {
			roll_size 20mb
			roll_keep 10
		}
	}
}
CADDY
mkdir -p /var/log/caddy
chown caddy:caddy /var/log/caddy 2>/dev/null || true

ufw allow 22/tcp >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
for p in 8766 8791 8770; do
  ufw delete allow "$p/tcp" >/dev/null 2>&1 || true
done
ufw --force enable >/dev/null

systemctl enable caddy >/dev/null
systemctl reload caddy 2>/dev/null || systemctl restart caddy

ENV_FILE=/etc/bilshenz.env
if [[ -f "$ENV_FILE" ]]; then
  if grep -q '^PUBLIC_URL=' "$ENV_FILE"; then
    sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=https://$HOST|" "$ENV_FILE"
  else
    echo "PUBLIC_URL=https://$HOST" >> "$ENV_FILE"
  fi
fi

echo "HTTPS host: https://$HOST"
echo "App desk URL:    https://$HOST"
echo "App Binance URL: https://$HOST/v1/binance"
echo "Certificate is issued in the background; check: curl -sS https://$HOST/health"
ufw status | sed -n '1,20p'
