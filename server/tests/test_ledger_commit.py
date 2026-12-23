"""Encrypted, local-only recorder tests. No calls to the vehicle service."""
import asyncio
from contextlib import closing
from dataclasses import replace
from threading import Event, get_ident
import time

import pytest

from server import backup, runtime
from server.leap.app_models import AppError
from server.runtime import Runtime
from server.simulation import sample_frame
from server.storage import ProtectedArchive, Records, open_database
from server.tests.test_recording import active_drive, config, feed, instance


class PowerLoss(BaseException):
    """Bypass every normal I/O-error retry, like a process disappearing."""


def stop_abruptly(rt):
    rt.archive.run("close")
    rt.archive.shutdown()
    rt.db.close()
    rt.lock.close()


def test_stale_event_binding_preserves_interruption_until_restart_and_never_marks_peer(tmp_path):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        car, peer = rt.vehicles.values()
        own_id, other_id = car.sync_vehicle_id, peer.sync_vehicle_id

        def cursor(vid):
            page = rt.archive.run("bootstrap", vid, None, 200)
            while page["has_more"]:
                page = rt.archive.run("bootstrap", vid, page["next_page_token"], 200)
            return page["cursor"]

        try:
            own, other = cursor(own_id), cursor(other_id)
            peer.options["record"] = False
            car.options["record"] = True
            car.sync_vehicle_id = other_id
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                await car.event("poll_failed", status="failed", business_code="unavailable")
            start = time.time()
            await car._remember_interruption(start)
            marker = car.interrupted["id"]
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                await car.recover_interruption(start + 1)
            assert rt.db.read(car._health_key)["interruption"]["id"] == marker
            assert not rt.archive.run("pull", other_id, other)["changes"]
        finally:
            await rt.close()
        # No stale collector_stopped should have been emitted during shutdown.
        archive = ProtectedArchive(cfg.directory / "archive.sqlite", cfg.key)
        archive.run("open")
        try:
            assert not archive.run("pull", other_id, other)["changes"]
        finally:
            archive.run("close")
            archive.shutdown()
        async with instance(cfg) as (rt, car):
            assert car.sync_vehicle_id == own_id and not car.interrupted
            await car.recover_interruption(start + 2)
            # The old internal call shape remains idempotent after the VIN-aware retry.
            rt.archive.run("record_interruption", own_id, marker, int(start * 1000), "storage_error")
            rows = rt.archive.run("pull", own_id, own)["changes"]
            assert [row["data"]["event"] for row in rows if row["entity_id"] == marker] == ["poll_failed"]
            assert not any(row["entity_id"] == marker for row in rt.archive.run("pull", other_id, other)["changes"])

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["trip", "charge"])
@pytest.mark.parametrize("cut", ["after_ledger", "after_association", "before_ack"])
def test_outbox_replays_exactly_the_committed_sample_after_restart(tmp_path, monkeypatch, kind, cut):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        car, peer = rt.vehicles.values()
        peers_before = peer.sampling["samples"]
        start = time.time() - 70

        async def append(step):
            await feed(car, start + 6 * step, 1200 + (step * .4 if kind == "trip" else 0),
                       step=step, driving=kind == "trip", charging=kind == "charge")

        try:
            for i in range(5):
                await append(i)
            rid = car.trips.active.id if kind == "trip" else car.charges.active["id"]
            call, write = car.archive, rt.db.write

            async def crash(op, *args):
                if op != "associate_observation" or args[1] != kind or cut == "before_ack":
                    return await call(op, *args)
                if cut == "after_association":
                    await call(op, *args)
                raise PowerLoss()

            def no_ack(values):
                if cut == "before_ack" and car._outbox in values and values[car._outbox] is None:
                    raise PowerLoss()
                write(values)

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", crash)
                fault.setattr(rt.db, "write", no_ack)
                with pytest.raises(PowerLoss):
                    await append(5)
            intent = rt.db.read(car._outbox)
            assert len(intent["links"]) == 1
            assert intent["links"][0][:2] == [kind, rid]
            committed_oid = intent["links"][0][2]
            assert rt.db.read(car._health_key)["last_at"] == int((start + 30) * 1000)
            assert not rt.db.read(peer._outbox)
        finally:
            stop_abruptly(rt)
        for _ in range(2):
            async with instance(cfg) as (rt, car):
                assert rt.db.read(car._outbox) is None
                assert list(rt.vehicles.values())[1].sampling["samples"] == peers_before
                link = await car.archive("membership_page", car.sync_vehicle_id, kind, rid)
                assert link["membership_revision"] == link["observation_count"] == 6
                assert link["observation_ids"][-1] == committed_oid
                rows = await car.archive("records_page", car.sync_vehicle_id)
                assert next(r for r in rows["records"] if r["record_id"] == rid)["phase"] == "partial"

    asyncio.run(run())


