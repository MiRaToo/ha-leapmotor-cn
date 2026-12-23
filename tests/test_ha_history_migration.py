"""Exercise the entry-owned migration against real SQLite without a HA installation."""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from test_sync_ws_contract import archive_module
from test_trips import FakeStore, T0, Trip, recorder
from charging import ChargeRecorder

BASE = Path(__file__).resolve().parents[1] / "custom_components/leapmotor"


def _entry_functions(monkeypatch, sleep):
    pkg = ModuleType("_offline_history_setup")
    pkg.__path__ = [str(BASE)]
    monkeypatch.setitem(sys.modules, pkg.__name__, pkg)
    path = BASE / "__init__.py"
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if getattr(n, "name", "") in (
        "_async_import_sync_history", "_async_retry_sync_history")]
    env = {"__package__":pkg.__name__, "log":logging, "asyncio":SimpleNamespace(sleep=sleep)}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), env)
    return env


def test_recovered_migration_checks_missing_ids_before_loading_tracks(monkeypatch, tmp_path):
    archive = archive_module.SyncArchive(tmp_path / "history.sqlite")
    archive.run("open")
    try:
        rec = recorder()
        vid = archive.run("ensure_vehicle", rec.vin)
        rec.trips = [Trip(id=rid, started_at=T0, point_count=2)
                     for rid in ("deleted", "existing", "missing")]
        archive.run("delete_entity", vid, "record", "deleted", "trip", True)
        archive.run("import_legacy", vid, "trip", "existing", [], {})
        archive.run("import_legacy", vid, "charge", "known", [], {})
        coord = SimpleNamespace(vin=rec.vin, sync_archive=archive, sync_vehicle_id="", trips=rec,
                                charges=SimpleNamespace(vin=rec.vin, sessions=[{"id":"known"},{"id":"new"}]))
        archive.ready = False
        delays, tracks, imports = [], [], []

        async def sleep(delay):
            delays.append(delay)
            assert len(delays) <= 2
            archive.ready = True
            coord.sync_vehicle_id = vid

        async def job(fn, operation, *args):
            if operation == "legacy_pending" and len(delays) == 1:
                raise OSError("transient migration error")
            if operation == "import_legacy":
                imports.append((args[1], args[2]))
            return fn(operation, *args)

        async def track(tid, limit):
            tracks.append(tid)
            return [[31,121], [31,122]]

        rec.track = track
        hass = SimpleNamespace(async_add_executor_job=job)
        methods = _entry_functions(monkeypatch, sleep)
        asyncio.run(methods["_async_retry_sync_history"](hass, coord))
        assert delays == [60, 60] and tracks == ["missing"]
        assert imports == [("trip", "missing"), ("charge", "new")]
        assert archive.run("vehicles")[0]["migration_status"] == "complete"
        assert asyncio.run(methods["_async_import_sync_history"](hass, coord))
        assert tracks == ["missing"] and len(imports) == 2
        rows = archive.run("records_page", vid)["records"]
        assert {r["record_id"] for r in rows} == {"existing", "missing", "known", "new"}
        rec.trips.append(Trip(id="not-committed", started_at=T0, point_count=2))
        rec._sync_dirty = True
        assert not asyncio.run(methods["_async_import_sync_history"](hass, coord))
        assert tracks == ["missing"] and len(imports) == 2
    finally:
        archive.run("close")
        archive.shutdown()


@pytest.mark.parametrize("owner", ["entry", "trips", "charges"])
@pytest.mark.parametrize("bad_vin", [None, "   ", "OTHER"])
def test_missing_or_inconsistent_store_identity_cannot_start_migration(monkeypatch, owner, bad_vin):
    rec = recorder()
    coord = SimpleNamespace(vin=rec.vin, sync_vehicle_id="retained-selector", sync_archive=SimpleNamespace(run=None),
                            trips=rec, charges=SimpleNamespace(vin=rec.vin, sessions=[]))
    target = coord if owner == "entry" else getattr(coord, owner)
    target.vin = bad_vin
    calls = []

    async def job(*args):
        calls.append(args)

    migrate = _entry_functions(monkeypatch, None)["_async_import_sync_history"]
    assert not asyncio.run(migrate(SimpleNamespace(async_add_executor_job=job), coord))
    assert not calls and coord.sync_vehicle_id == "retained-selector"


@pytest.mark.parametrize("account", ["", "next-account"])
def test_wrong_archive_vehicle_defers_until_rebind_and_keeps_account_data_out(monkeypatch, tmp_path, account):
    archive = archive_module.SyncArchive(tmp_path / "history.sqlite")
    archive.run("open")
    try:
        rec = recorder()
        own = archive.run("ensure_vehicle", rec.vin)
        other = archive.run("ensure_vehicle", "OTHER")
        archive.run("set_migration_status", other, "partial")
        rec.trips = [Trip(id="old-trip", started_at=T0, ended_at=T0+6, point_count=1)]
        # Old rows lack a VIN. Their Store is bound to the VIN. Account-only
        # official billing data must not travel with retained sensor samples.
        store = FakeStore({"account_scope": "previous-account", "sessions": [
            {"id": "old-charge", "started_at": T0, "intervals": [],
             "power_samples": [[T0, 9]], "soc_samples": [81], "official": {"kwh": 777}},
        ]})
        charges = ChargeRecorder(None, rec.vin, 67, store=store, timezone=ZoneInfo("UTC"), account_scope=account)
        asyncio.run(charges.async_load())
        assert "official" not in charges.sessions[0]
        coord = SimpleNamespace(vin=f" {rec.vin.lower()} ", sync_vehicle_id=other, sync_archive=archive,
                                trips=rec, charges=charges)
        loads = []

        async def track(tid, limit):
            loads.append(tid)
            return [[31, 121, 20, T0, 80]]

        async def job(fn, operation, *args):
            assert args[-1] == rec.vin
            return fn(operation, *args)

        rec.track = track
        migrate = _entry_functions(monkeypatch, None)["_async_import_sync_history"]
        hass = SimpleNamespace(async_add_executor_job=job)
        assert not asyncio.run(migrate(hass, coord))
        assert not loads and not coord.sync_vehicle_id and archive.ready
        assert next(v for v in archive.run("vehicles") if v["vehicle_id"] == other)["migration_status"] == "partial"
        assert not archive.run("records_page", other)["records"]
        assert not archive.run("observations", other)["points"]

        async def rebind_during_lookup(fn, operation, *args):
            coord.sync_vehicle_id = own
            return await job(fn, operation, *args)

        # Another poll can finish registering this car between the worker's
        # rejection of an old selector and the caller receiving that error.
        coord.sync_vehicle_id = other
        assert not asyncio.run(migrate(SimpleNamespace(async_add_executor_job=rebind_during_lookup), coord))
        assert coord.sync_vehicle_id == own and not loads
        assert asyncio.run(migrate(hass, coord))
        assert asyncio.run(migrate(hass, coord))
        assert loads == ["old-trip"]
        assert len(archive.run("records_page", own)["records"]) == 2
        observations = archive.run("observations", own)["points"]
        assert len(observations) == 2
        retained = next(point for point in observations if point["origin"] == "legacy_ha_charge")
        assert retained["signals_raw"] == {"legacy_soc_percent": 81}
        assert "official" not in retained and "account_scope" not in retained
        assert not archive.run("records_page", other)["records"]
    finally:
        archive.run("close")
        archive.shutdown()
