"""Telegram desk bot — operator commands from the phone + daily CEO brief.

Agents already PUSH alerts via common.alert(). This service adds the other direction:
    /status   all 5 agents + entries allowed/halted + balance
    /pnl      today's P&L (UTC day) and open positions
    /trades   last closed round trips
    /alerts   last alerts
    /report <agent>   one agent's full report
    /halt <reason>    stop NEW entries now (exits keep running)
    /resume           asks for confirmation → /resume confirm [day|peak|streak]
    /brief    CEO brief now
    /views    each agent's view + recommendation
    /help

Only the chat in TELEGRAM_CHAT_ID is answered; everything else is ignored and logged.

    python -m desk_agents.telegram_bot run      long-poll loop (systemd service)
    python -m desk_agents.telegram_bot setup    one-time: token (hidden prompt) → chat id → /etc/bilshenz.env
    python -m desk_agents.telegram_bot test     send a test message
    python -m desk_agents.telegram_bot brief    send the CEO brief now
"""
from __future__ import annotations

import calendar
import contextlib
import io
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import common as C

log = logging.getLogger("desk_agents.telegram")
AGENT = "telegram_bot"
ENV_FILE = os.environ.get("BILSHENZ_ENV_FILE", "/etc/bilshenz.env")


class TelegramError(Exception):
    pass


def _token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def _chat() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def api(method: str, params: dict[str, Any] | None = None, *, token: str | None = None, timeout: float = 15.0) -> Any:
    tok = token or _token()
    if not tok:
        raise TelegramError("TELEGRAM_BOT_TOKEN not set")
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode("utf-8")).get("description")
        except Exception:  # noqa: BLE001
            desc = None
        raise TelegramError(f"HTTP {e.code}: {desc or e.reason}") from None
    except Exception as e:  # noqa: BLE001
        # never let the token leak into logs through a URL in the message
        raise TelegramError(type(e).__name__) from None
    if not body.get("ok"):
        raise TelegramError(str(body.get("description") or "telegram error"))
    return body.get("result")


def send(text: str, chat: str | None = None) -> None:
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [""]
    for c in chunks:
        api("sendMessage", {"chat_id": chat or _chat(), "text": c, "disable_web_page_preview": "true"})


# ---------- views ----------

def _money(x: Any) -> str:
    try:
        return f"{float(x):+.2f}"
    except (TypeError, ValueError):
        return "—"


