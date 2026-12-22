"""Synthetic storage pressure and encrypted transactions, without creating large files."""
import asyncio
from dataclasses import replace
import secrets
from types import SimpleNamespace

import pytest

from server import backup
from server.leap.app_models import now_ms
from server.runtime import Runtime
from server.storage import Config, Database, Records


def options(path):
    return Config(path / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True)


@pytest.fixture
def database(tmp_path):
    cfg = options(tmp_path)
    cfg.directory.mkdir()
    db = Database(cfg)
    try:
        yield db
    finally:
        db.close()


def test_unknown_and_instance_size_without_following_links(database, monkeypatch):
    def inaccessible(_):
        raise OSError("filesystem statistics unavailable")

    monkeypatch.setattr(backup.shutil, "disk_usage", inaccessible)
    database.write({"last_ledger_at": True, "last_backup_at": "invalid"})
    unknown = backup.storage_health(database, now_ms())
    assert unknown == {"used_bytes": None, "free_bytes": None, "temporary_bytes": None,
                       "last_ledger_at": None, "last_backup_at": None,
                       "backup_limit_bytes": 2 * 1024**3, "warnings": []}
    # File-size fixtures only. No real database or backup is overwritten.
    folder = database.config.directory
    (folder / "archive.sqlite").write_bytes(bytes(128))
    (folder / "archive.sqlite-wal").write_bytes(bytes(48))
    (folder / "archive.sqlite-shm").write_bytes(bytes(24))
    other = folder.parent / "other.sqlite"
    other.write_bytes(bytes(64))
    (folder / "unrelated.leapmore-backup").write_bytes(bytes(512))
    expected = (folder / "service.sqlite").stat().st_size + 200
    assert backup.storage_health(database, now_ms())["used_bytes"] == expected
    (folder / "commands.sqlite").symlink_to(other)
    assert backup.storage_health(database, now_ms())["used_bytes"] is None


def test_backup_threshold_warning_and_low_space_are_advisory(database, monkeypatch):
    stamp = now_ms()
    database.write({"last_ledger_at": stamp})
    size = backup.MAX_BYTES * 9 // 10
    monkeypatch.setattr(backup, "_database_bytes", lambda _: size)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: SimpleNamespace(free=2 * size))
    view = backup.storage_health(database, stamp)
    assert view["temporary_bytes"] == 2 * size + 64 * 1024**2
    assert set(view["warnings"]) == {"low_space", "backup_limit", "backup_missing"}
    database.write({"last_backup_at": stamp})
    size -= 1
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: SimpleNamespace(free=view["temporary_bytes"]))
    assert not backup.storage_health(database, stamp + 7 * 86_400_000 - 1)["warnings"]
    assert backup.storage_health(database, stamp + 7 * 86_400_000)["warnings"] == ["backup_due"]
    assert database.read("last_ledger_at") == stamp and database.read("last_backup_at") == stamp


def test_backup_growth_uses_only_successful_observed_sizes_and_no_forecasts(database):
    day = 86_400_000
    stamp = 20_000 * day + 20
    database.write({"backup_sizes": [[True, 11]], "last_backup_at": stamp})
    assert "last_backup_bytes" not in backup.storage_health(database, stamp)
    database.write(backup.backup_marker(database, stamp, 200))
    database.write(backup.backup_marker(database, stamp + 1, 300))
    assert database.read("backup_sizes") == [[stamp + 1, 300]]
    database.write(backup.backup_marker(database, stamp + day, 400))
    assert "backup_change_per_day" not in backup.storage_health(database, stamp + day)
    database.write(backup.backup_marker(database, stamp + day + 1, 400))
    assert backup.storage_health(database, stamp + day + 1)["backup_change_per_day"] == 100
    for i in range(2, 11):
        database.write(backup.backup_marker(database, stamp + day * i, 400 - 20 * i))
    assert len(database.read("backup_sizes")) == 8
    view = backup.storage_health(database, stamp + 10 * day)
    assert view["last_backup_bytes"] == 200 and view["backup_change_per_day"] == -20
    # An older version recording a successful export knows only the timestamp.
    database.write({"last_backup_at": stamp + 11 * day})
    assert "last_backup_bytes" not in backup.storage_health(database, stamp + 11 * day)
    database.write(backup.backup_marker(database, stamp, 450))
    assert database.read("backup_sizes") == [[stamp, 450]]


