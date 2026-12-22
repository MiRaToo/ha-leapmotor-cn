"""Offline, bounded SQLCipher volumes. Only encrypted copies are partitioned."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from .backup import (MAX_BYTES, _CHUNK, _REQUIRED, _TABLES, _check, _database_copy,
                     _staged_restore, _validate)
from .storage import Config, check_installation, open_database

_ZONE = ZoneInfo("Asia/Shanghai")
_MANIFEST_BYTES = 4 * 1024**2
_MAX_PARTS = 8192
_COLUMNS = ("observation_id", "vehicle_id", "origin", "fidelity", "field_schema", "layout",
            "coordinate_system", "received_at_ms", "source_timestamps", "signals_raw",
            "legacy_record", "source_key", "deleted")
_INSERT = "INSERT INTO observations VALUES(" + ",".join("?" for _ in _COLUMNS) + ")"


def _signature(key, body):
    return hmac.digest(key, b"leapmore/backup/volumes/v1\x00" + body, "sha256")


def _window(stamp):
    day = datetime.fromtimestamp(stamp / 1000, _ZONE)
    first = day.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = (first + timedelta(days=32)).replace(day=1)
    return int(first.timestamp() * 1000), int(following.timestamp() * 1000)


def _months(db):
    """Walk the existing VIN/time index once per occupied month, including tombstones."""
    months = {}
    for (vid,) in db.execute("SELECT vehicle_id FROM vehicles"):
        after = -(2**63)
        while row := db.execute("""
            SELECT received_at_ms FROM observations WHERE vehicle_id=? AND received_at_ms>=?
            ORDER BY received_at_ms,observation_id LIMIT 1
        """, (vid, after)).fetchone():
            start, end = _window(row[0])
            _check(start <= row[0] < end and end > after)
            months.setdefault((start, end), []).append(vid)
            after = end
    return sorted(months.items())


def _month_name(number):
    return f"observations-{number:04d}.sqlite"


def _partition(db, target, key, start, end, vehicles):
    """A monthly database has no permissions, account settings or external references."""
    with closing(open_database(target, key)) as part:
        # Plain column names preserve SQLite's stored types without coercing raw fields.
        part.execute("CREATE TABLE observations(" + ",".join(_COLUMNS) + ")")
        part.execute("CREATE TABLE period(start_ms INTEGER, end_ms INTEGER, total INTEGER)")
        with part:
            for vid in vehicles:
                rows = db.execute("""
                    SELECT * FROM observations WHERE vehicle_id=? AND received_at_ms>=? AND received_at_ms<?
                    ORDER BY received_at_ms,observation_id
                """, (vid, start, end))
                part.executemany(_INSERT, (tuple(row) for row in rows))
            count = part.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            _check(count > 0)
            part.execute("INSERT INTO period VALUES(?,?,?)", (start, end, count))
        _check(part.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    return count


def _part_name(name, n):
    return f"{name}.{n:04d}.part"


def _split(path, folder, manifest):
    """Never load a full partition or part into memory, including a large journal."""
    size = path.stat().st_size
    step = manifest["part_bytes"]
    count = (size + step - 1) // step
    _check(0 < count <= _MAX_PARTS - manifest["parts"])
    checks = []
    with path.open("rb") as src:
        for n in range(count):
            digest = sha256()
            left = min(step, size - n * step)
            with (folder / _part_name(path.name, n)).open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                while left:
                    data = src.read(min(left, _CHUNK))
                    _check(data)
                    digest.update(data)
                    out.write(data)
                    left -= len(data)
                out.flush()
                os.fsync(out.fileno())
            checks.append(digest.hexdigest())
        _check(not src.read(1))
    manifest["parts"] += count
    manifest["files"][path.name] = {"size": size, "checks": checks}


def _copy_journal(db, path, key):
    """Copy the local archive schema and all other tables, with no full-size VACUUM.

    SQLCipher keeps temporary databases in memory. Build indexes while empty,
    then stream rows to the new encrypted file. Only local owner databases
    enter this path. Restore never executes DDL supplied by a backup manifest.
    """
    with closing(open_database(path, key)) as dst:
        dst.execute("PRAGMA trusted_schema=OFF")
        tables = []
        for kind, name, sql in db.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid"
        ):
            # Unknown schema extensions require the physical single-file format.
            _check(name.isidentifier() and
                   (kind == "table" and sql.startswith("CREATE TABLE ") or
                    kind == "index" and sql.startswith(("CREATE INDEX ", "CREATE UNIQUE INDEX "))))
            dst.execute(sql)
            if kind == "table" and name != "observations":
                tables.append(name)
        for pragma in ("user_version", "application_id"):
            value = db.execute(f"PRAGMA {pragma}").fetchone()[0]
            dst.execute(f"PRAGMA {pragma}={int(value)}")
        with dst:
            dst.execute("BEGIN")
            dst.execute("PRAGMA defer_foreign_keys=ON")
            for name in tables:
                rows = db.execute(f'SELECT * FROM "{name}"')
                params = ",".join("?" for _ in rows.description)
                dst.executemany(f'INSERT INTO "{name}" VALUES({params})', (tuple(row) for row in rows))
        _validate(dst, path.name)


def _split_history(source, path, folder, key, manifest):
    _check(not source.is_symlink() and source.is_file())
    with closing(open_database(source, key, read_only=True)) as db:
        db.execute("BEGIN")
        _validate(db, path.name)
        _check(tuple(col[1] for col in db.execute("PRAGMA table_info(observations)")) == _COLUMNS)
        months = _months(db)
        manifest["months"] = len(months)
        total = 0
        for n, ((start, end), vehicles) in enumerate(months):
            month = path.with_name(_month_name(n))
            total += _partition(db, month, key, start, end, vehicles)
            _split(month, folder, manifest)
            month.unlink()
        _check(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == total)
        _copy_journal(db, path, key)


def snapshot_volumes(config: Config, output: Path, *, part_bytes=256 * 1024**2):
    """Caller holds ProcessLock. Publish the complete signed directory in one rename."""
    _check(type(part_bytes) is int and 4096 <= part_bytes <= MAX_BYTES)
    _check(all((config.directory / name).is_file() for name in _REQUIRED))
    check_installation(config)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    manifest = {"version": 1, "simulation": config.simulation, "scenario": config.scenario,
                "part_bytes": part_bytes, "parts": 0, "files": {}}
    with TemporaryDirectory(dir=output.parent, prefix=".volumes-") as tmp:
        stage = Path(tmp) / "volumes"
        stage.mkdir(mode=0o700)
        for name in _TABLES:
            if not (config.directory / name).is_file():
                continue
            path = Path(tmp) / name
            if name == "archive.sqlite":
                _split_history(config.directory / name, path, stage, config.key, manifest)
            else:
                _database_copy(config, path)
            _split(path, stage, manifest)
            path.unlink()
        raw = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode()
        _check(len(raw) <= _MANIFEST_BYTES)
        for name, data in (("manifest.json", raw), ("signature", _signature(config.key, raw))):
            with (stage / name).open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        output.mkdir(mode=0o700)  # exclusive even if another process raced publication
        try:
            stage.rename(output)
        except BaseException:
            output.rmdir()
            raise


@contextmanager
def _regular(path, maximum):
    _check(stat.S_ISREG(path.lstat().st_mode))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(fd)
        _check(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= maximum)
        yield src


def _manifest(config, folder):
    _check(stat.S_ISDIR(folder.lstat().st_mode))
    with _regular(folder / "manifest.json", _MANIFEST_BYTES) as stream:
        raw = stream.read(_MANIFEST_BYTES + 1)
        _check(len(raw) <= _MANIFEST_BYTES)
    with _regular(folder / "signature", 32) as stream:
        _check(hmac.compare_digest(stream.read(33), _signature(config.key, raw)))
    meta = json.loads(raw)
    _check(meta["version"] == 1 and meta["simulation"] is config.simulation and meta["scenario"] == config.scenario)
    step, count, months = meta["part_bytes"], meta["parts"], meta["months"]
    _check(type(step) is int and 4096 <= step <= MAX_BYTES and type(count) is int and 0 < count <= _MAX_PARTS)
    _check(type(months) is int and 0 <= months < count)
    files = meta["files"]
    periods = {_month_name(n) for n in range(months)}
    _check(_REQUIRED | periods <= set(files) <= set(_TABLES) | periods)
    names = {"manifest.json", "signature"}
    for name, item in files.items():
        size, hashes = item["size"], item["checks"]
        _check(type(size) is int and size > 0 and isinstance(hashes, list) and len(hashes) == (size + step - 1) // step)
        _check(len(names) - 2 + len(hashes) <= count)
        names.update(_part_name(name, n) for n in range(len(hashes)))
    _check(len(names) == count + 2)
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name != ".DS_Store":
                _check(entry.name in names)
                names.remove(entry.name)
    _check(not names)
    return meta


def _join(folder, path, meta):
    item = meta["files"][path.name]
    step = meta["part_bytes"]
    with path.open("xb") as dst:
        os.fchmod(dst.fileno(), 0o600)
        for n, digest in enumerate(item["checks"]):
            left = min(step, item["size"] - n * step)
            check = sha256()
            with _regular(folder / _part_name(path.name, n), left) as src:
                while left:
                    data = src.read(min(left, _CHUNK))
                    _check(data)
                    check.update(data)
                    dst.write(data)
                    left -= len(data)
                _check(not src.read(1) and check.hexdigest() == digest)
        dst.flush()
        os.fsync(dst.fileno())


def _merge_history(folder, directory, key, manifest):
    with closing(open_database(directory / "archive.sqlite", key, existing=True)) as db:
        _check(tuple(col[1] for col in db.execute("PRAGMA table_info(observations)")) == _COLUMNS)
        _check(not db.execute("SELECT 1 FROM observations LIMIT 1").fetchone())
        total, last = 0, -(2**63)
        for n in range(manifest["months"]):
            path = directory / _month_name(n)
            _join(folder, path, manifest)
            with closing(open_database(path, key, read_only=True)) as part:
                _check(part.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
                (start, end, count), = part.execute("SELECT * FROM period")
                _check(_window(start) == (start, end) and start >= last and count > 0)
                lo, hi, size = part.execute(
                    "SELECT MIN(received_at_ms), MAX(received_at_ms), COUNT(*) FROM observations").fetchone()
                _check(size == count and start <= lo <= hi < end)
                with db:
                    db.executemany(_INSERT, (tuple(r) for r in part.execute("SELECT * FROM observations")))
                total += size
                last = end
            path.unlink()
        _check(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == total)
        _check(not db.execute("PRAGMA foreign_key_check").fetchone())


def restore_volumes(config: Config, source: Path) -> str:
    """Verify all parts, identities and rows before making a new directory selectable."""
    manifest = _manifest(config, source)
    with _staged_restore(config) as (directory, ref):
        for name in _TABLES:
            if name in manifest["files"]:
                _join(source, directory / name, manifest)
        _merge_history(source, directory, config.key, manifest)
    return ref
