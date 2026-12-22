"""Exercise the entry-owned migration against real SQLite without a HA installation."""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from test_sync_ws_contract import archive_module
from test_trips import T0, Trip, recorder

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
        coord = SimpleNamespace(sync_archive=archive, sync_vehicle_id="", trips=rec,
                                charges=SimpleNamespace(sessions=[{"id":"known"},{"id":"new"}]))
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
