from __future__ import annotations

from aiohttp.test_utils import TestClient, TestServer

from porciya_bot.health import HealthState, build_app


async def test_health_endpoints(db) -> None:
    state = HealthState()
    async with TestClient(TestServer(build_app(state, db))) as client:
        assert (await client.get("/healthz")).status == 200
        resp = await client.get("/readyz")
        assert resp.status == 503
        assert (await resp.json())["checks"] == {"db": True, "polling": False, "getme": False}
        state.polling_started = state.getme_ok = True
        assert (await client.get("/readyz")).status == 200
