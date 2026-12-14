#!/usr/bin/env bash
# Desk agents control (operator / CEO).
#   sudo bash desk-agents.sh status                 one-screen summary of all 4 agents + halt state
#   sudo bash desk-agents.sh report [agent]         today's markdown report(s)
#   sudo bash desk-agents.sh alerts [N]             last N alerts (default 20)
#   sudo bash desk-agents.sh run <agent>            run one agent now (risk_guardian|reconciler|execution_quality|edge_auditor|strategy_sentinel)
#   sudo bash desk-agents.sh approve "note"         lock the current strategy/settings/code as approved (sentinel baseline)
#   sudo bash desk-agents.sh halt "reason"          stop NEW entries now (exits keep running)
#   sudo bash desk-agents.sh resume [--reset-peak] [--ack-day] [--reset-streak]
#   sudo bash desk-agents.sh baseline               rewrite the edge auditor's backtest forecast
#   sudo bash desk-agents.sh timers                 timer schedule / last runs
#   sudo bash desk-agents.sh ack "note"             execution issues fixed: grade only entries from now on
#   sudo bash desk-agents.sh telegram-setup         connect your Telegram bot (token prompt is hidden)
#   sudo bash desk-agents.sh telegram-test          send a test alert
#   sudo bash desk-agents.sh telegram-off           stop the Telegram bot service
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
PY=/opt/bilshenz/binance_trading_system/python
VENV=$PY/.venv/bin/python
DIR=/var/lib/bilshenz/agents
set -a; . /etc/bilshenz.env; set +a
cd "$PY"
cmd="${1:-status}"; shift || true
case "$cmd" in
  status)
    "$VENV" - <<'PYEOF'
import json
from desk_agents import common as C
b = C.status_bundle()
g = b["guard"]
print("ENTRIES:", "HALTED — " + str(g.get("reason")) + f" (since {g.get('since')})" if g.get("halted") else "allowed")
if g.get("symbol_blocks"): print("BLOCKED COINS:", ", ".join(g["symbol_blocks"]))
for a in C.AGENTS:
    r = b["reports"].get(a) or {}
    print(f"{a:18} {str(r.get('status','—')):15} {r.get('ts','never')}  {r.get('headline','')}")
print("\nlast alerts:")
for x in b["alerts"][:8]:
    print(f"  {x['ts']} {x['severity']:8} {x['agent']}/{x['code']}: {x['message'][:140]}")
PYEOF
    ;;
  report)
    d="$DIR/reports/$(date -u +%F)"
    if [[ -n "${1:-}" ]]; then cat "$d/$1.md"; else for f in "$d"/*.md; do cat "$f"; echo; done; fi ;;
  alerts) tail -n "${1:-20}" "$DIR/alerts.jsonl" 2>/dev/null || echo "no alerts" ;;
  run) "$VENV" -m "desk_agents.${1:?agent}" run; bash "$0" status ;;
  halt) "$VENV" -m desk_agents.risk_guardian halt "${1:?reason}" ;;
  resume) "$VENV" -m desk_agents.risk_guardian resume "$@" ;;
  baseline) "$VENV" -m desk_agents.make_baseline ;;
  approve) "$VENV" -m desk_agents.strategy_sentinel approve "${1:?note}"; bash "$0" status ;;
  timers) systemctl list-timers 'bilshenz-agent-*' --all --no-pager ;;
  telegram-setup)
    "$VENV" -m desk_agents.telegram_bot setup
    install -m 644 /opt/bilshenz/deploy/contabo/agents/bilshenz-telegram-bot.service /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now bilshenz-telegram-bot.service
    systemctl restart bilshenz-telegram-bot.service
    sleep 2; systemctl is-active bilshenz-telegram-bot.service ;;
  ack) "$VENV" -m desk_agents.execution_quality ack "${1:-fixed}"; bash "$0" status ;;
  telegram-test) "$VENV" -m desk_agents.telegram_bot test ;;
  telegram-off) systemctl disable --now bilshenz-telegram-bot.service ;;
  *) sed -n 2,16p "$0"; exit 1 ;;
esac
