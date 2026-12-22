"""Authenticated, encrypted snapshots for one owner. Restore never replaces an installation."""
from __future__ import annotations

from argparse import ArgumentParser
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from .storage import Config, Database, ProcessLock, check_installation, open_database

MAX_BYTES = 2 * 1024**3
_CHUNK = 256 * 1024
_TABLES = {"service.sqlite": "settings", "archive.sqlite": "observations", "commands.sqlite": "commands"}
_REQUIRED = {"service.sqlite", "archive.sqlite"}
_REMIND_AFTER_MS = 7 * 86_400_000


def _database_bytes(directory: Path):
    """Current installation only. Never follow links or count unrelated backups."""
    total = 0
    for name in _TABLES:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                item = (directory / (name + suffix)).lstat()
            except FileNotFoundError:
                if not suffix and name in _REQUIRED:
                    return None
                continue
            except OSError:
                return None
            if not stat.S_ISREG(item.st_mode):
                return None
            total += item.st_size
    return total


def storage_health(database: Database, now_ms: int):
    """Admin-only estimates. WALs and temporary files need not match final ZIP size."""
    directory = database.config.directory
    used = _database_bytes(directory)
    try:
        free = max(0, shutil.disk_usage(directory).free)
    except OSError:
        free = None
    # During export the encrypted working copy and the growing ZIP coexist.
    temporary = 2 * used + 64 * 1024**2 if used is not None else None

    def timestamp(name):
        value = database.read(name)
        return value if type(value) is int and 0 < value <= 8_640_000_000_000_000 else None

    ledger, backup = timestamp("last_ledger_at"), timestamp("last_backup_at")
    warnings = []
    if free is not None and temporary is not None and free < temporary:
        warnings.append("low_space")
    if used is not None and used >= MAX_BYTES * 9 // 10:
        warnings.append("backup_limit")
    if ledger and not backup:
        warnings.append("backup_missing")
    elif backup and now_ms - backup >= _REMIND_AFTER_MS:
        warnings.append("backup_due")
    return {"used_bytes": used, "free_bytes": free, "temporary_bytes": temporary,
            "last_ledger_at": ledger, "last_backup_at": backup,
            "backup_limit_bytes": MAX_BYTES, "warnings": warnings}


class InvalidBackup(ValueError):
    pass


def _check(value):
    if not value:
        raise InvalidBackup("备份不完整、环境不同或数据密钥不匹配")


def _signature(key, body):
    return hmac.digest(key, b"leapmore/backup/v1\x00" + body, "sha256")


def _validate(db, name):
    _check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    _check(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLES[name],)).fetchone())


def _offline_identity(db, simulated):
    row = db.execute("SELECT value FROM settings WHERE name='simulation'").fetchone()
    _check(row and json.loads(row[0]) is simulated)
    # A backup is a record migration, never an authorization transfer.
    db.execute("PRAGMA secure_delete=ON")
    with db:
        db.execute("DELETE FROM settings WHERE name IN ('account','reauth','last_backup_at') "
                   "OR name LIKE 'running:%'")
        db.execute("DELETE FROM devices")
        db.execute("DELETE FROM invitations")
        db.execute("UPDATE settings SET value=? WHERE name='instance'", (json.dumps(str(uuid4())),))
        row = db.execute("SELECT value FROM settings WHERE name='vehicles'").fetchone()
        if row:
            settings = json.loads(row[0])
            for options in settings.values():
                options["record"] = False
            db.execute("UPDATE settings SET value=? WHERE name='vehicles'", (json.dumps(settings),))
    db.execute("VACUUM")


def _copy(source, target):
    digest = sha256()
    size = 0
    while data := source.read(_CHUNK):
        size += len(data)
        _check(size <= MAX_BYTES)
        digest.update(data)
        target.write(data)
    return {"size": size, "sha256": digest.hexdigest()}


