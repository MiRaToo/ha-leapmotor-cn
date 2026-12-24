"""Logical and physical backup boundaries using only ephemeral encrypted stores."""
import asyncio
import base64
from contextlib import closing
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from server import backup, volume_backup as volumes
from server.leap.app_journal import Journal
from server.leap.app_phone_keys import PhoneApprovals
from server.runtime import Runtime
from server.studio_boot import _snapshot
from server.storage import Database, ProcessLock, ProtectedArchive, open_database
from server.tests.test_recording import active_drive, config, feed, instance
from server.tests.test_pairing_scopes import FULL, key_count, public_key


def new_config(cfg, ref):
    return replace(cfg, directory=cfg.base / ("import-" + ref) / cfg.subdir, restore_id=ref)


def hashes(cfg):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in cfg.directory.glob("*.sqlite")}


def tables(cfg):
    result = {}
    with closing(open_database(cfg.directory / "archive.sqlite", cfg.key, read_only=True)) as db:
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            rows = [tuple(row) for row in db.execute(f'SELECT * FROM "{name}"')]
            result[name] = sorted(rows, key=str)
    return result


@pytest.fixture
def installation(tmp_path):
    cfg = config(tmp_path)
    async def seed():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            first, peer = rt.vehicles.values()
            code = rt.db.invite({first.ref: FULL}, rt.vehicles)["code"]
            rt.db.pair({"code": code, "device_id": str(uuid4()), "phone_key": public_key()})
            assert key_count(rt.db) == 1
            rt.db.write({"account": {"token": "known-synthetic-credential"}})
            # Shanghai month rollover, a skipped month and a late legacy row.
            for car in first, peer:
                for i, stamp in enumerate((1738339199999, 1738339200000, 1743436800000, 1748707200000)):
                    oid = await car.archive("ingest", car.sync_vehicle_id, "signal_map",
                                            {"2": f"{i}." + "0"*20000}, {"sts": stamp}, stamp)
                    await car.archive("associate_observation", car.sync_vehicle_id, "trip", "test",
                                      oid, "recording", 1)
                    if i == 1:
                        await car.archive("delete_entity", car.sync_vehicle_id, "observation", oid)
            await first.archive("import_legacy", first.sync_vehicle_id, "trip", "old", [[1, 2, 3, 4, 5]], {})
            await first.archive("bootstrap", first.sync_vehicle_id, None, 1)
            return rt.db.instance
        finally:
            await rt.close()

    instance = asyncio.run(seed())
    return cfg, instance


def test_parts_roundtrip_including_deleted_rows_versions_and_detached_devices(installation):
    cfg, old_instance = installation
    folder = cfg.base / "monthly"
    original, source_files = tables(cfg), hashes(cfg)
    volumes.snapshot_volumes(cfg, folder, part_bytes=8192)
    assert hashes(cfg) == source_files
    meta = json.loads((folder / "manifest.json").read_bytes())
    assert meta["months"] >= 4
    assert meta["parts"] == len(list(folder.glob("*.part")))
    assert len(meta["files"]["archive.sqlite"]["checks"]) > 1
    assert len(meta["files"][volumes._month_name(0)]["checks"]) > 1
    for file in folder.iterdir():
        assert file.stat().st_mode & 0o777 == 0o600
        if file.suffix == ".part":
            assert file.stat().st_size <= 8192
        raw = file.read_bytes()
        assert b"SQLite format" not in raw and b"known-synthetic-credential" not in raw and b"TEST0000" not in raw
    assert folder.stat().st_mode & 0o777 == 0o700
    ref = volumes.restore_volumes(cfg, folder)
    restored = new_config(cfg, ref)
    assert tables(restored) == original and hashes(cfg) == source_files
    with closing(Database(restored)) as db:
        assert db.instance != old_instance and not db.devices() and not db.read("account")
        assert not any(vehicle["record"] for vehicle in db.read("vehicles").values())
        for table in ("devices", "device_phone_keys", "invitations"):
            assert not db.connection.execute(f"SELECT 1 FROM {table}").fetchone()
    # The restored installation remains fully usable with the original single-file format.
    single = cfg.base / "legacy.leapmore-backup"
    backup.snapshot(restored, single)
    assert tables(new_config(restored, backup.restore(restored, single))) == original
    assert not list(cfg.base.glob(".restore-*")) and not list(cfg.base.glob(".volumes-*"))