@pytest.mark.parametrize("cut", ["ledger", "archive"])
def test_manual_end_persists_identity_and_never_copies_an_unrelated_sample(tmp_path, monkeypatch, cut):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        car = next(iter(rt.vehicles.values()))
        now = time.time() - 80
        try:
            tid = await active_drive(car, now)
            car.state = sample_frame(car.vin, now + 24, driving=True, step=4, odo=1201.2)
            link = await car.archive("membership_page", car.sync_vehicle_id, "trip", tid)
            previous = (tid, car.trips.trips[-1].id)
            write, call = rt.db.write, car.archive

            def ledger_failure(values):
                if cut == "ledger" and car._outbox in values:
                    raise PowerLoss()
                write(values)

            async def archive_failure(operation, *args):
                if operation == "associate_observation":
                    assert cut == "archive" and args[2] == tid and args[3] is None
                    raise PowerLoss()
                return await call(operation, *args)

            with monkeypatch.context() as fault:
                fault.setattr(rt.db, "write", ledger_failure)
                fault.setattr(car, "archive", archive_failure)
                async with car._poll:
                    assert car.trips.finish_current(tid, car.state, now + 30)
                    with pytest.raises(PowerLoss):
                        await car.async_commit_trip_end(tid, now + 30, previous)
            assert bool(rt.db.read(car._outbox)) == (cut == "archive")
            rows = await car.archive("records_page", car.sync_vehicle_id)
            assert next(r for r in rows["records"] if r["record_id"] == tid)["phase"] == "recording"
        finally:
            stop_abruptly(rt)
        async with instance(cfg) as (rt, car):
            assert rt.db.read(car._outbox) is None
            assert await car.archive("membership_page", car.sync_vehicle_id, "trip", tid) == link
            assert car.trips.get(tid).manually_ended == (cut == "archive")
            rows = await car.archive("records_page", car.sync_vehicle_id)
            phase = next(r for r in rows["records"] if r["record_id"] == tid)["phase"]
            assert phase == ("completed" if cut == "archive" else "partial")

    asyncio.run(run())


