"""
API key permission policy (Phase 0, finding S4 in docs/multi-user/01-AUDIT-AND-PLAN.md).

Before a mainnet key is used, read its restrictions from Binance and refuse it when:
  - withdrawals are enabled (the bot never needs them; a leaked key could empty the account), or
  - futures trading is not enabled (the bot cannot work), or
  - it has no IP whitelist and BINANCE_REQUIRE_IP_RESTRICT=1.
If the restrictions cannot be read, a mainnet key is refused (fail closed).

Testnet keys are skipped: GET /sapi/v1/account/apiRestrictions exists only on api.binance.com, and
testnet funds cannot be withdrawn. This does not touch strategy or execution.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("api_key_policy")

RESTRICTIONS_HOST = "https://api.binance.com"
RESTRICTIONS_PATH = "/sapi/v1/account/apiRestrictions"


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class KeyCheck:
    ok: bool
    reason: str = ""
    checked: bool = True
    warnings: list[str] = field(default_factory=list)
    permissions: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "reason": self.reason,
            "warnings": list(self.warnings),
            "permissions": dict(self.permissions),
        }


def evaluate_restrictions(r: dict[str, Any], *, require_ip_restrict: bool | None = None) -> KeyCheck:
    if require_ip_restrict is None:
        require_ip_restrict = _truthy(os.environ.get("BINANCE_REQUIRE_IP_RESTRICT"))
    perms = {
        "withdrawals": bool(r.get("enableWithdrawals")),
        "futures": bool(r.get("enableFutures")),
        "ip_restricted": bool(r.get("ipRestrict")),
        "internal_transfer": bool(r.get("enableInternalTransfer")),
        "universal_transfer": bool(r.get("permitsUniversalTransfer")),
    }
    if perms["withdrawals"]:
        return KeyCheck(
            False,
            "API key has WITHDRAWALS enabled — create a key with withdrawals disabled (Futures + Read only)",
            permissions=perms,
        )
    if not perms["futures"]:
        return KeyCheck(False, "API key does not have Futures trading enabled", permissions=perms)
    warnings: list[str] = []
    if not perms["ip_restricted"]:
        if require_ip_restrict:
            return KeyCheck(
                False,
                "API key is not restricted to the server IP — add the server's static IP in Binance API management",
                permissions=perms,
            )
        warnings.append("API key has no IP whitelist; restrict it to the server IP")
    if perms["internal_transfer"] or perms["universal_transfer"]:
        warnings.append("API key can transfer between wallets; the bot does not need this")
    return KeyCheck(True, warnings=warnings, permissions=perms)


def check_api_key(
    fetch: Callable[[], dict[str, Any]],
    *,
    testnet: bool,
    paper: bool = False,
) -> KeyCheck:
    """fetch() returns the apiRestrictions JSON (signed request to api.binance.com)."""
    if testnet or paper:
        return KeyCheck(True, checked=False, reason="skipped (testnet/paper)")
    try:
        data = fetch()
    except Exception as e:  # noqa: BLE001
        log.warning("API key restriction check failed: %s", type(e).__name__)
        return KeyCheck(False, f"could not verify API key permissions ({type(e).__name__}); try again")
    if not isinstance(data, dict):
        return KeyCheck(False, "could not verify API key permissions (unexpected response)")
    res = evaluate_restrictions(data)
    for w in res.warnings:
        log.warning("API key policy: %s", w)
    return res


def connector_fetcher(connector: Any) -> Callable[[], dict[str, Any]]:
    def _fetch() -> dict[str, Any]:
        return connector._request("GET", RESTRICTIONS_PATH, {}, True, 10.0, RESTRICTIONS_HOST)

    return _fetch
