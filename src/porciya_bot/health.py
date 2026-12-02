"""Liveness/readiness HTTP endpoints."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from aiohttp import web

from .db.repo import Database

log = logging.getLogger(__name__)


@dataclass
class HealthState:
    polling_started: bool = False
    getme_ok: bool = False


def build_app(state: HealthState, db: Database) -> web.Application:
    async def healthz(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def readyz(_: web.Request) -> web.Response:
        try:
            db_ok = await db.ping()
        except Exception:
            db_ok = False
        checks = {"db": db_ok, "polling": state.polling_started, "getme": state.getme_ok}
        ready = all(checks.values())
        return web.json_response(
            {"status": "ready" if ready else "not_ready", "checks": checks},
            status=200 if ready else 503,
        )

    app = web.Application()
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    return app


async def start_health_server(state: HealthState, db: Database, port: int) -> web.AppRunner:
    runner = web.AppRunner(build_app(state, db), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    log.info("health server started", extra={"port": port})
    return runner
