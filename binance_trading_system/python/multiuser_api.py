"""Local supervisor HTTP (127.0.0.1 only). Desk-api calls this; traders never do."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from multiuser_supervisor import ConnectError, Supervisor

ROOT = Path(__file__).resolve().parent


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _token() -> str:
    return (os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("BRIDGE_TOKEN") or "").strip()


def create_app(supervisor: Supervisor | None = None) -> FastAPI:
    data_dir = Path(os.environ.get("MULTIUSER_DATA_DIR") or (ROOT / "var" / "multiuser"))
    worker = os.environ.get("MULTIUSER_WORKER_SCRIPT") or ""
    sup = supervisor or Supervisor(data_dir, worker_script=worker or None)
    app = FastAPI(title="bilshenz-multiuser-supervisor", docs_url=None, redoc_url=None)
    expected = _token()

    def _auth(header: str | None) -> None:
        if not expected:
            return
        sent = (header or "").strip()
        if sent != expected:
            raise HTTPException(status_code=401, detail="supervisor_unauthorized")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "multiuser-supervisor", "workers": len(sup.store.list_records())}

    @app.get("/v1/workers")
    def list_workers(x_supervisor_token: str | None = Header(default=None)) -> dict[str, Any]:
        _auth(x_supervisor_token)
        recs = [sup.public_record(r) for r in sup.store.list_records().values()]
        return {"ok": True, "workers": recs}

    @app.get("/v1/workers/{user_id}")
    def get_worker(user_id: str, x_supervisor_token: str | None = Header(default=None)) -> dict[str, Any]:
        _auth(x_supervisor_token)
        rec = sup.public_record(sup.get(user_id))
        if not rec or not rec.get("port"):
            raise HTTPException(status_code=404, detail="not_connected")
        rec["ok"] = True
        return rec

    @app.post("/v1/workers/connect")
    async def connect(request: Request, x_supervisor_token: str | None = Header(default=None)) -> dict[str, Any]:
        _auth(x_supervisor_token)
        body = await request.json()
        try:
            return sup.connect(
                str(body.get("user_id") or ""),
                str(body.get("api_key") or ""),
                str(body.get("api_secret") or ""),
                bool(body.get("testnet", True)),
            )
        except ConnectError as e:
            raise HTTPException(
                status_code=e.http,
                detail={"reason": e.reason, **e.extra},
            ) from e

    @app.delete("/v1/workers/{user_id}")
    def stop_worker(
        user_id: str,
        x_supervisor_token: str | None = Header(default=None),
        clear: int = 0,
    ) -> dict[str, Any]:
        _auth(x_supervisor_token)
        return sup.stop(user_id, clear_keys=_truthy(str(clear)))

    @app.exception_handler(HTTPException)
    async def http_exc(_: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        payload = detail if isinstance(detail, dict) else {"error": detail}
        if "ok" not in payload:
            payload = {"ok": False, **payload} if isinstance(payload, dict) else {"ok": False, "error": detail}
        return JSONResponse(status_code=exc.status_code, content=payload)

    app.state.supervisor = sup
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("SUPERVISOR_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "::1"):
        print("[multiuser] refusing to bind supervisor off loopback", file=sys.stderr)
        raise SystemExit(2)
    port = int(os.environ.get("SUPERVISOR_PORT", "8770"))
    uvicorn.run(app, host=host, port=port)
