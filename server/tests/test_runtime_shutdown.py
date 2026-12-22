"""Do not release the SQLCipher owner while handlers or maintenance still need it."""
import asyncio
from contextlib import closing
import time

import pytest

from server.runtime import Runtime
from server.simulation import sample_frame
from server.storage import ProcessLock, StorageStartupError
from server.tests.test_recording import active_drive, config, instance


def test_shutdown_drains_an_accepted_manual_completion(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        car = next(iter(rt.vehicles.values()))
        start = time.time() - 90
        tid = await active_drive(car, start)
        car.state = sample_frame(car.vin, start + 24, driving=True, step=4, odo=1201.2)
        entered, release = asyncio.Event(), asyncio.Event()
        archive = car.archive

        async def hold(op, *args):
            if op == "associate_observation":
                entered.set()
                await release.wait()
            return await archive(op, *args)

        async def complete():
            with rt.activity():
                async with car._poll:
                    previous = tid, car.trips.trips[-1].id
                    assert car.trips.finish_current(tid, car.state, start + 30)
                    await car.async_commit_trip_end(tid, start + 30, previous)

        monkeypatch.setattr(car, "archive", hold)
        action = asyncio.create_task(complete())
        await asyncio.wait_for(entered.wait(), 3)
        stopping = asyncio.create_task(rt.close())
        try:
            await asyncio.wait({stopping}, timeout=.05)
            assert not stopping.done() and rt.archive.ready
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(action, stopping), 5)
        async with instance(cfg) as (new, recovered):
            assert not new.db.read(recovered._outbox)
            rows = await recovered.archive("records_page", recovered.sync_vehicle_id)
            assert next(r for r in rows["records"] if r["record_id"] == tid)["phase"] == "completed"

    asyncio.run(run())


def test_cancelled_shutdown_during_backup_must_drain_and_release_owner_once(tmp_path):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        rt._maintenance_done.clear()
        stopping = asyncio.create_task(rt.close())
        await asyncio.sleep(0)
        stopping.cancel()
        await asyncio.sleep(0)
        try:
            assert not stopping.done() and rt.archive.ready
            with pytest.raises(StorageStartupError):
                ProcessLock(cfg.directory)
        finally:
            rt._maintenance_done.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stopping, 5)
            if rt.archive.ready:
                await rt.close()
        assert not rt.archive.ready and not rt.db._worker
        with closing(ProcessLock(cfg.directory)):
            await rt.close()

    asyncio.run(run())