def test_serialized_writes_do_not_block_loop_or_alias_shared_data(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            main = get_ident()
            threads, order = set(), []
            entered, release = Event(), Event()
            write = rt.db.write

            def slow(values):
                threads.add(get_ident())
                if "ledger:one" in values:
                    entered.set()
                    assert release.wait(6)
                order.append(next(iter(values)))
                write(values)

            first, second = Records(rt.db), Records(rt.db)
            value = {"q": [1, 2]}
            first.store("ledger:one").async_delay_save(lambda: value)
            second.store("ledger:two").async_delay_save(lambda: {"q": [3]})
            with monkeypatch.context() as fault:
                fault.setattr(rt.db, "write", slow)
                t1 = asyncio.create_task(first.flush())
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    value["q"].append(4)
                    t2 = asyncio.create_task(second.flush())
                    await asyncio.sleep(0)
                    assert not t1.done() and not t2.done()
                    assert rt.db.read("instance") == rt.db.instance and rt.status()["vehicles"]
                    assert not rt.db.read("ledger:one")
                finally:
                    release.set()
                await asyncio.gather(t1, t2)
            assert main not in threads and len(threads) == 1 and order == ["ledger:one", "ledger:two"]
            assert rt.db.read("ledger:one") == {"q": [1, 2]}
            assert rt.db.read("ledger:two") == {"q": [3]}

    asyncio.run(run())


def test_call_cancellation_cannot_leave_a_writer_running_after_poll_lock(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            started, release = Event(), Event()
            write = rt.db.write

            def blocked(values):
                if values.get(car._outbox):
                    started.set()
                    assert release.wait(6)
                return write(values)

            async def poll():
                async with car._poll:
                    await feed(car, time.time(), 1200.4, driving=True)

            with monkeypatch.context() as fault:
                fault.setattr(rt.db, "write", blocked)
                task = asyncio.create_task(poll())
                try:
                    assert await asyncio.to_thread(started.wait, 3)
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert car._poll.locked() and not task.done()
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not car._poll.locked()
            assert car.trips.active and not car.interrupted and not rt.db.read(car._outbox)
            link = await car.archive("membership_page", car.sync_vehicle_id, "trip", car.trips.active.id)
            assert link["observation_count"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["trip", "charge"])
@pytest.mark.parametrize("cut", ["mark_failure", "record_interruption"])
def test_cancellation_during_error_handling_keeps_committed_members_and_boundaries(tmp_path, monkeypatch, kind, cut):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            started, release = Event(), Event()
            write, call = rt.db.write, car.archive
            start = time.time() - 90
            failed = []

            async def append(step):
                async with car._poll:
                    await feed(car, start + step * 6, 1200 + (step * .3 if kind == "trip" else 0),
                               driving=kind == "trip", charging=kind == "charge", step=step)

            for step in range(5):
                await append(step)
            rid = car.trips.active.id if kind == "trip" else car.charges.active["id"]

            def block_marker(values):
                if cut == "mark_failure" and (values.get(car._health_key) or {}).get("interruption"):
                    started.set()
                    assert release.wait(6)
                write(values)

            async def interrupt(op, *args):
                if op == "associate_observation" and not failed:
                    failed.append(args[3])
                    raise OSError("synthetic failure after committing the sixth sample")
                if cut == "record_interruption" and op == "record_interruption":
                    started.set()
                    assert await asyncio.to_thread(release.wait, 6)
                return await call(op, *args)

            async def recovery():
                async with car._poll:
                    await car.recover_interruption(start + 40)

            with monkeypatch.context() as fault:
                fault.setattr(rt.db, "write", block_marker)
                fault.setattr(car, "archive", interrupt)
                if cut == "mark_failure":
                    task = asyncio.create_task(append(5))
                else:
                    with pytest.raises(OSError):
                        await append(5)
                    task = asyncio.create_task(recovery())
                try:
                    assert await asyncio.to_thread(started.wait, 4)
                    task.cancel()
                    await asyncio.sleep(0)
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

            await recovery()
            assert not car.interrupted and not rt.db.read(car._outbox)
            assert rt.db.read(car._health_key)["gaps"] == 1
            page = await car.archive("membership_page", car.sync_vehicle_id, kind, rid)
            assert page["observation_count"] == page["membership_revision"] == 6
            assert page["observation_ids"][-1] == failed[0]
            rows = await car.archive("records_page", car.sync_vehicle_id)
            assert next(r for r in rows["records"] if r["record_id"] == rid)["phase"] == "partial"

    asyncio.run(run())


def test_sqlcipher_reader_backup_restore_and_cancelled_maintenance_drain(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        rt = Runtime(cfg)
        await rt.start(polling=False)
        car = next(iter(rt.vehicles.values()))
        first = await car.archive("bootstrap", car.sync_vehicle_id, None, 2)
        assert first["has_more"]

        def inspect_reader():
            reader = rt.archive._c()
            assert reader.execute("PRAGMA cipher_version").fetchone()[0]
            assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
            assert reader.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert not reader.in_transaction

        rt.archive._reader.submit(inspect_reader).result()
        t = time.time()
        tid = await active_drive(car, t - 70)
        snapshot = runtime.snapshot
        target = tmp_path / "snapshot.leapmore-backup"
        started, release = Event(), Event()

        def held_snapshot(config, output):
            started.set()
            assert release.wait(6)
            snapshot(config, output)

        with monkeypatch.context() as fault:
            fault.setattr(runtime, "snapshot", held_snapshot)
            export = asyncio.create_task(rt.export(target))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                export.cancel()
                await asyncio.sleep(0)
                assert rt._maintenance and not export.done()
                with pytest.raises(AppError, match="unavailable"):
                    with rt.activity():
                        pytest.fail("maintenance must reject new calls")
                closing_rt = asyncio.create_task(rt.close())
                await asyncio.sleep(0)
                assert not closing_rt.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await export
            await asyncio.wait_for(closing_rt, 4)
        assert not rt.archive.ready and not rt.db._worker
        assert target.is_file()
        restored = await asyncio.to_thread(backup.restore, cfg, target)
        restored_cfg = replace(cfg, directory=cfg.base / ("import-" + restored) / cfg.subdir, restore_id=restored)
        with closing(open_database(restored_cfg.directory / "archive.sqlite", cfg.key, existing=True)) as raw:
            assert raw.execute("SELECT COUNT(*) FROM record_observations WHERE record_id=?", (tid,)).fetchone()[0] == 5
        async with instance(restored_cfg) as (copy, c):
            assert not copy.db.devices() and not c.options["record"]
            assert (await c.archive("bootstrap", c.sync_vehicle_id, first["next_page_token"], 2))["items"]
            assert (await c.archive("membership_page", c.sync_vehicle_id, "trip", tid))["observation_count"] == 5

    asyncio.run(run())
