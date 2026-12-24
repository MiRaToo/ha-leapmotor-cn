"""Clock-controlled tests using the production recorder and SQLCipher stores."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import secrets
import time

import pytest
from sqlcipher3 import dbapi2 as cipher

from server.leap.app_models import AppError
from server.runtime import Runtime
from server.simulation import sample_frame
from server.storage import Config


def config(tmp_path):
    return Config(tmp_path / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True)


@asynccontextmanager
async def instance(cfg):
    rt = Runtime(cfg)
    try:
        await rt.start(polling=False)
        assert not rt.problem
        yield rt, next(iter(rt.vehicles.values()))
    finally:
        await rt.close()


async def record(rt, c, enabled):
    return await rt.admin("record", {"vehicle_ref": c.ref, "capacity": 61.5, "record": enabled})


async def feed(c, at, odo, *, driving=False, charging=False, soc=72, step=1, location=True):
    frame = sample_frame(c.vin, at, odo=odo, step=step, driving=driving, charging=charging, soc=soc)
    await c.capture(frame, at, location=location)


def test_disable_seals_trip_and_skips_unobserved_mileage(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg) as (rt, c):
            t = time.time()
            for step in range(6):
                await feed(c, t + step * 6, 1200 + step * .35, driving=True, step=step)
            assert c.trips.active
            trip_id = c.trips.active.id
            await record(rt, c, False)
            assert not c.trips.active and c.trips.get(trip_id).frozen
            assert c.trips.get(trip_id).distance_km == pytest.approx(1.75)
            assert c.sampling["paused"]
            before = c.sampling.copy()
            await c.async_refresh()
            assert c.state is not None and before == c.sampling
            assert not c.options["record"] and c.options["capacity"] == 61.5
        async with instance(cfg) as (rt, c):
            assert not c.options["record"]
            await record(rt, c, True)
            await feed(c, t - 900, 1194, driving=True)
            assert not c.trips.active  # old frame from before the user re-enabled recording
            await feed(c, t + 120, 1300)
            assert not c.trips.active and len(c.trips.trips) == 2 and not c.trips.gaps
            assert not c.sampling["paused"]
    asyncio.run(run())


def test_gap_separates_two_drives_without_fabricated_samples(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            t = time.time()
            for step in range(5):
                await feed(c, t + step * 6, 1200 + step * .3, driving=True, step=step)
            first = c.trips.active.id
            later = t + 3 * 86400
            await feed(c, later, 1300, driving=True)
            view = rt.status()["vehicles"][0]
            assert view["gap_count"] == 1
            assert view["last_gap"] == [int((t + 24) * 1000), int(later * 1000)]
            assert not c.trips.gaps
            trip = c.trips.get(first)
            assert trip.frozen and trip.ended_at < later and trip.distance_km == pytest.approx(1.2)
            assert c.trips.active.id != first and c.trips.active.start_odo == 1300
            assert len(c.trips.active_samples()) == 1
            page = await c.archive("bootstrap", c.sync_vehicle_id, None, 200)
            row = next(item["data"] for item in page["items"] if item["data"].get("record_id") == first)
            assert row["phase"] == "partial"
    asyncio.run(run())


def test_repeated_stale_and_out_of_order_readings_do_not_advance_trip(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            t = time.time()
            for step in range(6):
                await feed(c, t + step * 6, 1200 + step * 0.35, driving=True, step=step)
            seen = c.sampling["samples"]
            last = c.sampling["last_at"]
            trip_id = c.trips.active.id
            duplicate = sample_frame(c.vin, t + 30, driving=True, step=5, odo=1201.75)
            corrected = sample_frame(c.vin, t + 30, driving=True, step=6, odo=1201.8)
            out_of_order = sample_frame(c.vin, t + 12, driving=True, step=2, odo=1200.7)
            for i, frame in enumerate((duplicate, corrected, out_of_order, duplicate)):
                await c.capture(frame, t + 40 + i * 60, location=True)
            assert c.sampling["samples"] == seen and c.sampling["last_at"] == last
            assert c.sampling["unchanged"] == 4
            assert c.sampling["last_poll_at"] == int((t + 220) * 1000)
            await c.capture(duplicate, t + 400, location=True)
            assert c.sampling["paused"] and c.sampling["gaps"] == 1
            assert not c.trips.active and c.trips.get(trip_id).frozen
            assert c.trips.get(trip_id).distance_km == pytest.approx(1.75)
            await feed(c, t + 410, 1300)
            assert c.sampling["samples"] == seen + 1 and not c.sampling["paused"]
    asyncio.run(run())


def test_pause_and_restart_during_charging(tmp_path):
    async def run():
        cfg = config(tmp_path)
        t = time.time()
        async with instance(cfg) as (rt, c):
            await feed(c, t, 1200, charging=True)
            await feed(c, t + 60, 1200, charging=True)
            assert c.charges.active
            first = c.charges.active["id"]
            await record(rt, c, False)
            assert c.charges.active is None and c.charges.sessions[-1]["partial"]
            await record(rt, c, True)
            await feed(c, t + 180, 1200, charging=True)
            assert c.charges.active["id"] != first
            second = c.charges.active["id"]
        async with instance(cfg) as (rt, c):
            assert not c.charges.active
            assert c.charges.sessions[-1]["id"] == second and c.charges.sessions[-1]["partial"]
            page = await c.archive("bootstrap", c.sync_vehicle_id, None, 200)
            for name in (first, second):
                row = next(x["data"] for x in page["items"] if x["data"].get("record_id") == name)
                assert row["phase"] == "partial"
    asyncio.run(run())


def test_launch_and_short_stop_windows_cool_down(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            assert c.interval() == 60
            c.state = sample_frame(c.vin, extra={"1298": 0})
            c._adapt(False)
            assert c.interval() == 15
            c._boost_until = time.monotonic() - 1
            c._adapt(False)
            assert c.interval() == 60
            c.state = sample_frame(c.vin, driving=True)
            c._adapt(False)
            assert c.interval() == 15
            c.state = sample_frame(c.vin)
            c._adapt(True)
            assert c.interval() == 15
            c.state = sample_frame(c.vin, charging=True)
            c._adapt(False)
            assert c.interval() == 60
            rt.account._blocked_until = time.time() + 120
            assert c.interval() >= 120
    asyncio.run(run())


def test_polling_off_and_one_vin_failure(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            other = list(rt.vehicles.values())[1]
            rt.account.client.frames[c.vin] = sample_frame(other.vin)
            await rt.poll_once()
            assert c.car_state_problem == "vehicle_unavailable" and c.state is None
            assert other.state and not other.car_state_problem
            await record(rt, c, False)
            await record(rt, other, False)
            def fail(*_):
                raise AssertionError("disabled collectors cannot request a vehicle")
            rt.account.client.get_car_state = fail
            rt.account.client.get_vehicle_list = fail
            rt._next_list = 0
            rt._poll_task = asyncio.create_task(rt._poll_loop())
            await asyncio.sleep(0.03)
            assert not rt.problem and rt._next_list == 0
    asyncio.run(run())


def test_sampling_grant_change_stops_location_capture(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            t = time.time()
            await feed(c, t, 1200, driving=True, location=False)
            assert c.trips.active_samples()[-1][:2] == [None, None]
            page = await c.archive("bootstrap", c.sync_vehicle_id, None, 200)
            entry = next(x["data"] for x in page["items"] if x["data"].get("received_at_ms") == int(t * 1000)
                         and x["entity_type"] == "observation")
            assert not {"2", "3", "latitude", "longitude"}.intersection(entry["signals_raw"])
            assert entry["coordinate_system"] == "unknown"
    asyncio.run(run())


def test_reject_other_installation_key_and_mixed_mode(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg):
            with pytest.raises(RuntimeError):
                Runtime(cfg)
        with pytest.raises(Exception):
            Runtime(replace(cfg, key=secrets.token_bytes(32)))
        with pytest.raises(RuntimeError):
            Runtime(replace(cfg, simulation=False))
        async with instance(cfg) as (rt, c):
            assert len(c.charges.sessions) == 1 and len(c.trips.trips) == 1
    asyncio.run(run())


async def active_drive(car, at):
    for step in range(5):
        await feed(car, at + step * 6, 1200 + step * 0.30, driving=True, step=step)
    return car.trips.active.id


async def interruption_events(car, reason="storage_error"):
    page = await car.archive("bootstrap", car.sync_vehicle_id, None, 200)
    return [row["data"] for row in page["items"] if row["data"].get("business_code") == reason]


def test_actual_sqlcipher_full_recovers_without_rebuilding_archive(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            at = time.time() - 70
            first = await active_drive(car, at)
            info = await car.archive("info")
            previous = car.sampling["last_at"]

            def cap_pages():
                connection = rt.archive._c()
                old = connection.execute("PRAGMA max_page_count").fetchone()[0]
                pages = connection.execute("PRAGMA page_count").fetchone()[0]
                connection.execute(f"PRAGMA max_page_count={pages}")
                return old

            def restore_pages(old):
                rt.archive._c().execute(f"PRAGMA max_page_count={old}")

            old = rt.archive._executor.submit(cap_pages).result()
            try:
                frame = sample_frame(car.vin, at + 30, odo=1201.5, driving=True)
                # Force a page allocation in this private test database only.
                frame.native_raw["minBatteryTemp"] = "0" * 65536
                with pytest.raises(cipher.OperationalError, match="full"):
                    await car.capture(frame, at + 30, location=True)
            finally:
                rt.archive._executor.submit(restore_pages, old).result()
            assert car.interrupted and car.sampling["last_at"] == previous
            await feed(car, at + 36, 1300, driving=True)
            assert car.trips.get(first).frozen and car.trips.active.start_odo == 1300
            assert car.sampling["gaps"] == 1 and not car.interrupted
            assert len(await interruption_events(car)) == 1
            assert (await car.archive("info"))["dataset_id"] == info["dataset_id"]
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["ingest", "ledger", "associate_observation"])
def test_short_write_failure_isolated_by_vehicle_and_commit_stage(tmp_path, monkeypatch, stage):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            other = list(rt.vehicles.values())[1]
            at = time.time() - 80
            first = await active_drive(car, at)
            second = await active_drive(other, at)
            archive, write = car.archive, rt.db.write
            before = car.sampling["samples"]

            async def fail_archive(operation, *args):
                if operation == stage:
                    raise OSError("synthetic write failure")
                return await archive(operation, *args)

            def fail_ledger(values):
                if stage == "ledger" and f"ledger:{car.ref}:trips" in values:
                    raise OSError("synthetic ledger failure")
                return write(values)

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", fail_archive)
                fault.setattr(rt.db, "write", fail_ledger)
                results = await asyncio.gather(
                    feed(car, at + 30, 1201.5, driving=True, step=5),
                    feed(other, at + 30, 1201.5, driving=True, step=5), return_exceptions=True)
            assert isinstance(results[0], OSError) and results[1] is None
            assert car.record_problem == "archive_unavailable" and car.interrupted and not car.app_collecting
            recent = sample_frame(car.vin, at + 36, odo=1299, driving=True)
            assert not car.trips.can_finish_current(recent)
            assert not car.trips.finish_current(first, recent, at + 36)
            assert not other.interrupted and other.trips.active.id == second
            # A failed association occurs after the raw frame and ledger commit.
            committed = stage == "associate_observation"
            last = int((at + (30 if committed else 24)) * 1000)
            assert car.sampling["samples"] == before + committed and car.sampling["last_at"] == last
            assert rt.db.read(car._health_key)["last_at"] == last
            assert rt.db.read(other._health_key)["samples"] == before + 1
            assert not car._record.pending
            assert "synthetic" not in str(rt.status())
            await feed(car, at + 42, 1300, driving=True)
            assert not car.record_problem and not car.interrupted
            assert not car.trips.gaps and car.trips.active.id != first and car.trips.active.start_odo == 1300
            old = car.trips.get(first)
            assert old.frozen and old.distance_km == pytest.approx(1.5 if committed else 1.2)
            view, peer = rt.status()["vehicles"]
            assert view["gap_count"] == 1 and view["gap_reason"] == "storage_error"
            assert view["last_gap"] == [last, int((at + 42) * 1000)]
            assert not view["possible_gap_count"] and not peer["gap_count"]
            assert len(await interruption_events(car)) == 1 and not await interruption_events(other)
            page = await car.archive("bootstrap", car.sync_vehicle_id, None, 200)
            old_group = next(row["data"] for row in page["items"] if row["data"].get("record_id") == first)
            assert old_group["phase"] == "partial" and old_group["observation_count"] == 5 + committed
    asyncio.run(run())


def test_write_failure_retries_one_gap_even_when_recovery_transaction_fails(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            at = time.time() - 80
            first = await active_drive(car, at)
            archive, write = car.archive, rt.db.write

            async def no_ingest(operation, *args):
                if operation == "ingest":
                    raise OSError("disk full")
                return await archive(operation, *args)

            def no_seal(values):
                if values.get(car._health_key, {}).get("gap_end") and "last_ledger_at" in values:
                    raise OSError("disk full during recovery")
                return write(values)

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", no_ingest)
                fault.setattr(rt.db, "write", no_seal)
                for elapsed in (30, 36):
                    with pytest.raises(OSError):
                        await feed(car, at + elapsed, 1250, driving=True)
                fault.setattr(rt.db, "write", write)
                for elapsed in (42, 48):
                    with pytest.raises(OSError):
                        await feed(car, at + elapsed, 1250, driving=True)
            # A delayed copy of the failed reading must not restart the trip.
            stale = sample_frame(car.vin, at + 48, odo=1250, driving=True)
            await car.capture(stale, at + 54, location=True)
            assert not car.trips.active and car.sampling["paused"]
            await feed(car, at + 60, 1300, driving=True)
            assert car.trips.get(first).distance_km == pytest.approx(1.2)
            assert car.trips.active.start_odo == 1300
            assert len(await interruption_events(car)) == 1
            assert car.sampling["gaps"] == 1 and not car.interrupted
    asyncio.run(run())


def test_refresh_keeps_vehicle_state_but_splits_charging_on_write_failure(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            at = time.time() - 120
            await feed(car, at, 1200, charging=True)
            await feed(car, at + 60, 1200, charging=True)
            first = car.charges.active["id"]
            samples = car.sampling["samples"]
            archive = car.archive

            async def fail(operation, *args):
                if operation == "ingest":
                    raise OSError("temporary")
                return await archive(operation, *args)

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", fail)
                rt.account.client.frames[car.vin] = sample_frame(car.vin, charging=True)
                await car.async_refresh()
            assert car.state.charging and car.last_update_success and not car.app_collecting
            assert car.record_problem == "archive_unavailable" and car.sampling["samples"] == samples
            await feed(car, at + 180, 1200, charging=True)
            partial = car.charges.sessions[-1]
            assert partial["id"] == first and partial["partial"]
            assert int(partial["ended_at"] * 1000) == int((at + 60) * 1000)
            assert car.charges.active["id"] != first and not car.charges.active["intervals"]
            assert len(await interruption_events(car)) == 1
    asyncio.run(run())


def test_disable_during_archive_outage_keeps_pending_gap_after_restart(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        at = time.time() - 80
        async with instance(cfg) as (rt, car):
            first = await active_drive(car, at)
            last = car.sampling["last_at"]

            async def offline(*_args):
                raise OSError("not writable")

            monkeypatch.setattr(car, "archive", offline)
            with pytest.raises(OSError):
                await feed(car, at + 30, 1250, driving=True)
            await record(rt, car, False)
            assert not car.options["record"] and car.interrupted
            assert rt.db.read(car._health_key)["interruption"]
        async with instance(cfg) as (rt, car):
            assert not car.options["record"] and not car.interrupted
            assert car.sampling["gaps"] == 1 and not car.sampling.get("possible_gaps")
            assert car.sampling["last_at"] == last and car.trips.get(first).frozen
            assert car.trips.get(first).distance_km == pytest.approx(1.2)
            assert len(await interruption_events(car)) == 1
            await record(rt, car, True)
            await feed(car, time.time() + 6, 1300, driving=True)
            assert not car.trips.gaps and car.trips.active.start_odo == 1300
    asyncio.run(run())


def test_paused_retry_finishes_local_gap_without_vehicle_poll(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            await record(rt, list(rt.vehicles.values())[1], False)
            at = time.time() - 80
            first = await active_drive(car, at)
            before = car.sampling["samples"]
            calls = []

            async def offline(*_args):
                raise OSError("not writable")

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", offline)
                with pytest.raises(OSError):
                    await feed(car, at + 30, 1250, driving=True)
                await record(rt, car, False)
            assert car.interrupted
            api = rt.account.client
            monkeypatch.setattr(api, "get_car_state", lambda *args: calls.append("state"))
            monkeypatch.setattr(api, "get_vehicle_list", lambda *args: calls.append("vehicles"))
            car._retry_write_at = 0
            rt._poll_task = asyncio.create_task(rt._poll_loop())
            async with asyncio.timeout(3):
                while car.interrupted or car._poll.locked():
                    await asyncio.sleep(0.01)
            assert not calls and not car.options["record"] and not car.app_collecting
            assert not car.record_problem and not car.interrupted
            assert car.sampling["samples"] == before and car.sampling["gaps"] == 1
            assert car.trips.get(first).frozen and len(await interruption_events(car)) == 1
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["clean", "unclean", "confirmed", "unwritable", "long"])
def test_shutdown_marker_distinguishes_possible_and_confirmed_interruptions(tmp_path, monkeypatch, mode):
    async def run():
        cfg = config(tmp_path)
        if mode == "long":
            cfg = replace(cfg, directory=tmp_path / "commute", scenario="commute")
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            car = next(iter(rt.vehicles.values()))
            at = time.time() - (720 if mode == "long" else 70)
            first = await active_drive(car, at)

            def full(*_):
                raise OSError("all writes failed")

            if mode in ("confirmed", "unwritable"):
                with monkeypatch.context() as fault:
                    fault.setattr(rt.archive, "ingest", full)
                    if mode == "unwritable":
                        fault.setattr(rt.db, "write", full)
                    with pytest.raises(OSError):
                        await feed(car, at + 30, 1250, driving=True)
        finally:
            if mode == "clean":
                await rt.close()
            else:
                # Release the test process's resources without a graceful checkpoint.
                rt.archive.run("close")
                rt.archive.shutdown()
                rt.db.close()
                rt.lock.close()
        async with instance(cfg) as (rt, car):
            view = rt.status()["vehicles"][0]
            assert view["gap_count"] == int(mode in ("confirmed", "long"))
            assert view["possible_gap_count"] == int(mode in ("unclean", "unwritable"))
            assert len(await interruption_events(car, "unclean_shutdown")) == view["possible_gap_count"]
            assert len(await interruption_events(car)) == int(mode == "confirmed")
            assert len(await interruption_events(car, "sample_gap")) == int(mode == "long")
            if mode == "clean":
                assert car.trips.active.id == first
            else:
                assert car.trips.get(first).frozen and not car.trips.active
                await feed(car, time.time() + 1, 1300, driving=True)
                assert car.trips.active.id != first and car.trips.active.start_odo == 1300
    asyncio.run(run())


def test_record_and_capacity_patch_independently_and_only_publish_after_save(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg) as (rt, c):
            target = {"vehicle_ref": c.ref}
            for invalid in ({}, {"record": 1}, {"capacity": True}, {"capacity": 301}, {"pause_reason": "logout"}):
                with pytest.raises(AppError, match="invalid_format"):
                    await rt.admin("record", {**target, **invalid})
            await asyncio.gather(rt.admin("record", {**target, "record": False}),
                                 rt.admin("record", {**target, "capacity": 55.67}))
            assert c.options["record"] is False and "pause_reason" not in c.options
            assert c.options["capacity"] == c.trips.capacity_kwh == c.charges.capacity == 55.67
            write = rt.db.write

            def full(values):
                if "vehicles" in values:
                    raise OSError("out of space")
                write(values)

            with monkeypatch.context() as m:
                m.setattr(rt.db, "write", full)
                with pytest.raises(OSError):
                    await rt.admin("record", {**target, "record": True, "capacity": 88})
                assert not c.options["record"] and c.options["capacity"] == 55.67
                assert rt.db.read("vehicles")[c.vin] == c.options
        async with instance(cfg) as (rt, c):
            assert not c.options["record"]
            await rt.admin("record", {"vehicle_ref": c.ref, "record": True})
            assert c.options["record"] and c.options["capacity"] == 55.67
    asyncio.run(run())


def test_automatic_stop_survives_restart_and_only_explicit_resume_clears_it(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg) as (rt, c):
            vehicle = rt.account.client.vehicles[0]
            rt.account.client.vehicles[0] = replace(vehicle, raw={**vehicle.raw, "moduleRights": "200"})
            status = await rt.admin("refresh", {})
            assert status["vehicles"][0]["pause_reason"] == "forbidden"
            with pytest.raises(AppError, match="forbidden"):
                await rt.admin("record", {"vehicle_ref": c.ref, "record": True})
            await rt.admin("record", {"vehicle_ref": c.ref, "capacity": 50})
            assert not c.options["record"]
        async with instance(cfg) as (rt, c):
            assert rt.status()["vehicles"][0]["pause_reason"] == "forbidden"
            assert not c.options["record"] and c.options["capacity"] == 50
            status = await rt.admin("record", {"vehicle_ref": c.ref, "record": True})
            assert "pause_reason" not in status["vehicles"][0]
            assert "pause_reason" not in rt.db.read("vehicles")[c.vin]
            original = rt.account.client.vehicles.pop(0)
            await rt.admin("refresh", {})
            rt.account.client.vehicles.insert(0, original)
            status = await rt.admin("refresh", {})
            assert status["vehicles"][0]["pause_reason"] == "vehicle_unavailable"
            assert not status["vehicles"][0]["record"]
            # Exercise real logout logic against the local fake account only.
            peer = rt.account.client.vehicles[1].vin
            rt.config = replace(rt.config, simulation=False)
            await rt.admin("logout", {"confirm": True})
            saved = rt.db.read("vehicles")
            assert saved[c.vin]["pause_reason"] == "vehicle_unavailable"
            assert saved[peer]["pause_reason"] == "logout"
            assert all(not row["record"] for row in saved.values())
    asyncio.run(run())


def test_capacity_edit_cannot_restore_recording_after_revocation(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            async with c._poll:
                save = asyncio.create_task(rt.admin("record", {"vehicle_ref": c.ref, "capacity": 72}))
                await asyncio.sleep(0)
                assert rt._admin.locked() and not save.done()
                original = rt.account.client.vehicles[0]
                rt.account.client.vehicles[0] = replace(original, raw={**original.raw, "moduleRights": "200"})
                await rt.current_grants()
            await save
            stored = rt.db.read("vehicles")[c.vin]
            assert not stored["record"] and stored["capacity"] == 72
            assert stored["pause_reason"] == "forbidden"
    asyncio.run(run())


def test_saved_switch_remains_visible_when_archive_event_fails(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            async def fail(*args):
                raise OSError("archive unavailable")

            monkeypatch.setattr(c, "event", fail)
            status = await rt.admin("record", {"vehicle_ref": c.ref, "record": False})
            assert not status["vehicles"][0]["record"] and not rt.db.read("vehicles")[c.vin]["record"]
            assert status["vehicles"][0]["problem"] == "archive_unavailable"
    asyncio.run(run())


def test_first_login_records_only_new_authorized_vehicles(tmp_path, monkeypatch):
    """Exercise the real sign-in path without contacting the provider."""
    from server.account import Account
    from server.tests.test_account import Provider

    provider = Provider()
    cars = provider.list_result["data"]["sharedcars"]
    cars[0]["moduleRights"] = "400"
    cars.append({"vin": "TEST0000000000002", "carId": "c2", "moduleRights": "300"})
    monkeypatch.setattr("server.runtime.Account", lambda db: Account(db, provider))
    cfg = replace(config(tmp_path), simulation=False)

    async def login(rt):
        await rt.admin("sms", {"phone": "10000000000"})
        return (await rt.admin("login", {"code": "123456"}))["vehicles"]

    async def run():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            rows = await login(rt)
            assert [row["record"] for row in rows] == [True, False]
            assert [rt.db.read("vehicles")[car["vin"]]["record"] for car in cars] == [True, False]
            await rt.admin("record", {"vehicle_ref": rows[0]["vehicle_ref"], "record": False})
        finally:
            await rt.close()

        cars[1]["moduleRights"] = "400"
        cars.append({"vin": "TEST0000000000003", "carId": "c3", "viewPermissionList": "305"})
        async with instance(cfg) as (rt, _):
            assert [row["record"] for row in rt.status()["vehicles"]] == [False, False, True]
            await rt.admin("logout", {"confirm": True})
            rt.account._last_sms -= 61  # Simulate the wait between SMS requests.
            rows = await login(rt)
            assert all(not row["record"] for row in rows)
            assert rows[2]["pause_reason"] == "logout"

    asyncio.run(run())


def test_admin_diagnosis_is_read_only_and_recovers_after_failure(tmp_path, monkeypatch):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            t = time.time()
            frame = sample_frame(car.vin, t)
            rt.account.client.frames[car.vin] = frame
            await car.async_refresh()
            await car.async_refresh()
            previous = car.sampling.copy()
            assert previous["unchanged"] >= 1
            assert rt.status()["vehicles"][0]["health"]["sample"] == "repeated"
            for code, reason in [(-1, "network"), (500, "rejected"), (200, "empty")]:
                rt.account.client.frames[car.vin] = replace(frame, resp_code=code, raw={})
                with pytest.raises(AppError, match="^unavailable$"):
                    await car.async_refresh()
                view = (await rt.admin("status", {}))["vehicles"][0]
                assert view["problem"] == "unavailable" and view["health"]["read_error"] == reason
                assert view["health"]["retry_at"] > view["health"]["failed_at"] >= view["received_at"]
                assert view["last_sample"] == previous["last_at"]
            with monkeypatch.context() as patch:
                def timeout(vin):
                    raise TimeoutError("private upstream text")
                patch.setattr(rt.account.client, "get_car_state", timeout)
                with pytest.raises(AppError, match="^unavailable$"):
                    await car.async_refresh()
                patch.setattr(rt.account, "vehicles", lambda *_: pytest.fail("unexpected cloud read"))
                for _ in range(2):
                    status = await rt.admin("status", {})
                    assert status["vehicles"][0]["health"]["read_error"] == "timeout"
                    assert "private upstream text" not in str(status)
                assert car.sampling == previous and car.options["record"]
            rt.account.client.frames[car.vin] = sample_frame(car.vin, t + 1)
            await car.async_refresh()
            after = rt.status()["vehicles"][0]
            assert not after["problem"] and after["health"]["sample"] == "accepted"
            assert not any(after["health"][key] for key in ("failed_at", "retry_at", "read_error"))
            assert after["unchanged"] == previous["unchanged"]
            assert after["samples"] == previous["samples"] + 1
    asyncio.run(run())


def test_admin_separates_delayed_receipt_and_different_skipped_frames(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            t = time.time()
            await feed(car, t, 1200)
            car.app_received_at = int(t * 1000)
            for offset, reason in [(0, "repeated"), (-10, "older"), (5, "expired"), (0, "missing_time")]:
                state = sample_frame(car.vin, t + offset)
                if reason == "missing_time":
                    state = replace(state, raw={}, source_timestamps={}, collect_time=0)
                # An expired response can still have a timestamp newer than the last sample.
                if reason == "expired":
                    car.sampling["last_poll_at"] = int((t + 1830) * 1000)
                await car.capture(state, t + (1850 if reason in ("expired", "missing_time") else 10), location=False)
                assert rt.status()["vehicles"][0]["health"]["sample"] == reason
            assert not car.recording_health(car.app_received_at + 60_000)["delayed"]
            assert car.recording_health(car.app_received_at + 600_000)["delayed"]
            assert not car.sampling.get("gaps")
            assert car.sampling["unchanged"] == 4
            await record(rt, car, False)
            car.app_received_at -= 3_600_000
            await record(rt, car, True)
            assert not rt.status()["vehicles"][0]["health"]["delayed"]
            with pytest.raises(AppError, match="rate_limited"):
                rt.account.rate_limited()
            view = await rt.admin("status", {})
            assert view["problem"] == "rate_limited"
            assert view["vehicles"][0]["health"]["retry_at"] > view["checked_at"]
    asyncio.run(run())
