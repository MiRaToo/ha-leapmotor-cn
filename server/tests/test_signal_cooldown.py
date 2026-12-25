"""No live account, requests or vehicle actions."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from server import account
from server.leap import api
from server.leap.app_models import AppError
from server.runtime import Runtime
from server.tests.test_access_races import config, single_vehicle
from server.tests.test_simulation_controls import Phone

BLOCK = {"_status": 405, "_raw": "<html>aliyun_waf private upstream details</html>"}


@pytest.mark.parametrize("payload", [
    {"_status": 405, "_raw": "Method Not Allowed"},
    {"_status": 403, "code": 403},
    {"_status": 200, "_raw": "aliyun_waf"},
    {"_status": 405, "_raw": "<html>nginx aliyun</html>"},
    {"code": 1023},
])
def test_unrelated_failures_are_not_waf(payload):
    assert not api.is_waf_blocked(payload)
    assert not api.parse_car_state(payload).waf_blocked


def test_signal_cooldown_survives_restart_and_keeps_grants(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        clock = SimpleNamespace(time=lambda: now)
        now = time.time()
        monkeypatch.setattr(account, "time", clock)
        async with single_vehicle(cfg) as (rt, car, token):
            await car.async_refresh()
            last = car.state
            sampling = car.sampling.copy()
            calls = []
            def blocked(vin):
                calls.append(vin)
                return api.parse_car_state(BLOCK)
            rt.account.client.get_car_state = blocked
            phone = Phone(rt, car, token)
            with pytest.raises(AppError, match="^rate_limited$"):
                await phone.call("state", refresh=True)
            deadline = rt.account.signal_waf_until
            assert deadline == now + 900 and not rt.account.blocked
            assert car.state is last and car.sampling == sampling
            status = rt.status()
            row = status["vehicles"][0]
            assert row["problem"] == "waf_blocked" and row["health"]["stage"] == "signal"
            assert row["health"]["retry_at"] >= int(deadline * 1000) - 1
            assert "private upstream" not in str(status)
            assert (await rt.service.handle("vehicles", {}, token))[0]["recording"]["problem"] == "rate_limited"
            for _ in range(2):
                with pytest.raises(AppError, match="^rate_limited$"):
                    await phone.call("state", refresh=True)
            assert calls == [car.vin] and not rt.account.blocked
        restarted = Runtime(cfg)
        try:
            restarted.account.client.vehicles = restarted.account.client.vehicles[:1]
            await restarted.start(polling=False)
            car = next(iter(restarted.vehicles.values()))
            assert not restarted.can_poll and restarted.account.signal_waf_until == deadline
            await restarted.poll_once()
            assert car.state is None and restarted.db.resolve(token, restarted.vehicles)
            now += 901
            assert restarted.can_poll
            await restarted.poll_once()
            assert car.state and not restarted.status()["vehicles"][0]["problem"]
        finally:
            await restarted.close()
    asyncio.run(run())


def test_account_list_block_is_not_a_revocation(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            client = rt.account.client
            client.get_vehicle_list = lambda: BLOCK
            with pytest.raises(AppError, match="^waf_blocked$"):
                await car.async_refresh()
            assert rt.account.blocked and rt.account.waf_stage == "vehicle_list"
            assert rt.status()["problem"] == "waf_blocked"
            assert car.options["record"] and rt.db.resolve(token, rt.vehicles)
            assert not rt.db.read("reauth")
    asyncio.run(run())


def test_manual_read_keeps_final_grants_check(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            client = rt.account.client
            original = client.get_vehicle_list
            calls = []
            def fresh():
                calls.append("list")
                return original()
            client.get_vehicle_list = fresh
            await Phone(rt, car, token).call("state", refresh=True)
            assert calls == ["list", "list"]
            await car.async_refresh()
            assert len(calls) == 3
    asyncio.run(run())
