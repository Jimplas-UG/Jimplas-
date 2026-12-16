"""Shared plumbing for the desk agents: bridge client, state files, alerts, reports, log parsing."""
from __future__ import annotations

import glob
import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

AGENTS = ("risk_guardian", "reconciler", "execution_quality", "edge_auditor", "strategy_sentinel")

log = logging.getLogger("desk_agents")


def agent_dir() -> Path:
    d = Path(os.environ.get("DESK_AGENTS_DIR", "/var/lib/bilshenz/agents"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def bridge_url() -> str:
    return os.environ.get("DESK_AGENTS_BRIDGE_URL", "http://127.0.0.1:8766").rstrip("/")


def trades_log_paths() -> list[str]:
    base = os.environ.get("DESK_AGENTS_TRADES_LOG", "/var/log/bilshenz/trades.log")
    # Every rotation, oldest first: a busy log rotates several times a day, and reading only the last
    # two files made the agents lose sight of trades that were still open.
    return sorted((p for p in glob.glob(glob.escape(base) + "*") if os.path.isfile(p)), key=os.path.getmtime)


def guard_path() -> Path:
    """Same file the scanner reads (momentum_scanner.RISK_GUARD_PATH)."""
    explicit = os.environ.get("RISK_GUARD_FILE")
    if explicit:
        return Path(explicit)
    risk_cfg = os.environ.get("SCANNER_RISK_CONFIG_PATH", "/var/lib/bilshenz/scanner-risk.json")
    return Path(os.path.dirname(risk_cfg) or ".") / "risk-guard.json"


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_day(ts_ms: int | float | None = None) -> str:
    t = (ts_ms / 1000.0) if ts_ms else time.time()
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


# ---------- files ----------

def load_json(path: Path | str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        log.warning("unreadable %s: %s", path, e)
        return default


def save_json(path: Path | str, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, default=str)
    os.replace(tmp, p)


# ---------- bridge ----------

class BridgeError(RuntimeError):
    pass


def bridge_get(path: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
    url = bridge_url() + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    token = os.environ.get("BRIDGE_TOKEN", "").strip()
    if token:
        req.add_header("X-Bridge-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise BridgeError(f"{path}: HTTP {e.code}") from e
    except Exception as e:  # noqa: BLE001
        raise BridgeError(f"{path}: {type(e).__name__}: {e}") from e


# ---------- alerts ----------

SEVERITY_ORDER = {"info": 0, "warn": 1, "critical": 2}


def _telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10).read()
    except Exception as e:  # noqa: BLE001
        log.warning("telegram send failed: %s", type(e).__name__)


def alert(
    agent: str,
    severity: str,
    code: str,
    message: str,
    *,
    data: dict[str, Any] | None = None,
    dedupe_s: float = 3600.0,
) -> bool:
    """Record an alert (and push it) unless the same agent+code fired within dedupe_s."""
    d = agent_dir()
    state_p = d / "alert-state.json"
    state = load_json(state_p, {})
    key = f"{agent}:{code}"
    now = time.time()
    if now - float(state.get(key, 0)) < dedupe_s:
        return False
    state[key] = now
    save_json(state_p, state)
    row = {"ts": now_iso(), "agent": agent, "severity": severity, "code": code, "message": message}
    if data:
        row["data"] = data
    p = d / "alerts.jsonl"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")
    _trim_alerts(p)
    icon = {"critical": "🔴", "warn": "🟠"}.get(severity, "🔵")
    _telegram(f"{icon} BILSHENZ {agent} [{code}]\n{message}")
    log.warning("ALERT %s %s %s: %s", severity.upper(), agent, code, message)
    return True


def clear_alert(agent: str, code: str) -> None:
    """Condition resolved: let the next occurrence alert at once."""
    d = agent_dir()
    state_p = d / "alert-state.json"
    state = load_json(state_p, {})
    if state.pop(f"{agent}:{code}", None) is not None:
        save_json(state_p, state)


def _trim_alerts(p: Path, keep: int = 2000) -> None:
    try:
        if p.stat().st_size < 2_000_000:
            return
        lines = p.read_text(encoding="utf-8").splitlines()[-keep:]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def recent_alerts(limit: int = 30) -> list[dict[str, Any]]:
    p = agent_dir() / "alerts.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


# ---------- reports ----------

def write_report(agent: str, report: dict[str, Any], markdown: str) -> None:
    report = dict(report)
    report["agent"] = agent
    report["ts"] = now_iso()
    d = agent_dir() / "reports"
    save_json(d / f"{agent}.json", report)
    day = d / utc_day()
    day.mkdir(parents=True, exist_ok=True)
    (day / f"{agent}.md").write_text(markdown, encoding="utf-8")


def status_bundle() -> dict[str, Any]:
    d = agent_dir() / "reports"
    reports = {a: load_json(d / f"{a}.json", None) for a in AGENTS}
    return {
        "ok": True,
        "guard": load_json(guard_path(), {}),
        "reports": reports,
        "alerts": recent_alerts(30),
    }


# ---------- bot log ----------

_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}) (\w+) \[([\w.]+)\] (.*)$")


def iter_log(since_epoch: float = 0.0) -> Iterator[tuple[float, str, str, str]]:
    """(epoch, level, logger, message) for bot log lines at/after since_epoch. Log times are host-local."""
    out: list[tuple[float, str, str, str]] = []
    seen: set[str] = set()  # logrotate copies, so a line can sit in two files
    for path in trades_log_paths():
        lines: list[str] = []
        try:
            if os.path.getmtime(path) + 2 < since_epoch:  # file times lag the clock by a few ms
                continue
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if " skip " not in line:
                        lines.append(line.rstrip("\n"))
        except (OSError, EOFError) as e:
            log.warning("log %s not fully read: %s", path, e)
        for line in lines:
            if line in seen:
                continue
            seen.add(line)
            m = _TS.match(line)
            if not m:
                continue
            try:
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                continue
            if ts < since_epoch:
                continue
            out.append((ts, m.group(2), m.group(3), m.group(4)))
    out.sort(key=lambda r: r[0])  # by log time, not file time; equal seconds keep file order
    yield from out


def kv(msg: str) -> dict[str, str]:
    """key=value pairs from a log message (values end at the next space)."""
    return dict(re.findall(r"(\w+)=([^\s]+)", msg))


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    lp = os.environ.get("DESK_AGENTS_LOG", "/var/log/bilshenz/agents.log")
    try:
        fh = logging.FileHandler(lp)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        logging.getLogger().addHandler(fh)
    except OSError:
        pass
