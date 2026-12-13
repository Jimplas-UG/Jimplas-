#!/usr/bin/env bash
# Fill /etc/bilshenz.env on a fresh server. Run it YOURSELF in an SSH session (it asks for the Binance key
# with hidden input, so the key never goes through chat, git or the PC).
#   sudo bash /opt/bilshenz/deploy/contabo/setup-secrets.sh you@example.com                 # asks for the Binance key
#   sudo bash /opt/bilshenz/deploy/contabo/setup-secrets.sh you@example.com --skip-binance  # add the key later
# - Generates BRIDGE_TOKEN, DESK_API_KEY, AUTH_JWT_SECRET, SESSION_ENC_KEY, SANDBOX_WEBHOOK_SECRET when empty.
# - Sets the owner (BINANCE_OWNER_EMAILS), billing admin and subscription exemption to that email.
# - Asks for the Binance API key/secret and testnet or mainnet. Prints no secret values.
set -euo pipefail
ENV_FILE=/etc/bilshenz.env
OWNER="${1:-}"
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE (run install-contabo.sh first)"; exit 1; }
[[ "$OWNER" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] || { echo "Usage: setup-secrets.sh OWNER_EMAIL"; exit 1; }
chmod 600 "$ENV_FILE"

get() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- || true; }
put() {
  local k="$1" v="$2" tmp
  tmp="$(mktemp)"
  grep -vE "^$k=" "$ENV_FILE" > "$tmp" || true
  printf '%s=%s\n' "$k" "$v" >> "$tmp"
  cat "$tmp" > "$ENV_FILE"
  rm -f "$tmp"
}
gen_if_empty() {
  local k="$1" bytes="$2"
  if [[ -z "$(get "$k")" ]]; then put "$k" "$(openssl rand -hex "$bytes")"; echo "generated $k"; else echo "kept      $k"; fi
}

gen_if_empty BRIDGE_TOKEN 24
gen_if_empty DESK_API_KEY 24
gen_if_empty AUTH_JWT_SECRET 32
gen_if_empty SESSION_ENC_KEY 32
gen_if_empty SANDBOX_WEBHOOK_SECRET 24
put PRODUCTION_MODE 1
put BINANCE_OWNER_EMAILS "$OWNER"
put ADMIN_EMAILS "$OWNER"
put SUBSCRIPTION_EXEMPT_EMAILS "$OWNER"
echo "owner/admin set"

if [[ "${2:-}" == "--skip-binance" ]]; then
  echo "skipped   Binance key (run again later without --skip-binance to add it)"
elif [[ -n "$(get BINANCE_API_KEY)" && "${2:-}" != "--new-key" ]]; then
  echo "kept      BINANCE_API_KEY (pass --new-key as 2nd argument to replace it)"
else
  echo
  echo "Binance API key: futures enabled, WITHDRAWALS OFF, IP allow-list = this server's IP."
  read -r -s -p "Paste Binance API key (hidden): " K; echo
  read -r -s -p "Paste Binance API secret (hidden): " S; echo
  [[ ${#K} -ge 32 && ${#S} -ge 32 ]] || { echo "Key/secret look too short; nothing saved."; exit 1; }
  read -r -p "Testnet or mainnet? [testnet/mainnet]: " NET
  case "$NET" in
    testnet) put BINANCE_TESTNET 1 ;;
    mainnet) put BINANCE_TESTNET 0 ;;
    *) echo "Type testnet or mainnet; nothing saved."; exit 1 ;;
  esac
  put BINANCE_API_KEY "$K"
  put BINANCE_API_SECRET "$S"
  unset K S
  echo "saved Binance key ($NET)"
fi

bash /opt/bilshenz/deploy/contabo/pin-live-env.sh >/dev/null
echo "Done. Trading is still off. Next: sudo bash /opt/bilshenz/deploy/contabo/preflight.sh"
