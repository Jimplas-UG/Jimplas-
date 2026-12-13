#!/usr/bin/env bash
set -euo pipefail
systemctl restart bilshenz-binance-api bilshenz-multiuser-supervisor bilshenz-desk-api
echo "Restarted binance-api + supervisor + desk-api."