def test_ledger_time_advances_only_on_successful_transaction(database):
    async def run():
        records = Records(database)
        records.store("sampling:test").async_delay_save(lambda: {"unchanged": 3})
        await records.flush()
        assert database.read("last_ledger_at") is None
        records.store("ledger:test:trips").async_delay_save(lambda: {"trips": []})
        database.connection.execute("""
            CREATE TEMP TRIGGER reject_ledger_timestamp BEFORE INSERT ON settings
            WHEN NEW.name='last_ledger_at' BEGIN SELECT RAISE(ABORT, 'write blocked'); END
        """)
        with pytest.raises(Exception, match="write blocked"):
            await records.flush()
        assert database.read("last_ledger_at") is None and database.read("ledger:test:trips") is None
        database.connection.execute("DROP TRIGGER reject_ledger_timestamp")
        await records.flush()
        assert database.read("last_ledger_at") and database.read("ledger:test:trips") == {"trips": []}
        assert not (database.config.directory / "service.sqlite").read_bytes().startswith(b"SQLite format 3")
    asyncio.run(run())


def test_failed_export_preserves_previous_marker_and_restore_is_new(tmp_path, monkeypatch):
    async def run():
        cfg = options(tmp_path)
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            ref = next(iter(rt.vehicles))
            rt.db.write(backup.backup_marker(rt.db, 1234, 4567))
            failed = tmp_path / "too-large.leapmore-backup"
            with monkeypatch.context() as limits:
                limits.setattr(backup, "MAX_BYTES", 64)
                with pytest.raises(backup.InvalidBackup):
                    await rt.export(failed)
            assert rt.status()["storage"]["last_backup_at"] == 1234
            assert rt.status()["storage"]["last_backup_bytes"] == 4567
            assert not failed.exists() and not list(cfg.directory.glob(".snapshot-*"))
            path = tmp_path / "good.leapmore-backup"
            await rt.export(path)
            stamp = rt.status()["storage"]["last_backup_at"]
            assert stamp > 1234 and "backup_due" not in rt.status()["storage"]["warnings"]
            assert rt.status()["storage"]["last_backup_bytes"] == path.stat().st_size
            with pytest.raises(FileExistsError):
                await rt.export(path)
            assert rt.status()["storage"]["last_backup_at"] == stamp
            restore_id = await asyncio.to_thread(backup.restore, cfg, path)
            assert len(restore_id) == 24
            clone = Database(replace(cfg, directory=cfg.base / ("import-" + restore_id) / "simulation"))
            try:
                assert clone.instance != rt.db.instance
                assert clone.read("last_backup_at") is None and clone.read("running:" + ref) is None
                assert clone.read("backup_sizes") is None
                assert clone.read("last_ledger_at") == rt.db.read("last_ledger_at")
                assert clone.read("ledger:" + ref + ":trips") == rt.db.read("ledger:" + ref + ":trips")
            finally:
                clone.close()
        finally:
            await rt.close()
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            assert rt.status()["storage"]["last_backup_at"] == stamp
            assert rt.status()["storage"]["last_backup_bytes"] == path.stat().st_size
        finally:
            await rt.close()
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["no_archive", "no_ledger", "empty_archive", "other_archive"])
def test_incomplete_installation_cannot_create_replacement_databases(tmp_path, fault):
    async def create(cfg):
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            return rt.db.instance, rt.db.read("archive_dataset")
        finally:
            await rt.close()

    cfg = options(tmp_path / "original")
    identity = asyncio.run(create(cfg))
    target = cfg.directory / ("service.sqlite" if fault == "no_ledger" else "archive.sqlite")
    saved = tmp_path / "kept_original"
    target.rename(saved)
    if fault == "empty_archive":
        target.touch()
    elif fault == "other_archive":
        other = replace(cfg, directory=tmp_path / "second" / "simulation")
        assert asyncio.run(create(other)) != identity
        (other.directory / "archive.sqlite").rename(target)
    before = {p.name: p.read_bytes() for p in cfg.directory.glob("*.sqlite")}
    with pytest.raises(RuntimeError, match="数据目录"):
        Runtime(cfg)
    assert {p.name: p.read_bytes() for p in cfg.directory.glob("*.sqlite")} == before
    if target.exists():
        target.rename(tmp_path / "bad_input")
    saved.rename(target)
    assert asyncio.run(create(cfg)) == identity
