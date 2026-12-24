"""Synthetic vehicles and temporary encrypted stores only."""
import asyncio
from dataclasses import replace
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from server import backup, collector, runtime
from server.runtime import Runtime
from server.simulation import sample_frame
from server.storage import Database
from server.tests.test_access_races import config, single_vehicle
from server.tests.test_recording import instance
from server.tests.test_simulation_controls import Phone


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.005)


def test_blocked_car_cannot_delay_siblings_or_start_parallel_reads(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, fast):
            slow = next(c for c in rt.vehicles.values() if c is not fast)
            start = time.monotonic()
            elapsed = 0
            # Only the recorder's clock moves. Asyncio timeouts still use real time.
            clock = SimpleNamespace(monotonic=lambda: start + elapsed, time=time.time)
            monkeypatch.setattr(runtime, "time", clock)
            monkeypatch.setattr(collector, "time", clock)
            polls = {fast.vin: [], slow.vin: []}
            release = threading.Event()

            def state(vin):
                polls[vin].append(elapsed)
                if vin == slow.vin:
                    assert release.wait(8)
                return sample_frame(vin)

            rt.account.client.get_car_state = state
            fast.app_views.update("synthetic-device", str(uuid4()))
            rt._poll_task = asyncio.create_task(rt._poll_loop())
            try:
                await until(lambda: polls[slow.vin] and polls[fast.vin] and fast.ref not in rt._vehicle_jobs)
                for tick in (15, 30, 45):
                    elapsed = tick
                    rt._wake.set()
                    await until(lambda: polls[fast.vin][-1] == tick and fast.ref not in rt._vehicle_jobs)
                assert polls[fast.vin] == [0, 15, 30, 45] and polls[slow.vin] == [0]
                assert list(rt._vehicle_jobs) == [slow.ref]
            finally:
                release.set()
            await rt._drain_vehicle_jobs()
            assert fast.last_update_success and slow.last_update_success

    asyncio.run(run())


def hold_capture(car):
    entered, release = asyncio.Event(), asyncio.Event()
    capture = car.capture

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        await capture(*args, **kwargs)

    car.capture = blocked
    return entered, release


def test_capture_publishes_freshness_before_io_and_manual_refresh_still_fetches(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            entered, release = hold_capture(car)
            phone = Phone(rt, car, token)
            calls = []

            def state(vin):
                calls.append(vin)
                return (sample_frame(vin, time.time() - 7200, soc=25) if len(calls) == 1
                        else sample_frame(vin, soc=26))

            rt.account.client.get_car_state = state
            first = asyncio.create_task(phone.call("state", refresh=True))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert not car.app_refresh_due
                await asyncio.wait_for(rt.poll_once(), 2)
                latest = await asyncio.wait_for(phone.call("state"), 2)
                assert latest["soc"] == 25 and latest["freshness"] == "stale"
                assert calls == [car.vin] and not first.done()
            finally:
                release.set()
                await first
            fresh = await phone.call("state", refresh=True)
            assert fresh["soc"] == 26 and fresh["freshness"] == "fresh"
            assert calls == [car.vin, car.vin]

    asyncio.run(run())


def test_explicit_read_after_publication_waits_for_persistence_then_fetches(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            phone = Phone(rt, car, token)
            entered, release = hold_capture(car)
            calls = []
            manual = asyncio.Event()
            refresh = car.async_refresh

            async def observe(*, scheduled=False):
                if not scheduled:
                    manual.set()
                await refresh(scheduled=scheduled)

            def state(vin):
                calls.append(vin)
                return sample_frame(vin, soc=70 + len(calls))

            car.async_refresh = observe
            rt.account.client.get_car_state = state
            await rt.poll_once(wait=False)
            try:
                await asyncio.wait_for(entered.wait(), 3)
                explicit = asyncio.create_task(phone.call("state", refresh=True))
                await asyncio.wait_for(manual.wait(), 3)
                assert not explicit.done() and len(calls) == 1
            finally:
                release.set()
            assert (await explicit)["soc"] == 72 and calls == [car.vin, car.vin]

    asyncio.run(run())


def test_unexpected_failure_cannot_force_an_immediate_retry(tmp_path):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, _token):
            calls = []

            async def fail(**kwargs):
                calls.append(kwargs)
                raise RuntimeError("failure before normal retry handling")

            car.async_refresh = fail
            await rt.poll_once()
            await rt.poll_once()
            assert calls == [{"scheduled": True}] and car._next > time.monotonic()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["newer_frame", "end_view", "removed", "rate_limited", "reauth"])
def test_timer_rechecks_eligibility_after_waiting_for_the_vehicle_lock(tmp_path, change):
    async def run():
        async with single_vehicle(config(tmp_path)) as (rt, car, token):
            phone = Phone(rt, car, token)
            if change == "end_view":
                await rt.admin("record", {"vehicle_ref": car.ref, "record": False, "capacity": 60})
            view = str(uuid4())
            await phone.call("state", view_id=view)
            started = asyncio.Event()
            refresh = car.async_refresh
            calls = []

            async def observe(*, scheduled=False):
                assert scheduled
                started.set()
                await refresh(scheduled=True)

            car.async_refresh = observe
            rt.account.client.get_car_state = lambda vin: calls.append(vin)
            car._next = 0
            async with car._poll:
                await rt.poll_once(wait=False)
                await asyncio.wait_for(started.wait(), 2)
                if change == "newer_frame":
                    car._next = time.monotonic() + 6
                elif change == "end_view":
                    await phone.call("state", end_view=view)
                    assert not car.polling
                elif change == "removed":
                    await rt._limit_grants([])
                    assert not car.app_views.active and car.state is None and not car.polling
                elif change == "rate_limited":
                    rt.account._blocked_until = time.time() + 60
                else:
                    rt.db.write({"reauth": True})
            await rt._drain_vehicle_jobs()
            assert not rt._vehicle_jobs and not calls

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["stop", "export", "cancel_export"])
def test_stop_and_snapshot_wait_for_the_recorder_without_cancelling_it(tmp_path, operation):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        rt.account.client.vehicles = rt.account.client.vehicles[:1]
        await rt.start(polling=False)
        car, = rt.vehicles.values()
        before = car.sampling["samples"]
        entered, release = hold_capture(car)
        path = tmp_path / "sample.leapmore-backup"
        action = None
        try:
            rt._poll_task = asyncio.create_task(rt._poll_loop())
            await asyncio.wait_for(entered.wait(), 3)
            action = asyncio.create_task(rt.close() if operation == "stop" else rt.export(path))
            await until(lambda: rt._maintenance or rt._stopping)
            assert not action.done() and not path.exists() and car.ref in rt._vehicle_jobs
            if operation == "cancel_export":
                action.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await action
                assert not rt._maintenance and not rt._vehicle_jobs[car.ref].done()
            release.set()
            if operation != "cancel_export":
                await asyncio.wait_for(action, 4)
            await rt._drain_vehicle_jobs()
            assert car.sampling["samples"] == before + 1 and not rt._vehicle_jobs
            if operation == "export":
                restored = await asyncio.to_thread(backup.restore, cfg, path)
                copy = Database(replace(cfg, directory=cfg.base / ("import-" + restored) / "simulation"))
                try:
                    assert copy.read(car._health_key)["samples"] == before + 1
                finally:
                    copy.close()
        finally:
            release.set()
            if action is not None and not action.done():
                await action
            if not rt._stopping:
                await rt.close()

    asyncio.run(run())