def test_journal_and_one_month_can_each_exceed_the_single_file_limit(installation, monkeypatch):
    cfg, _ = installation
    cap = 32 * 1024
    monkeypatch.setattr(backup, "MAX_BYTES", cap)
    monkeypatch.setattr(volumes, "MAX_BYTES", cap)
    with pytest.raises(backup.InvalidBackup):
        backup.snapshot(cfg, cfg.base / "single")
    assert not (cfg.base / "single").exists()
    folder = cfg.base / "multi"
    volumes.snapshot_volumes(cfg, folder, part_bytes=cap)
    meta = json.loads((folder / "manifest.json").read_bytes())
    assert meta["files"]["archive.sqlite"]["size"] > cap
    assert max(v["size"] for k, v in meta["files"].items() if k.startswith("observations-")) > cap
    assert all(p.stat().st_size <= cap for p in folder.glob("*.part"))
    assert tables(new_config(cfg, volumes.restore_volumes(cfg, folder))) == tables(cfg)


def test_restore_replays_a_committed_pending_association_in_the_detached_instance(tmp_path, monkeypatch):
    async def run():
        cfg = config(tmp_path)
        start = time.time() - 90
        async with instance(cfg) as (rt, car):
            tid = await active_drive(car, start)
            archive = car.archive

            async def unavailable(op, *args):
                if op == "associate_observation":
                    raise OSError("synthetic archive outage")
                return await archive(op, *args)

            with monkeypatch.context() as fault:
                fault.setattr(car, "archive", unavailable)
                with pytest.raises(OSError):
                    await feed(car, start + 30, 1201.5, driving=True, step=5)
            oid = rt.db.read(car._outbox)["links"][0][2]
        folder = cfg.base / "pending"
        volumes.snapshot_volumes(cfg, folder)
        restored = new_config(cfg, volumes.restore_volumes(cfg, folder))
        async with instance(restored) as (rt, car):
            assert not car.options["record"] and not rt.db.read(car._outbox)
            page = await car.archive("membership_page", car.sync_vehicle_id, "trip", tid)
            assert page["observation_count"] == page["membership_revision"] == 6
            assert page["observation_ids"][-1] == oid
            rows = await car.archive("records_page", car.sync_vehicle_id)
            assert next(r for r in rows["records"] if r["record_id"] == tid)["phase"] == "partial"
        with closing(Database(cfg)) as source:
            assert source.read(car._outbox)["links"][0][2] == oid
    asyncio.run(run())


def test_unrecognized_archive_extension_is_not_silently_omitted(installation):
    cfg, _ = installation
    with closing(open_database(cfg.directory / "archive.sqlite", cfg.key, existing=True)) as db:
        db.execute("CREATE VIEW custom_view AS SELECT vehicle_id FROM vehicles")
    folder = cfg.base / "unsupported"
    original = hashes(cfg)
    with pytest.raises(backup.InvalidBackup):
        volumes.snapshot_volumes(cfg, folder)
    assert not folder.exists() and hashes(cfg) == original
    assert not list(cfg.base.glob(".volumes-*"))
    # The original physical format preserves a local schema extension.
    old = cfg.base / "old.leapmore-backup"
    backup.snapshot(cfg, old)
    new = new_config(cfg, backup.restore(cfg, old))
    with closing(open_database(new.directory / "archive.sqlite", cfg.key, read_only=True)) as db:
        assert db.execute("SELECT 1 FROM custom_view").fetchone()


