"""Tiny HTTP worker for multi-user tests. Not the live bridge. No orders."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ACCOUNT = os.environ.get("WORKER_ACCOUNT_ID", "")
STATE: dict[str, str] = {"api_key": os.environ.get("BINANCE_API_KEY", "")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        return

    def _json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/"):
            self._json(
                200,
                {
                    "ok": True,
                    "worker": ACCOUNT,
                    "port": int(os.environ.get("PORT", "0") or 0),
                    "key_tail": (STATE.get("api_key") or "")[-4:],
                    "lock": os.environ.get("BRIDGE_LOCK_FILE", ""),
                    "session": os.environ.get("BINANCE_SESSION_FILE", ""),
                },
            )
            return
        if path in ("/api/status", "/status"):
            self._json(
                200,
                {
                    "ok": True,
                    "worker": ACCOUNT,
                    "key_tail": (STATE.get("api_key") or "")[-4:],
                },
            )
            return
        self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {}
        if path == "/api/login":
            key = str(body.get("api_key") or "")
            STATE["api_key"] = key
            self._json(
                200,
                {
                    "ok": True,
                    "worker": ACCOUNT,
                    "account": {"login": key[-4:] if key else ""},
                    "testnet": bool(body.get("testnet", True)),
                },
            )
            return
        if path == "/api/logout":
            STATE["api_key"] = ""
            self._json(200, {"ok": True, "worker": ACCOUNT, "logged_out": True})
            return
        self._json(404, {"ok": False, "error": "not_found"})


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "18701"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
