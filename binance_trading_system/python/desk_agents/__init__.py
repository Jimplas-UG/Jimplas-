"""Desk agents — independent monitors that run beside the trading bridge (systemd timers).

  edge_auditor       daily   live results vs the tick-backtest forecast → keep / fix / kill verdict
  execution_quality  hourly  slippage, latency, failed entries, TP placement, stop overshoot
  reconciler         5 min   bot state vs exchange: positions, TP orders, history, balance
  risk_guardian      1 min   hard limits; halts NEW entries (exits always run); only the operator resumes

They read the bridge over localhost HTTP and its log; the only thing any agent writes that the
bot obeys is the guardian's halt file. None of them can open, close or resize a position.
"""
