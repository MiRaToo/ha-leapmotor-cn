"""Local-only coverage for optional recording, grant changes and reconnects."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import secrets
import threading
import time
from uuid import uuid4

import pytest

from server.leap.app_models import AppError
from server.runtime import Runtime
from server.simulation import FakeClient, sample_frame
from server.storage import Config
from server.tests.test_simulation_controls import Phone


def config(path):
    return Config(path / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True)


@asynccontextmanager
async def single_vehicle(cfg):
    rt = Runtime(cfg)
    try:
        rt.account.client.vehicles = rt.account.client.vehicles[:1]
        await rt.start(polling=False)
        c = next(iter(rt.vehicles.values()))
        ticket = await rt.admin("invite", {"grants": {c.ref: ["state", "mileage", "location", "control"]}})
        device = rt.db.pair({"code": ticket["code"], "device_id": str(uuid4())})
        yield rt, c, device["token"]
    finally:
        await rt.close()


@pytest.mark.parametrize("rights", ["200", "200,400"])
def test_inflight_poll_cannot_reuse_location_grant(tmp_path, rights):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            await car.async_refresh()
            assert car.app_collecting
            before = car.sampling["samples"]
            received, release = threading.Event(), threading.Event()
            api = rt.account.client

            def slow(vin):
                received.set()
                assert release.wait(5)
                return sample_frame(vin, driving=True, step=5)

            api.get_car_state = slow
            task = asyncio.create_task(car.async_refresh())
            try:
                assert await asyncio.to_thread(received.wait, 3)
                original = api.vehicles[0]
                api.vehicles[0] = replace(original, raw={**original.raw, "moduleRights": rights})
                current = (await rt.service.handle("vehicles", {}, token))[0]["grants"]
                assert not current["location"]
                assert current == rt.status()["vehicles"][0]["grants"]
                assert "2" not in car.state.native_raw
            finally:
                release.set()
                with pytest.raises(AppError, match="forbidden"):
                    await task
            assert car.sampling["samples"] == before
            if rights == "200":
                assert car.sampling["paused"] and not car.options["record"]
                assert not (await rt.service.handle("info", {}, token))["collecting"]
                with pytest.raises(AppError, match="forbidden"):
                    await rt.admin("record", {"vehicle_ref": car.ref, "record": True, "capacity": 60})
                api.vehicles[0] = original
                await rt.admin("refresh", {})
                assert not car.options["record"]
                report = (await rt.service.handle("vehicles", {}, token))[0]["recording"]
                assert report["pauseReason"] == "forbidden" and not report["enabled"]
                await rt.admin("record", {"vehicle_ref": car.ref, "record": True})
                report = (await rt.service.handle("vehicles", {}, token))[0]["recording"]
                assert report["enabled"] and "pauseReason" not in report
            else:
                await asyncio.sleep(0.005)
                await car.async_refresh()
                assert car.sampling["samples"] == before + 1 and car.app_collecting
                assert not {"2", "3"}.intersection(car.state.native_raw)
                assert car.trips.active_samples()[-1][:2] == [None, None]
    asyncio.run(run())


@pytest.mark.parametrize("scope", ["control", "location", "media"])
def test_revoke_during_grant_never_restores_phone(tmp_path, monkeypatch, scope):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            did = rt.db.devices()[0]["device_id"]
            target = {"device_id": did, "vehicle_ref": car.ref}
            await rt.admin(scope, {**target, "enabled": False})
            check, release = asyncio.Event(), asyncio.Event()
            current = rt.current_grants

            async def delayed():
                check.set()
                await asyncio.wait_for(release.wait(), 5)
                return await current()

            monkeypatch.setattr(rt, "current_grants", delayed)
            pending = asyncio.create_task(rt.admin(scope, {**target, "enabled": True}))
            await asyncio.wait_for(check.wait(), 3)
            rt.db.revoke({"device_id": did}, token)
            release.set()
            with pytest.raises(AppError, match="^not_found$"):
                await pending
            assert not rt.db.devices()
            with pytest.raises(AppError, match="^unauthorized$"):
                await rt.resolve(token)
    asyncio.run(run())


@pytest.mark.parametrize("scope", ["location", "media"])
def test_inflight_parking_response_is_discarded_after_local_withdrawal(tmp_path, scope):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            target = {"device_id": rt.db.devices()[0]["device_id"], "vehicle_ref": car.ref}
            await rt.admin("media", {**target, "enabled": True})
            started, release = threading.Event(), threading.Event()

            def delayed(vin):
                started.set()
                assert release.wait(5)
                return {"code": 100}

            rt.account.client.get_chassis_picture = delayed
            pending = asyncio.create_task(rt.service.handle("media/parking", {"vehicle_ref": car.ref}, token))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                await rt.admin(scope, {**target, "enabled": False})
            finally:
                release.set()
            with pytest.raises(AppError, match="^forbidden$"):
                await pending
            assert (await rt.resolve(token))[0].scopes == {"state", "mileage", "location", "control", "media"} - {scope}
    asyncio.run(run())


def test_withdraw_while_verifying_prevents_submission_without_losing_pairing(tmp_path, monkeypatch):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            check, release = threading.Event(), threading.Event()
            verify = FakeClient.verify_operate_pwd

            def delayed(client, vin):
                check.set()
                assert release.wait(5)
                return verify(client, vin)

            monkeypatch.setattr(FakeClient, "verify_operate_pwd", delayed)
            pending = asyncio.create_task(Phone(rt, car, token).submit({"kind": "find"}))
            try:
                assert await asyncio.to_thread(check.wait, 3)
                await rt.admin("control", {"device_id": rt.db.devices()[0]["device_id"],
                                           "vehicle_ref": car.ref, "enabled": False})
            finally:
                release.set()
            with pytest.raises(AppError, match="^forbidden$"):
                await pending
            assert not rt.account.client.sent
            vehicle, = await rt.service.handle("vehicles", {}, token)
            assert not vehicle["backendAccess"]["control"] and vehicle["grants"]["mileage"]
    asyncio.run(run())


def test_user_reads_current_state_without_recording(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            await rt.admin("record", {"vehicle_ref": car.ref, "record": False, "capacity": 60})
            before = car.sampling["samples"]
            body = {"vehicle_ref": car.ref, "refresh": False}
            assert (await rt.service.handle("state", body, token))["soc"] == 70
            calls = []

            def state(vin):
                calls.append(vin)
                return sample_frame(vin, soc=43)

            rt.account.client.get_car_state = state
            assert (await rt.service.handle("state", body, token))["soc"] == 70
            car.app_received_at = int((time.time() - 2400) * 1000)
            await rt.poll_once()
            assert not calls
            results = await asyncio.gather(*(rt.service.handle("state", body, token) for _ in range(5)))
            assert all(result["soc"] == 43 for result in results)
            assert calls == [car.vin]
            assert not car.app_collecting and car.sampling["samples"] == before
    asyncio.run(run())


def test_single_foreground_view_wakes_idle_runtime_without_recording(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            await rt.admin("record", {"vehicle_ref": car.ref, "record": False, "capacity": 60})
            phone = Phone(rt, car, token)
            before = car.sampling.copy()
            await phone.call("state")
            parked = rt.config.parked_seconds
            assert not car.polling and car.interval() == parked
            rt._wake.clear()
            view = str(uuid4())
            await phone.call("state", view_id=view)
            assert rt._wake.is_set() and car.polling and car.interval() == 6
            assert 0 < car._next - time.monotonic() <= 6
            due = car._next
            await phone.call("state", view_id=view)
            assert car._next == due  # renewing must not postpone the scheduled read

            polls = []
            complete = asyncio.Event()
            refresh = car.async_refresh

            async def observed(**kwargs):
                await refresh(**kwargs)
                polls.append(car.app_received_at)
                complete.set()

            car.async_refresh = observed
            rt.account.client.get_car_state = lambda vin: sample_frame(vin, soc=43)
            car._next = 0  # simulate a due tick without sleeping for six seconds
            rt._poll_task = asyncio.create_task(rt._poll_loop())
            await asyncio.wait_for(complete.wait(), 3)
            assert (await phone.call("state", view_id=view))["soc"] == 43
            await phone.call("state", end_view=view)
            assert not car.polling and car.interval() == parked
            car._next = 0
            await rt.poll_once()
            assert len(polls) == 1
            assert not car.app_collecting and not car.options["record"] and car.sampling == before
    asyncio.run(run())


def test_view_change_keeps_provider_error_backoff(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            phone = Phone(rt, car, token)
            await phone.call("state")
            attempts = []

            def fail(vin):
                attempts.append(vin)
                raise TimeoutError("synthetic outage")

            rt.account.client.get_car_state = fail
            with pytest.raises(AppError, match="^unavailable$"):
                await car.async_refresh()
            retry_at = car._next
            car.app_received_at -= 60_000
            view = str(uuid4())
            assert (await phone.call("state", view_id=view))["freshness"] == "offline"
            assert car._next == retry_at and car.app_views.active
            await rt.poll_once()
            assert attempts == [car.vin]
            with pytest.raises(AppError, match="^rate_limited$"):
                rt.account.rate_limited()
            assert car.interval() >= 120
            with pytest.raises(AppError, match="^rate_limited$"):
                await phone.call("state", view_id=view, refresh=True)
            await phone.call("state", end_view=view)
            assert car._next == retry_at and not car.app_views.active and attempts == [car.vin]
    asyncio.run(run())


def test_disconnected_startup_preserves_pairing_without_recording(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with single_vehicle(cfg) as (rt, car, token):
            await rt.admin("record", {"vehicle_ref": car.ref, "record": False, "capacity": 67})
            ref = car.ref
        retry = Runtime(cfg)
        client = retry.account.client
        client.vehicles = client.vehicles[:1]
        normal = client.get_vehicle_list
        reads = []
        client.get_car_state = lambda vin: reads.append(vin)

        def fail():
            raise TimeoutError("temporary connection failure")

        try:
            client.get_vehicle_list = fail
            await retry.start(polling=False)
            assert not retry.vehicles
            assert retry.problem == "upstream_unavailable"
            for op in ("info", "vehicles", "state", "control/verify", "control/submit"):
                with pytest.raises(AppError, match="^upstream_unavailable$"):
                    await retry.service.handle(op, {"vehicle_ref": ref}, token)
            assert await retry.service.handle("devices/access", {"vehicle_ref": ref}, token) == {
                "vehicleId": ref, "control": True}
            assert not retry.vehicles and not client.sent
            client.get_vehicle_list = normal
            retry._next_list = 0
            retry._poll_task = asyncio.create_task(retry._poll_loop())
            async with asyncio.timeout(3):
                while not retry.vehicles:
                    await asyncio.sleep(0.01)
            assert (await retry.service.handle("vehicles", {}, token))[0]["id"] == ref
            assert not reads and not retry.vehicles[ref].options["record"]
        finally:
            await retry.close()
    asyncio.run(run())
