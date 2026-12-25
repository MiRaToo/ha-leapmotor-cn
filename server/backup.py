"""Authenticated, encrypted snapshots for one owner. Restore never replaces an installation."""
from __future__ import annotations

from argparse import ArgumentParser
from contextlib import closing, contextmanager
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

from .leap.app_journal import Journal
from .storage import Config, Database, ProcessLock, check_installation, open_database

MAX_BYTES = 2 * 1024**3
_CHUNK = 256 * 1024
_TABLES = {"service.sqlite": "settings", "archive.sqlite": "observations", "commands.sqlite": "commands"}
_REQUIRED = {"service.sqlite", "archive.sqlite"}
_DAY_MS = 86_400_000
_REMIND_AFTER_MS = 7 * _DAY_MS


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


def _backup_sizes(database: Database):
    rows = database.read("backup_sizes")
    if not isinstance(rows, list) or len(rows) > 8:
        return []
    previous = 0
    for row in rows:
        if not (isinstance(row, list) and len(row) == 2 and type(row[0]) is int
                and previous < row[0] <= 8_640_000_000_000_000 and type(row[1]) is int
                and 0 < row[1] <= MAX_BYTES):
            return []
        previous = row[0]
    return rows


def backup_marker(database: Database, stamp: int, size: int):
    """Keep at most eight successful managed ZIP sizes, one per UTC day."""
    rows = [row for row in _backup_sizes(database) if row[0] // _DAY_MS < stamp // _DAY_MS]
    return {"last_backup_at": stamp, "backup_sizes": [*rows[-7:], [stamp, size]]}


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
    result = {"used_bytes": used, "free_bytes": free, "temporary_bytes": temporary,
              "last_ledger_at": ledger, "last_backup_at": backup,
              "backup_limit_bytes": MAX_BYTES, "warnings": warnings}
    sizes = _backup_sizes(database)
    if sizes and sizes[-1][0] == backup:
        result["last_backup_bytes"] = sizes[-1][1]
        span = backup - sizes[0][0]
        if span >= _DAY_MS:
            result["backup_change_per_day"] = round((sizes[-1][1] - sizes[0][1]) * _DAY_MS / span)
    return result


class InvalidBackup(ValueError):
    pass


def _check(value):
    if not value:
        raise InvalidBackup("备份不完整、环境不同或数据密钥不匹配")


def _signature(key, body):
    return hmac.digest(key, b"leapmore/backup/v1\x00" + body, "sha256")


def _journal_tables(db):
    """The optional journal initializes Bluetooth and command tables independently."""
    layouts = {
        "commands": ("request_id", "device_id", "vehicle_ref", "digest", "kind",
                     "created_ms", "stage", "receipt", "updated_ms"),
        "phone_enrollments": ("slot", "target", "stage", "updated_ms"),
    }
    names = []
    for kind, name in db.execute("SELECT type,name FROM sqlite_schema WHERE sql IS NOT NULL"):
        _check(kind == "table" and name in layouts)
        columns = db.execute("SELECT name,pk FROM pragma_table_info(?) ORDER BY cid", (name,)).fetchall()
        _check(tuple(row[0] for row in columns) == layouts[name] and columns[0][1] == 1)
        names.append(name)
    # An initialized empty database has only its header page. Never silently
    # normalize a journal with missing schema but previously allocated pages.
    _check(names or db.execute("PRAGMA page_count").fetchone()[0] == 1)
    return names


def _validate(db, name):
    _check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    _check(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLES[name],)).fetchone())


def _offline_identity(db, simulated):
    row = db.execute("SELECT value FROM settings WHERE name='simulation'").fetchone()
    _check(row and json.loads(row[0]) is simulated)
    # A backup is a record migration, never an authorization transfer.
    db.execute("PRAGMA secure_delete=ON")
    with db:
        db.execute("DELETE FROM settings WHERE name IN ('account','reauth','last_backup_at','backup_sizes') "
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


def _database_copy(config: Config, target: Path):
    """Export one committed database to an encrypted, private working copy."""
    name = target.name
    source = config.directory / name
    _check(not source.is_symlink() and source.is_file())
    with closing(open_database(source, config.key, existing=True)) as src, closing(open_database(target, config.key)) as dst:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        if name == "service.sqlite":
            _offline_identity(dst, config.simulation)
        elif name == "commands.sqlite" and "commands" not in _journal_tables(dst):
            # Only the encrypted working copy gets a table. Older v1 importers
            # require it even when the owner has only queried Bluetooth status.
            Journal.ensure_schema(dst)
        _validate(dst, name)
    target.chmod(0o600)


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
                target = Path(tmp) / name
                _database_copy(config, target)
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


@contextmanager
def _staged_restore(config):
    """Only publish validated, detached records. Never reuse the source identity."""
    parent = config.base
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ref = secrets.token_hex(12)
    target = parent / ("import-" + ref)
    with TemporaryDirectory(dir=parent, prefix=".restore-") as tmp:
        stage = Path(tmp) / "staged"
        stage.mkdir(mode=0o700)
        directory = stage / config.subdir
        directory.mkdir(mode=0o700)
        yield directory, ref
        for name in _TABLES:
            path = directory / name
            if not path.is_file() and name not in _REQUIRED:
                continue
            path.chmod(0o600)
            with closing(open_database(path, config.key, existing=True)) as db:
                _validate(db, name)
                if name == "service.sqlite":
                    _offline_identity(db, config.simulation)
        restored = replace(config, directory=directory)
        check_installation(restored)
        with closing(Database(restored)) as db:
            _check(not db.devices() and not db.read("account") and db.instance)
        _check(not target.exists())
        stage.rename(target)


def restore(config: Config, source: Path) -> str:
    """Validate in a private staging directory and publish as a NEW selectable data set."""
    _check(0 < source.stat().st_size <= MAX_BYTES)
    with _staged_restore(config) as (directory, ref), ZipFile(source, "r") as archive:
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
    return ref


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("export", "import", "export-volumes", "import-volumes"))
    parser.add_argument("file", type=Path, help="单个备份文件，分卷模式使用目录")
    parser.add_argument("--part-mib", type=int, help="每个加密分卷的大小上限，默认 256 MiB")
    args = parser.parse_args()
    if args.part_mib is not None and (args.operation != "export-volumes" or not 1 <= args.part_mib <= 2048):
        parser.error("--part-mib 仅用于 export-volumes，范围 1 到 2048。")
    try:
        config = Config.from_env()
        if args.operation in ("export", "export-volumes"):
            lock = ProcessLock(config.directory)
            try:
                if args.operation == "export-volumes":
                    from .volume_backup import snapshot_volumes
                    snapshot_volumes(config, args.file, part_bytes=(args.part_mib or 256) * 1024**2)
                else:
                    snapshot(config, args.file)
            finally:
                lock.close()
            print("已导出加密备份。请单独保管原数据密钥。")
        else:
            if args.operation == "import-volumes":
                from .volume_backup import restore_volumes
                ref = restore_volumes(config, args.file)
            else:
                ref = restore(config, args.file)
            print("已校验并恢复到新目录。切换之前请先停用旧实例，再配置 LEAPMORE_RESTORE_ID=" + ref)
    except Exception:
        raise SystemExit("未完成备份操作，请检查文件、密钥、运行模式、剩余容量和独占锁。原实例保留。") from None


if __name__ == "__main__":
    main()