def snapshot(config: Config, output: Path):
    """Caller owns ProcessLock and has drained all in-flight recorder/command writes."""
    _check(all((config.directory / name).is_file() for name in _REQUIRED))
    check_installation(config)
    manifest = {"version": 1, "simulation": config.simulation, "scenario": config.scenario, "files": {}}
    with TemporaryDirectory(dir=config.directory, prefix=".snapshot-") as tmp:
        path = Path(tmp) / "archive"
        with ZipFile(path, "x", compression=ZIP_STORED, allowZip64=True) as archive:
            for name in _TABLES:
                source = config.directory / name
                if not source.is_file():
                    continue
                _check(not source.is_symlink())
                target = Path(tmp) / name
                with closing(open_database(source, config.key)) as src, closing(open_database(target, config.key)) as dst:
                    src.backup(dst)
                    dst.execute("PRAGMA journal_mode=DELETE")
                    if name == "service.sqlite":
                        _offline_identity(dst, config.simulation)
                    _validate(dst, name)
                _check(path.stat().st_size + target.stat().st_size <= MAX_BYTES)
                with target.open("rb") as reader, archive.open(name, "w", force_zip64=True) as writer:
                    manifest["files"][name] = _copy(reader, writer)
                target.unlink()
            data = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode()
            archive.writestr("manifest.json", data)
            archive.writestr("signature", _signature(config.key, data))
        _check(path.stat().st_size <= MAX_BYTES)
        path.chmod(0o600)
        # Link publishes a completed snapshot atomically when source and destination share a volume.
        try:
            os.link(path, output)
        except FileExistsError:
            raise
        except OSError:
            with path.open("rb") as reader, output.open("xb") as writer:
                try:
                    os.fchmod(writer.fileno(), 0o600)
                    _copy(reader, writer)
                    writer.flush()
                    os.fsync(writer.fileno())
                except BaseException:
                    output.unlink(missing_ok=True)
                    raise


def restore(config: Config, source: Path) -> str:
    """Validate in a private staging directory and publish as a NEW selectable data set."""
    _check(0 < source.stat().st_size <= MAX_BYTES)
    parent = config.base
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ref = secrets.token_hex(12)
    target = parent / ("import-" + ref)
    with TemporaryDirectory(dir=parent, prefix=".restore-") as tmp, ZipFile(source, "r") as archive:
        stage = Path(tmp) / "staged"
        directory = stage / config.subdir
        directory.mkdir(mode=0o700, parents=True)
        names = archive.namelist()
        _check(len(names) == len(set(names)) and 4 <= len(names) <= 5)
        _check({"manifest.json", "signature"} <= set(names))
        _check(all(info.compress_type == ZIP_STORED and not info.flag_bits & 1 for info in archive.infolist()))
        _check(archive.getinfo("signature").file_size == 32 and archive.getinfo("manifest.json").file_size <= 4096)
        raw = archive.read("manifest.json")
        _check(hmac.compare_digest(archive.read("signature"), _signature(config.key, raw)))
        manifest = json.loads(raw)
        _check(manifest.get("version") == 1 and manifest.get("simulation") is config.simulation)
        _check(manifest.get("scenario", "demo") == config.scenario)
        entries = manifest["files"]
        _check(_REQUIRED <= set(entries) <= set(_TABLES))
        _check(set(names) == set(entries) | {"manifest.json", "signature"})
        for name, metadata in entries.items():
            _check(archive.getinfo(name).file_size == metadata["size"])
            dest = directory / name
            with archive.open(name) as reader, dest.open("xb") as writer:
                _check(_copy(reader, writer) == metadata)
            with closing(open_database(dest, config.key)) as db:
                _validate(db, name)
                if name == "service.sqlite":
                    _offline_identity(db, config.simulation)
        restored = replace(config, directory=directory)
        check_installation(restored)
        db = Database(restored)
        try:
            _check(not db.devices() and not db.read("account") and db.instance)
        finally:
            db.close()
        _check(not target.exists())
        stage.rename(target)
    return ref


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("export", "import"))
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if args.operation == "export":
            lock = ProcessLock(config.directory)
            try:
                snapshot(config, args.file)
            finally:
                lock.close()
            print("已导出加密备份。请单独保管原数据密钥。")
        else:
            ref = restore(config, args.file)
            print("已校验并恢复到新目录。切换之前请先停用旧实例，再配置 LEAPMORE_RESTORE_ID=" + ref)
    except Exception:
        raise SystemExit("未完成备份操作，请检查文件、密钥、运行模式、剩余容量和独占锁。原实例保留。") from None


if __name__ == "__main__":
    main()