def _iso_epoch(ts: Any) -> float:
    try:
        return float(calendar.timegm(time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 0.0


def view_status() -> str:
    b = C.status_bundle()
    g = b["guard"]
    lines = []
    if g.get("halted"):
        lines.append(f"⛔ ENTRIES HALTED — {g.get('reason')} (since {g.get('since')})")
    else:
        lines.append("✅ Entries allowed")
    if g.get("symbol_blocks"):
        lines.append("Blocked coins: " + ", ".join(g["symbol_blocks"]))
    try:
        st = C.bridge_get("/api/status", timeout=10)
        a = st.get("account") or {}
        lines.append(
            f"Mode {st.get('mode')} · exec {'ON' if st.get('can_execute') else 'OFF'}"
            + (f" ({st.get('exec_block')})" if st.get("exec_block") else "")
        )
        if a:
            lines.append(f"Balance {float(a.get('balance') or 0):.2f} · floating {_money(a.get('profit'))}")
    except C.BridgeError as e:
        lines.append(f"⚠️ bridge: {e}")
    lines.append("")
    icon = {"OK": "🟢", "WARN": "🟠", "CRITICAL": "🔴", "HALTED": "⛔", "KILL": "🔴"}
    for name in C.AGENTS:
        r = b["reports"].get(name) or {}
        s = str(r.get("status") or "—")
        lines.append(f"{icon.get(s, '🔵')} {name}: {r.get('headline') or s}")
    return "\n".join(lines)


def view_pnl() -> str:
    lines = []
    day = C.utc_day()
    try:
        cal = C.bridge_get("/api/trade-calendar", timeout=15)
        days = cal.get("days") or []
        row = next((d for d in days if str(d.get("date")) == day), None)
        if row:
            lines.append(
                f"Today {day} (UTC): net {_money(row.get('pnl'))} · gross {_money(row.get('gross'))} · "
                f"fees {_money(row.get('fees'))} · {row.get('trades', 0)} trades"
            )
        else:
            lines.append(f"Today {day} (UTC): no closed trades")
        pos = C.bridge_get("/api/positions", timeout=15).get("positions") or []
        if pos:
            lines.append("Open:")
            for p in pos:
                lines.append(
                    f"  {p.get('symbol')} {p.get('leg') or p.get('type')} {p.get('volume')} @ "
                    f"{p.get('price_open') or p.get('entry')} · float {_money(p.get('profit'))}"
                )
        else:
            lines.append("No open positions")
    except C.BridgeError as e:
        lines.append(f"⚠️ bridge: {e}")
    return "\n".join(lines)


def view_trades(n: int = 8) -> str:
    led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
    trips = [t for t in (led.get("trips") or {}).values() if t.get("status") == "closed"]
    trips.sort(key=lambda t: t.get("exit_ms") or 0, reverse=True)
    if not trips:
        return "No closed trades in the ledger yet."
    out = [f"Last {min(n, len(trips))} closed trades:"]
    for t in trips[:n]:
        ts = time.strftime("%m-%d %H:%M", time.gmtime((t.get("exit_ms") or 0) / 1000))
        out.append(
            f"{'🟢' if float(t.get('net') or 0) > 0 else '🔴'} {ts}Z {t.get('symbol')} {t.get('leg')} "
            f"net {_money(t.get('net'))} ({float(t.get('ret_pct') or 0):+.2f}%) {t.get('reason') or ''} [{t.get('mode')}]"
        )
    return "\n".join(out)


def view_alerts(n: int = 10) -> str:
    rows = C.recent_alerts(n)
    if not rows:
        return "No alerts."
    return "\n".join(f"{r['ts'][5:16]} {r['severity']} {r['agent']}/{r['code']}: {r['message'][:160]}" for r in rows)


def view_report(name: str) -> str:
    name = name.strip().lower()
    alias = {"risk": "risk_guardian", "recon": "reconciler", "execq": "execution_quality", "edge": "edge_auditor", "sentinel": "strategy_sentinel"}
    name = alias.get(name, name)
    if name not in C.AGENTS:
        return "Agents: " + ", ".join(C.AGENTS) + " (or risk / recon / execq / edge)"
    p = C.agent_dir() / "reports" / C.utc_day() / f"{name}.md"
    if p.exists():
        return p.read_text(encoding="utf-8")
    r = C.load_json(C.agent_dir() / "reports" / f"{name}.json", None)
    return json.dumps(r, indent=1, default=str) if r else f"No report yet for {name}."


HELP = (
    "BILSHENZ desk bot\n"
    "/status — agents, entries, balance\n"
    "/pnl — today's P&L + open positions\n"
    "/trades — last closed trades\n"
    "/alerts — last alerts\n"
    "/views — each agent's view + advice\n"
    "/report risk|recon|execq|edge\n"
    "/ack <note> — mark execution issues fixed (grades new entries only)\n"
    "/halt <reason> — stop new entries (exits keep running)\n"
    "/resume — resume new entries (asks to confirm)\n"
    "/brief — CEO brief now"
)


def agent_views(reports: dict[str, Any], now: float) -> list[str]:
    """Each agent's read of the desk, in its own words, with a recommendation. Pure."""
    out: list[str] = []

    def stale(r: dict[str, Any], max_h: float) -> str:
        age = now - _iso_epoch(r.get("ts"))
        return f" (⚠️ last ran {age / 3600:.0f}h ago)" if r and age > max_h * 3600 else ""

    # Risk guardian
    r = reports.get("risk_guardian") or {}
    if r:
        lim = r.get("limits") or {}
        day = float(r.get("day_total") or 0)
        dl = float(lim.get("daily_loss_usd") or 0)
        dd = float(r.get("drawdown") or 0)
        mdd = float(lim.get("max_drawdown_usd") or 0)
        streak = int(r.get("loss_streak") or 0)
        mx = int(lim.get("max_consec_losses") or 0)
        if r.get("status") == "HALTED":
            view = f"I halted new entries: {(r.get('halt') or {}).get('reason')}. I recommend you review before /resume."
        else:
            room = dl + day if day < 0 else dl
            tight = room < 0.3 * dl or dd > 0.7 * mdd or (mx and streak >= mx - 1)
            view = (
                f"Today's loss headroom {room:.2f} of {dl:.0f}; drawdown {dd:.2f} of {mdd:.0f}; losing streak {streak}/{mx}. "
                + ("Close to a limit — I will halt automatically if it is hit." if tight
                   else "Well inside limits. No action.")
            )
        out.append(f"🛡 Risk guardian{stale(r, 0.25)}: {view}")

    # Reconciler
    r = reports.get("reconciler") or {}
    if r:
        bad = [c for c in r.get("checks") or [] if c.get("level") != "ok"]
        if not bad:
            view = "Bot, exchange, history and balance all agree. Books are clean."
        else:
            view = "Mismatch: " + "; ".join(f"{c.get('check')} — {c.get('detail')}" for c in bad[:3])
            view += ". " + ("Act now: positions or protection may be wrong." if any(c.get("level") == "critical" for c in bad)
                            else "Within grace period; I will escalate if it persists.")
        out.append(f"🧾 Reconciler{stale(r, 0.5)}: {view}")

    # Execution quality
    r = reports.get("execution_quality") or {}
    if r:
        d = r.get("last_24h") or {}
        n = int(d.get("entries") or 0)
        if not n and not d.get("entry_failures"):
            view = "No entries in 24h — nothing to grade."
        else:
            parts = [f"{n} entries, {d.get('entry_failures', 0)} failed"]
            if d.get("tp_coverage_pct") is not None:
                parts.append(f"TP order placed on {float(d['tp_coverage_pct']):.0f}%")
            sl = (d.get("slippage_bps") or {}).get("median")
            if sl is not None:
                parts.append(f"median slippage {float(sl):.1f} bps")
            lat = (d.get("latency_ms") or {}).get("median")
            if lat is not None:
                parts.append(f"fill speed {float(lat):.0f} ms")
            so = (d.get("stop_overshoot_pct") or {}).get("avg")
            if so is not None:
                parts.append(f"stops overshoot {float(so):.2f}%")
            issues = r.get("issues") or []
            verdict = ("Problem: " + "; ".join(i.get("message", "") for i in issues[:2])
                       if issues else "Fills are clean.")
            view = ", ".join(parts) + ". " + verdict
        out.append(f"⚡ Execution quality{stale(r, 2)}: {view}")

    # Edge auditor
    r = reports.get("edge_auditor") or {}
    if r:
        v = str(r.get("status") or "?")
        books = r.get("books") or {}
        fc = r.get("forecast") or {}
        live = next((b for k, b in books.items() if k != "testnet"), None) or books.get("testnet") or {}
        s = live.get("stats") or {}
        n = int(s.get("n") or 0)
        exp = float(fc.get("mean_per_trade") or 0)
        mean = s.get("mean")
        msg = {
            "COLLECTING": f"Only {n} closed trades — I need 30 before I judge. ",
            "CONSISTENT": "Live results match the backtest so far. ",
            "ABOVE_FORECAST": "Live is beating the backtest — likely luck at this sample size. ",
            "BELOW_FORECAST": "Live is running below the backtest — watch closely. ",
            "KILL": "Live is clearly worse than the backtest. I recommend stopping the bot and reviewing. ",
        }.get(v, f"{v}. ")
        if mean is not None and n:
            msg += f"Live avg {float(mean):+.2f}/trade vs backtest {exp:+.2f}. "
        if live.get("informational_only"):
            msg += "Testnet only — this cannot prove an edge."
        out.append(f"🎯 Edge auditor{stale(r, 30)}: {msg.strip()}")
    if not out:
        out.append("No agent reports yet.")
    return out


def view_agents() -> str:
    b = C.status_bundle()
    return f"🗣 AGENT VIEWS ({len(C.AGENTS)} agents)\n\n" + "\n\n".join(agent_views(b["reports"], time.time()))


def _day_sum(days: list[dict[str, Any]], start: str, end: str) -> tuple[float, int]:
    rows = [d for d in days if start <= str(d.get("date") or "") <= end]
    return sum(float(d.get("pnl") or 0) for d in rows), sum(int(d.get("trades") or 0) for d in rows)


def build_brief(
    *,
    now: float,
    status: dict[str, Any] | None,
    cal: dict[str, Any] | None,
    positions: list[dict[str, Any]] | None,
    reports: dict[str, Any],
    guard: dict[str, Any],
    trips: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
) -> str:
    """CEO morning brief for the UTC day that just closed. Pure: every input passed in."""
    yday = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    d7 = time.strftime("%Y-%m-%d", time.gmtime(now - 7 * 86400))
    d30 = time.strftime("%Y-%m-%d", time.gmtime(now - 30 * 86400))
    month = time.strftime("%Y-%m-", time.gmtime(now - 86400))
    actions: list[str] = []
    L: list[str] = [f"☀️ BILSHENZ CEO brief — {yday} (UTC)"]

    # 1 · headline
    mode = str((status or {}).get("mode") or "?").upper()
    if guard.get("halted"):
        L.append(f"⛔ ENTRIES HALTED — {guard.get('reason')}")
        actions.append("Decide: keep halted or /resume")
    elif status is None:
        L.append("⚠️ Bridge unreachable — bot state unknown")
        actions.append("Bridge down — check the server")
    else:
        on = bool(status.get("can_execute"))
        L.append(f"{'✅ Trading ON' if on else '⏸ Trading OFF'} · {mode}"
                 + (f" ({status.get('exec_block')})" if status.get("exec_block") else ""))
    if mode == "TESTNET":
        L.append("ℹ️ Testnet = practice money. Results do not prove an edge.")

    # 2 · money
    L.append("\n💰 MONEY")
    acct = (status or {}).get("account") or {}
    if acct:
        bal = float(acct.get("balance") or 0)
        fl = float(acct.get("profit") or 0)
        L.append(f"Balance {bal:,.2f} · equity {bal + fl:,.2f} (floating {fl:+.2f})")
    rk = reports.get("risk_guardian") or {}
    if rk.get("peak_equity") is not None:
        L.append(f"Peak {float(rk['peak_equity']):,.2f} · drawdown {float(rk.get('drawdown') or 0):.2f} "
                 f"/ limit {float((rk.get('limits') or {}).get('max_drawdown_usd') or 0):.0f}")
    days = (cal or {}).get("days") or []
    if cal is None:
        L.append("P&L calendar unavailable")
    else:
        y, yn = _day_sum(days, yday, yday)
        tn, tc = _day_sum(days, today, today)
        w, wn = _day_sum(days, d7, yday)
        m, mn = _day_sum(days, d30, yday)
        mt = sum(float(d.get("pnl") or 0) for d in days if str(d.get("date") or "").startswith(month))
        L.append(f"Yesterday {y:+.2f} ({yn} trades) · today so far {tn:+.2f} ({tc})")
        L.append(f"7 days {w:+.2f} ({wn}) · 30 days {m:+.2f} ({mn}) · month to date {mt:+.2f}")
        L.append(f"All time {float(cal.get('total_pnl') or 0):+.2f} (net of fees)")

    # 3 · trades yesterday
    ys = [t for t in trips if time.strftime("%Y-%m-%d", time.gmtime((t.get("exit_ms") or 0) / 1000)) == yday]
    L.append("\n📊 TRADES")
    if ys:
        wins = [t for t in ys if float(t.get("net") or 0) > 0]
        best = max(ys, key=lambda t: float(t.get("net") or 0))
        worst = min(ys, key=lambda t: float(t.get("net") or 0))
        L.append(f"{len(ys)} closed · {len(wins)} won · {len(ys) - len(wins)} lost "
                 f"({100 * len(wins) / len(ys):.0f}% win)")
        L.append(f"Best {best.get('symbol')} {float(best.get('net') or 0):+.2f} · "
                 f"worst {worst.get('symbol')} {float(worst.get('net') or 0):+.2f}")
        reasons: dict[str, int] = {}
        for t in ys:
            k = str(t.get("reason") or "?")
            reasons[k] = reasons.get(k, 0) + 1
        L.append("Exits: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())))
    else:
        L.append("No trades closed yesterday")
    for p in positions or []:
        L.append(f"Open now: {p.get('symbol')} {p.get('leg') or p.get('type')} · float {_money(p.get('profit'))}")

    # 4 · edge (is the strategy working?)
    ed = reports.get("edge_auditor") or {}
    L.append("\n🎯 EDGE (is the strategy working?)")
    if ed:
        v = str(ed.get("status") or "?")
        L.append(str(ed.get("headline") or v))
        fc = ed.get("forecast") or {}
        if fc:
            L.append(f"Backtest expects ~{float(fc.get('mean_per_trade') or 0):+.2f}/trade, PF {fc.get('profit_factor')}")
        if v == "KILL":
            actions.append("Edge auditor says KILL — live results are clearly worse than the backtest. Halt and review.")
        elif v == "BELOW_FORECAST":
            actions.append("Edge running below forecast — watch closely")
    else:
        L.append("No edge report yet")

    # 5 · operations
    L.append("\n⚙️ OPERATIONS")
    icon = {"OK": "🟢", "WARN": "🟠", "CRITICAL": "🔴", "HALTED": "⛔", "KILL": "🔴"}
    names = {"risk_guardian": "Risk", "reconciler": "Books match", "execution_quality": "Execution",
             "strategy_sentinel": "Strategy lock"}
    for a, label in names.items():
        r = reports.get(a) or {}
        s = str(r.get("status") or "—")
        L.append(f"{icon.get(s, '🔵')} {label}: {r.get('headline') or s}")
        if s == "CRITICAL":
            for i in r.get("issues") or []:
                if i.get("severity") == "critical":
                    actions.append(f"{label}: {i.get('message')}")
            for c in r.get("checks") or []:
                if c.get("level") == "critical":
                    actions.append(f"{label}: {c.get('check')} — {c.get('detail')}")
        age = now - _iso_epoch(r.get("ts"))
        if r and age > 3 * 3600 and a != "execution_quality":
            actions.append(f"{label} agent last ran {age / 3600:.0f}h ago — timers stuck?")

    # 6 · alerts
    recent = [x for x in alerts if now - _iso_epoch(x.get("ts")) < 86400]
    crit = [x for x in recent if x.get("severity") == "critical"]
    L.append(f"\n🔔 ALERTS (24h): {len(recent)} total · {len(crit)} critical")
    for x in crit[:4]:
        L.append(f"  🔴 {x.get('agent')}/{x.get('code')}: {str(x.get('message'))[:110]}")

    # 7 · each agent's own view
    L.append(f"\n🗣 AGENT VIEWS ({len(C.AGENTS)} agents)")
    L.extend(agent_views(reports, now))

    # 8 · decisions
    L.append("\n🧭 YOUR ACTIONS")
    uniq: list[str] = []
    for a in actions:
        if a not in uniq:
            uniq.append(a)
    if uniq:
        L.extend(f"• {a}" for a in uniq)
    else:
        L.append("• None — bot running inside limits")
    return "\n".join(L)


def view_brief() -> str:
    def safe(path: str) -> Any:
        try:
            return C.bridge_get(path, timeout=20)
        except C.BridgeError:
            return None

    status = safe("/api/status")
    cal = safe("/api/trade-calendar")
    pos = safe("/api/positions")
    b = C.status_bundle()
    led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
    mode = str((status or {}).get("mode") or "")
    trips = [t for t in (led.get("trips") or {}).values()
             if t.get("status") == "closed" and (not mode or t.get("mode") == mode)]
    return build_brief(
        now=time.time(),
        status=status,
        cal=cal,
        positions=(pos or {}).get("positions") if isinstance(pos, dict) else None,
        reports=b["reports"],
        guard=b["guard"],
        trips=trips,
        alerts=C.recent_alerts(200),
    )


# ---------- commands ----------

def handle(text: str, *, by: str) -> str:
    from . import risk_guardian as G

    parts = text.strip().split(maxsplit=1)
    if not parts:
        return HELP
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/status":
        return view_status()
    if cmd == "/pnl":
        return view_pnl()
    if cmd == "/trades":
        return view_trades(int(arg) if arg.isdigit() else 8)
    if cmd == "/alerts":
        return view_alerts(int(arg) if arg.isdigit() else 10)
    if cmd == "/report":
        return view_report(arg or "")
    if cmd == "/brief":
        return view_brief()
    if cmd in ("/views", "/agents"):
        return view_agents()
    if cmd == "/ack":
        from . import execution_quality as X

        X.acknowledge(f"{arg or 'fixed'} (telegram {by})")
        r = C.load_json(C.agent_dir() / "reports" / "execution_quality.json", {})
        return f"✅ Acknowledged. Execution quality now grades only new entries.\n{r.get('status')}: {r.get('headline')}"
    if cmd == "/halt":
        reason = arg or "telegram halt"
        ok = G.halt(f"{reason} (telegram {by})", "MANUAL", by="operator")
        return "⛔ Halted — no new entries. Exits keep running." if ok else "Already halted."
    if cmd == "/resume":
        words = arg.lower().split()
        if not words or words[0] != "confirm":
            g = G.read_guard()
            if not g.get("halted"):
                return "Not halted — entries already allowed."
            return (
                f"Halted for: {g.get('reason')}\n"
                "Send  /resume confirm  to allow new entries.\n"
                "Add  day  to ignore today's loss limit, peak  to reset the drawdown peak, "
                "streak  to restart the loss streak. e.g. /resume confirm day"
            )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = G.resume("peak" in words, "day" in words, "streak" in words)
        out = buf.getvalue().strip()
        if rc == 2:
            return f"⚠️ {out}\nA limit is still breached. Use /resume confirm day|peak|streak if you accept it."
        return "✅ " + (out or "resumed")
    return "Unknown command.\n\n" + HELP


# ---------- loop ----------

def _state_path():
    return C.agent_dir() / "telegram-state.json"


def _maybe_brief(st: dict[str, Any]) -> None:
    hour = int(C.env_float("TELEGRAM_BRIEF_HOUR_UTC", 6))
    if hour < 0:
        return
    now = time.gmtime()
    today = time.strftime("%Y-%m-%d", now)
    if now.tm_hour >= hour and st.get("brief_day") != today:
        st["brief_day"] = today
        C.save_json(_state_path(), st)
        try:
            send(view_brief())
        except TelegramError as e:
            log.warning("brief send failed: %s", e)


def run() -> int:
    if not _token() or not _chat():
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set — run: desk-agents.sh telegram-setup")
        return 3  # systemd: RestartPreventExitStatus=3
    st = C.load_json(_state_path(), {})
    offset = int(st.get("offset") or 0)
    allowed = _chat()
    log.info("telegram bot polling (chat %s…)", allowed[:4])
    backoff = 2.0
    while True:
        _maybe_brief(st)
        try:
            ups = api("getUpdates", {"offset": offset, "timeout": 50, "allowed_updates": '["message"]'}, timeout=65)
            backoff = 2.0
        except TelegramError as e:
            log.warning("getUpdates: %s", e)
            if "401" in str(e) or "Unauthorized" in str(e):
                return 3
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)
            continue
        for u in ups or []:
            offset = max(offset, int(u.get("update_id", 0)) + 1)
            m = u.get("message") or {}
            chat_id = str((m.get("chat") or {}).get("id") or "")
            text = str(m.get("text") or "")
            who = str((m.get("from") or {}).get("username") or (m.get("from") or {}).get("id") or "?")
            if chat_id != allowed:
                log.warning("ignored message from unauthorised chat %s", chat_id)
                continue
            if not text.startswith("/"):
                continue
            log.info("cmd %s from %s", text.split()[0], who)
            try:
                reply = handle(text, by=who)
            except Exception as e:  # noqa: BLE001
                log.exception("command failed")
                reply = f"⚠️ command failed: {type(e).__name__}: {e}"
            try:
                send(reply)
            except TelegramError as e:
                log.warning("reply failed: %s", e)
        st["offset"] = offset
        C.save_json(_state_path(), st)


# ---------- setup ----------

def _write_env(updates: dict[str, str]) -> None:
    with open(ENV_FILE, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    keys = set(updates)
    out = [ln for ln in lines if ln.split("=", 1)[0].strip() not in keys]
    out += [f"{k}={v}" for k, v in updates.items()]
    tmp = ENV_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.replace(tmp, ENV_FILE)
    os.chmod(ENV_FILE, 0o600)


def setup() -> int:
    import getpass

    print("1) In Telegram open @BotFather → /newbot → copy the token it gives you.")
    tok = getpass.getpass("Paste bot token (hidden): ").strip()
    try:
        me = api("getMe", token=tok)
    except TelegramError as e:
        print(f"Token rejected: {e}")
        return 1
    print(f"OK — bot @{me.get('username')}")
    try:
        api("deleteWebhook", token=tok)
        old = api("getUpdates", {"timeout": 0}, token=tok) or []
        offset = (max(int(u["update_id"]) for u in old) + 1) if old else 0
    except TelegramError:
        offset = 0
    print(f"2) Open https://t.me/{me.get('username')} on your phone and press START (or send /start).")
    print("   Waiting up to 3 minutes…")
    deadline = time.time() + 180
    chat = None
    while time.time() < deadline and not chat:
        try:
            ups = api("getUpdates", {"offset": offset, "timeout": 25}, token=tok, timeout=35) or []
        except TelegramError as e:
            print(f"   poll error: {e}")
            time.sleep(3)
            continue
        for u in ups:
            offset = int(u["update_id"]) + 1
            m = u.get("message") or {}
            if (m.get("chat") or {}).get("type") == "private":
                chat = str(m["chat"]["id"])
                name = (m.get("from") or {}).get("first_name") or ""
                print(f"   got chat from {name}")
                break
    if not chat:
        print("No /start received — run setup again.")
        return 1
    try:  # consume so the service does not replay /start
        api("getUpdates", {"offset": offset, "timeout": 0}, token=tok)
    except TelegramError:
        pass
    _write_env({"TELEGRAM_BOT_TOKEN": tok, "TELEGRAM_CHAT_ID": chat})
    api("sendMessage", {"chat_id": chat, "text": "✅ BILSHENZ desk bot connected.\n\n" + HELP}, token=tok)
    print(f"3) Saved to {ENV_FILE}. Test message sent.")
    return 0


def main(argv: list[str] | None = None) -> int:
    C.configure_logging()
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "run"
    if cmd == "run":
        return run()
    if cmd == "setup":
        return setup()
    if cmd == "test":
        send("🔵 BILSHENZ test message — alerts will arrive here.")
        print("sent")
        return 0
    if cmd == "brief":
        send(view_brief())
        print("sent")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
