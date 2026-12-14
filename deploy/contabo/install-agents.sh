#!/usr/bin/env bash
# Install / update the 5 desk agents (systemd timers). Safe to re-run.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
SRC=/opt/bilshenz/deploy/contabo/agents
PY=/opt/bilshenz/binance_trading_system/python
install -d -m 700 /var/lib/bilshenz/agents
touch /var/log/bilshenz/agents.log
cp -f "$SRC"/bilshenz-agent@.service "$SRC"/bilshenz-agent-*.timer /etc/systemd/system/
systemctl daemon-reload
set -a; . /etc/bilshenz.env; set +a
cd "$PY"
[[ -f /var/lib/bilshenz/agents/baseline.json ]] || .venv/bin/python -m desk_agents.make_baseline
.venv/bin/python test_desk_agents.py
for a in reconciler risk_guardian execution_quality edge_auditor strategy_sentinel; do
  systemctl start "bilshenz-agent@$a.service" || echo "first run of $a returned non-zero (see journalctl -u bilshenz-agent@$a)"
done
for t in risk reconciler execq edge sentinel; do systemctl enable --now "bilshenz-agent-$t.timer"; done
systemctl list-timers 'bilshenz-agent-*' --no-pager
bash /opt/bilshenz/deploy/contabo/desk-agents.sh status