@pytest.mark.parametrize("failure", ["missing", "tamper", "truncate", "extra", "signature", "manifest",
                                     "symlink", "key", "scenario", "simulation", "io"])
def test_reject_partial_or_wrong_volumes_and_clean_staging(installation, failure, monkeypatch):
    cfg, _ = installation
    folder = cfg.base / "monthly"
    volumes.snapshot_volumes(cfg, folder, part_bytes=65536)
    part = next(folder.glob("observations*.part"))
    source_files = hashes(cfg)
    if failure == "missing":
        part.unlink()
    elif failure == "tamper":
        raw = part.read_bytes()
        part.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    elif failure == "truncate":
        part.write_bytes(part.read_bytes()[:-1])
    elif failure == "extra":
        (folder / "unlisted.part").write_bytes(b"extra")
    elif failure == "signature":
        (folder / "signature").write_bytes(bytes(32))
    elif failure == "manifest":
        (folder / "manifest.json").write_bytes(b"{}")
    elif failure == "symlink":
        moved = part.rename(cfg.base / "other")
        part.symlink_to(moved)
    elif failure == "key":
        cfg = replace(cfg, key=secrets.token_bytes(32))
    elif failure == "scenario":
        cfg = replace(cfg, scenario="commute")
    elif failure == "simulation":
        cfg = replace(cfg, simulation=False)
    else:
        original_join = volumes._join

        def io_error(folder, path, meta):
            original_join(folder, path, meta)
            if path.name.startswith("observations-"):
                raise OSError("synthetic volume write failure")
        monkeypatch.setattr(volumes, "_join", io_error)
    with pytest.raises((backup.InvalidBackup, OSError)):
        volumes.restore_volumes(cfg, folder)
    assert hashes(cfg) == source_files
    assert not list(cfg.base.glob("import-*")) and not list(cfg.base.glob(".restore-*"))


def test_export_fault_or_limit_cannot_leave_a_partial_set(installation, monkeypatch):
    cfg, _ = installation
    folder = cfg.base / "monthly"
    original = hashes(cfg)
    split = volumes._split

    def stop(path, target, manifest):
        split(path, target, manifest)
        if path.name == "archive.sqlite":
            raise OSError("synthetic out of space")

    with monkeypatch.context() as fault:
        fault.setattr(volumes, "_split", stop)
        with pytest.raises(OSError):
            volumes.snapshot_volumes(cfg, folder)
    assert not folder.exists() and hashes(cfg) == original and not list(cfg.base.glob(".volumes-*"))
    with monkeypatch.context() as limit:
        limit.setattr(volumes, "_MAX_PARTS", 1)
        with pytest.raises(backup.InvalidBackup):
            volumes.snapshot_volumes(cfg, folder)
    assert not folder.exists() and hashes(cfg) == original and not list(cfg.base.glob(".volumes-*"))
    folder.mkdir()
    with pytest.raises(FileExistsError):
        volumes.snapshot_volumes(cfg, folder)
    assert not list(folder.iterdir())


@pytest.mark.parametrize("state", ("empty", "status", "enrolled", "both"))
def test_lazy_journal_exports_preserve_phone_markers_without_mutating_source(installation, state):
    cfg, original = installation
    path = cfg.directory / "commands.sqlite"
    journal = Journal(path, connect=partial(open_database, key=cfg.key))
    if state == "empty":
        with closing(journal._connect()) as db:
            db.execute("PRAGMA user_version=1")
    else:
        # A Bluetooth status read creates phone_enrollments before any car command.
        PhoneApprovals(journal, None)._slot(SimpleNamespace(slot="sample"))
    if state in ("enrolled", "both"):
        with closing(journal._connect()) as db, db:
            db.execute("INSERT INTO phone_enrollments VALUES('sample','device','active',123)")
    if state == "both":
        journal.reserve(SimpleNamespace(device_id="device", vehicle_ref="test"), "first", "digest", "find")

    before = hashes(cfg)
    probe = _snapshot(cfg)
    assert ("commands" in probe) == (state == "both")
    assert ("phone_enrollments" in probe) == (state != "empty")
    for name, export, restore in (("zip", backup.snapshot, backup.restore),
                                  ("parts", volumes.snapshot_volumes, volumes.restore_volumes)):
        output = cfg.base / name
        export(cfg, output)
        copy = new_config(cfg, restore(cfg, output))
        assert tables(copy) == tables(cfg)
        with closing(open_database(copy.directory / path.name, cfg.key, read_only=True)) as db:
            assert db.execute("SELECT count(*) FROM commands").fetchone()[0] == int(state == "both")
            if state != "empty":
                rows = [tuple(r) for r in db.execute("SELECT * FROM phone_enrollments")]
                assert rows == ([] if state == "status" else [("sample", "device", "active", 123)])
        with closing(Database(copy)) as db:
            assert not db.devices() and not db.read("account") and db.instance != original
    assert hashes(cfg) == before
    with closing(Database(cfg)) as db:
        assert db.instance == original and key_count(db) == 1 and db.read("account")


@pytest.mark.parametrize("ddl", ("CREATE TABLE unknown(value)", "CREATE TABLE phone_enrollments(slot)",
                                 "CREATE TABLE commands(request_id)", "CREATE VIEW commands AS SELECT 1",
                                 "CREATE TABLE lost(value); DROP TABLE lost"))
def test_unknown_or_incomplete_journal_never_becomes_an_empty_backup(installation, ddl):
    cfg, _ = installation
    with closing(open_database(cfg.directory / "commands.sqlite", cfg.key)) as db:
        db.executescript(ddl)
    before = hashes(cfg)
    output = cfg.base / "invalid"
    with pytest.raises(backup.InvalidBackup):
        backup.snapshot(cfg, output)
    assert not output.exists() and hashes(cfg) == before


def test_no_samples_and_no_commands_are_valid(tmp_path):
    cfg = config(tmp_path)
    cfg.directory.mkdir()
    archive = ProtectedArchive(cfg.directory / "archive.sqlite", cfg.key)
    archive.run("open")
    try:
        with closing(Database(cfg)) as db:
            db.write({"archive_dataset": archive.run("info")["dataset_id"]})
    finally:
        archive.run("close")
        archive.shutdown()
    folder = cfg.base / "empty"
    volumes.snapshot_volumes(cfg, folder)
    assert json.loads((folder / "manifest.json").read_bytes())["months"] == 0
    ref = volumes.restore_volumes(cfg, folder)
    assert tables(new_config(cfg, ref)) == tables(cfg)


def test_offline_cli_requires_owner_lock_and_valid_part_sizes(installation):
    cfg, _ = installation
    folder = cfg.base / "set"
    env = {k: v for k, v in os.environ.items() if not k.startswith("LEAPMORE_")}
    env.update(LEAPMORE_ADMIN_TOKEN=cfg.admin, LEAPMORE_DATA_KEY=base64.urlsafe_b64encode(cfg.key).decode(),
               LEAPMORE_DATA_DIR=str(cfg.base), LEAPMORE_SIMULATE="1")

    def cli(*args):
        return subprocess.run([sys.executable, "-B", "-m", "server.backup", *args], capture_output=True,
                              text=True, cwd=Path(__file__).resolve().parents[2], env=env, timeout=15)

    with closing(ProcessLock(cfg.directory)):
        assert cli("export-volumes", str(folder)).returncode != 0
    assert not folder.exists()
    assert cli("export-volumes", str(folder), "--part-mib", "2049").returncode != 0
    assert cli("export-volumes", str(folder), "--part-mib", "1").returncode == 0
    result = cli("import-volumes", str(folder))
    assert result.returncode == 0 and "LEAPMORE_RESTORE_ID=" in result.stdout
    assert cfg.admin not in result.stdout + result.stderr
    assert tables(new_config(cfg, result.stdout.strip().split("=")[-1])) == tables(cfg)
