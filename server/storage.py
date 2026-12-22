"""Single-instance encrypted storage for account, devices, history and command receipts."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from urllib.parse import urlsplit
from uuid import uuid4

from sqlcipher3 import dbapi2 as db

from .leap.app_actions import can
from .leap.app_models import (Binding, HISTORY_SCOPES, SCOPES, fields, now_ms, paired_scopes,
                              pairing_phone_key, project_vehicle, require, uuid, valid_bluetooth_key_scopes)
from .leap.const import DEFAULT_DRIVING_POLL_SECONDS, DEFAULT_POLL_SECONDS, MIN_DRIVING_POLL_SECONDS, MIN_POLL_SECONDS
from .leap.sync_archive import SyncArchive


class ConfigurationError(ValueError):
    """Safe startup instructions. Never include environment values in the message."""


class StorageStartupError(RuntimeError):
    """Safe startup instructions without filesystem paths or database contents."""


@dataclass(frozen=True, repr=False)
class Config:
    directory: Path
    key: bytes
    admin: str
    simulation: bool = False
    public_url: str = ""
    test_origin: str = ""
    parked_seconds: int = DEFAULT_POLL_SECONDS
    driving_seconds: int = DEFAULT_DRIVING_POLL_SECONDS
    restore_id: str = ""
    scenario: str = "demo"

    @property
    def subdir(self) -> str:
        return "commute" if self.scenario == "commute" else "simulation" if self.simulation else "live"

    @property
    def base(self) -> Path:
        return self.directory.parent.parent if self.restore_id else self.directory.parent

    @classmethod
    def from_env(cls):
        raw = os.environ.get("LEAPMORE_DATA_KEY", "")
        admin = os.environ.get("LEAPMORE_ADMIN_TOKEN", "")
        missing = [name for name, value in (("LEAPMORE_DATA_KEY", raw), ("LEAPMORE_ADMIN_TOKEN", admin)) if not value]
        if missing:
            raise ConfigurationError("请在运行时密文中设置 " + " 和 ".join(missing) +
                                     "，保存后重启。已有档案必须使用原数据密钥。")
        try:
            key = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        except ValueError:
            key = b""
        if len(key) != 32:
            raise ConfigurationError("LEAPMORE_DATA_KEY 应为 32 字节随机数的 Base64 编码。请检查是否复制完整，已有档案请使用原密钥。")
        if not re.fullmatch(r"[a-zA-Z0-9_.~-]{32,128}", admin):
            raise ConfigurationError("LEAPMORE_ADMIN_TOKEN 需为 32 至 128 位随机字符，只可包含字母、数字及 . _ ~ -，请勿附带引号或空格。")
        if admin == raw.rstrip("="):
            raise ConfigurationError("LEAPMORE_ADMIN_TOKEN 不得与 LEAPMORE_DATA_KEY 相同。请保留数据密钥，单独生成管理员密文。")
        mode = os.environ.get("LEAPMORE_SIMULATE", "1")
        if mode not in ("0", "1"):
            raise ConfigurationError("LEAPMORE_SIMULATE 必须为 0 或 1。首次测试请使用 1。")
        path = Path(os.environ.get("LEAPMORE_DATA_DIR", "/mnt/workspace/leapmore"))
        if not path.is_absolute():
            raise ConfigurationError("LEAPMORE_DATA_DIR 必须为可写持久目录的绝对路径。")
        public = os.environ.get("LEAPMORE_PUBLIC_URL", "")
        if public:
            message = "LEAPMORE_PUBLIC_URL 需填写不含账号、参数或片段的独立 HTTPS 地址，也可以留空。"
            try:
                parts = urlsplit(public)
                port = parts.port
            except ValueError:
                raise ConfigurationError(message) from None
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.password is not None or port == 0 or parts.netloc.endswith(":")
                    or "%" in parts.netloc or re.search(r"[\s\x00-\x1f\x7f?#\\]|%(?:2f|5c)", public, re.I)):
                raise ConfigurationError(message)
            public = public.rstrip("/")
        origin = os.environ.get("LEAPMORE_TEST_ORIGIN", "")
        if origin and (mode != "1" or not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", origin)):
            raise ConfigurationError("LEAPMORE_TEST_ORIGIN 仅适用于本机模拟测试，部署时请留空。")
        try:
            parked = int(os.environ.get("LEAPMORE_PARKED_SECONDS", str(DEFAULT_POLL_SECONDS)))
            driving = int(os.environ.get("LEAPMORE_DRIVING_SECONDS", str(DEFAULT_DRIVING_POLL_SECONDS)))
        except ValueError:
            raise ConfigurationError("LEAPMORE_PARKED_SECONDS 和 LEAPMORE_DRIVING_SECONDS 请填写整数秒或移除以使用默认值。") from None
        if not (MIN_POLL_SECONDS <= parked <= 3600 and MIN_DRIVING_POLL_SECONDS <= driving <= parked):
            raise ConfigurationError("采样间隔超出范围。请移除 LEAPMORE_PARKED_SECONDS 和 LEAPMORE_DRIVING_SECONDS 以使用默认值。")
        restore_id = os.environ.get("LEAPMORE_RESTORE_ID", "")
        scenario = os.environ.get("LEAPMORE_SCENARIO", "demo")
        if scenario not in ("demo", "commute") or scenario != "demo" and mode != "1":
            raise ConfigurationError("LEAPMORE_SCENARIO 可用 demo 或 commute。commute 仅适用于模拟环境。")
        name = "commute" if scenario == "commute" else "simulation" if mode == "1" else "live"
        if restore_id:
            if not re.fullmatch(r"[a-f0-9]{24}", restore_id):
                raise ConfigurationError("LEAPMORE_RESTORE_ID 不是有效的恢复编号。首次部署请留空。")
            path = path / ("import-" + restore_id)
            if not all((path / name / file).is_file() for file in ("service.sqlite", "archive.sqlite")):
                raise ConfigurationError("找不到 LEAPMORE_RESTORE_ID 对应的备份。请检查数据挂载、运行模式和恢复编号。")
        return cls(path / name, key, admin, mode == "1", public, origin, parked, driving, restore_id, scenario)


def open_database(path: Path | str, key: bytes, *, existing=False, read_only=False):
    """Use the driver key API. Never interpolate keys into SQL or create plaintext fallbacks."""
    uri = existing or read_only
    mode = "ro" if read_only else "rw"
    source = Path(path).absolute().as_uri() + "?mode=" + mode if uri else str(path)
    connection = db.connect(source, timeout=10, uri=uri)
    try:
        # SQLCipher's raw key syntax takes 32 random bytes. The database salt stays unique.
        connection.set_key(("x'" + key.hex() + "'").encode("ascii"))
        connection.row_factory = db.Row
        if not connection.execute("PRAGMA cipher_version").fetchone():
            raise StorageStartupError("未加载 SQLCipher。请使用部署包指定的运行环境，不要改用明文数据库。")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return connection
    except BaseException:
        connection.close()
        raise


def check_installation(config: Config):
    """Validate existing files before any CREATE TABLE, migration or new data set."""
    directory = config.directory
    message = "数据目录不完整或与原档案不匹配。请检查挂载和备份，保留原目录。"

    def present(name):
        try:
            info = (directory / name).lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise StorageStartupError(message)
        return True

    service = present("service.sqlite")
    archive = present("archive.sqlite")
    commands = present("commands.sqlite")
    if not service:
        if archive or commands or config.restore_id:
            raise StorageStartupError(message)
        return
    with closing(open_database(directory / "service.sqlite", config.key, existing=True)) as ledger:
        settings = dict(ledger.execute(
            "SELECT name,value FROM settings WHERE name IN ('instance','archive_dataset')"
        ).fetchall())
        if not settings.get("instance") or not json.loads(settings["instance"]):
            raise StorageStartupError(message)
        if not archive:
            # The very first provisioning can stop before the archive is opened.
            if commands or config.restore_id or ledger.execute(
                    "SELECT 1 FROM settings WHERE name NOT IN ('instance','simulation','scenario','scenario_start')"
            ).fetchone():
                raise StorageStartupError(message)
            return
    with closing(open_database(directory / "archive.sqlite", config.key, existing=True)) as raw:
        raw.execute("SELECT observation_id FROM observations LIMIT 0")
        identity = dict(raw.execute(
            "SELECT k,v FROM metadata WHERE k IN ('source_id','dataset_id','cursor_secret')"
        ).fetchall())
        if len(identity) != 3 or not all(identity.values()):
            raise StorageStartupError(message)
        if "archive_dataset" in settings and json.loads(settings["archive_dataset"]) != identity["dataset_id"]:
            raise StorageStartupError(message)


class ProtectedArchive(SyncArchive):
    def __init__(self, path, key):
        super().__init__(path, compact_memberships=True)
        self._key = key
        self._existing = Path(path).exists()

    def _connect(self, *, read_only=False):
        connection = open_database(self.path, self._key, existing=self._existing, read_only=read_only)
        self._existing = True
        return connection

    def record_interruption(self, vehicle_id, event_id, occurred_at, reason, expected_vin=None):
        """Retry the same event if the separate ledger transaction failed."""
        self._require_vehicle(vehicle_id, expected_vin)
        uncertain = reason == "unclean_shutdown"
        event = {"event": "collector_started" if uncertain else "poll_failed",
                 "occurred_at_ms": occurred_at, "origin": "leapmotor_cloud",
                 "status": "unknown" if uncertain else "failed", "business_code": reason}
        with self._c() as connection:
            previous = connection.execute(
                "SELECT vehicle_id FROM capture_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if previous:
                if previous[0] != vehicle_id:
                    raise ValueError("vehicle_unavailable")
                return
            connection.execute("INSERT INTO capture_events VALUES(?,?,?)",
                               (event_id, vehicle_id, json.dumps(event, separators=(",", ":"))))
            self._event(vehicle_id, "capture_event.append", event_id, event)


class ProcessLock:
    """One recorder/renewal owner per persistent volume. Never autoscale this service."""

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file = (directory / ".owner").open("a+b")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise StorageStartupError("此数据目录已有运行中的实例，或挂载不支持独占锁。请确认只运行一个副本。") from None

    def close(self):
        self.file.close()


async def finish_write(work):
    """Keep the caller's lock until an already submitted transaction settles."""
    task = asyncio.ensure_future(work)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = task.result()
    if cancelled:
        raise cancelled
    return result


class Records:
    """Batch a single recorder's writes without flushing another VIN mid-capture."""

    def __init__(self, database, *, exclusive=False):
        self.database = database
        self.pending = {}
        self._lock = asyncio.Lock()
        self._exclusive = exclusive

    def store(self, name: str):
        return RecorderStore(self, name)

    async def flush(self, *, accepted_sample=False):
        async with self._lock:
            pending, self.pending = self.pending, {}
            if not pending:
                return
            try:
                snapshot = {name: callback() for name, callback in pending.items()}
                if accepted_sample or any(name.startswith("ledger:") for name in snapshot):
                    # Roll back the time along with a failed write. A duplicate poll or
                    # an admin settings change alone is not a successful ledger entry.
                    snapshot["last_ledger_at"] = now_ms()
                # A VIN's poll lock keeps its callback values stable through
                # commit. Shared stores (daily statistics) have multiple owners.
                if not self._exclusive:
                    snapshot = deepcopy(snapshot)
                await self.database.record_io(self.database.write, snapshot)
            except BaseException:
                self.pending = {**pending, **self.pending}
                raise


class RecorderStore:
    """Implements the async storage contract used by the existing HA recorders."""

    def __init__(self, records, name):
        self.records, self.name = records, name

    async def async_load(self):
        if self.name in self.records.pending:
            return self.records.pending[self.name]()
        database = self.records.database
        return await database.record_io(database.read, self.name)

    def async_delay_save(self, callback, delay=0):
        self.records.pending[self.name] = callback

    async def async_save(self, value):
        self.async_delay_save(lambda: value)
        await self.records.flush()

    async def async_remove(self):
        await self.async_save(None)


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


EDITABLE_SCOPES = frozenset({"control", "location", "media"})


def pairing_scopes(vehicle):
    """Report and enforce the same permission ceiling for a projected vehicle."""
    available = {"state"}
    available.update(name for name, allowed in vehicle["grants"].items() if allowed)
    if vehicle["backendAccess"]["media"]:
        available.add("media")
    if vehicle["backendAccess"]["bluetoothStatus"]:
        available.add("bluetooth")
        if can(vehicle, 110):
            available.add("bluetooth_key")
    return available


class Database:
    def __init__(self, config: Config, *, recorder_io=False):
        self.config = config
        self._local = threading.local()
        self._worker = None
        self.connection = open_database(config.directory / "service.sqlite", config.key)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS invitations (
              digest TEXT PRIMARY KEY, expires_ms INTEGER NOT NULL, grants TEXT NOT NULL,
              history_only INTEGER NOT NULL DEFAULT 0, history_location INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS devices (
              id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL, label TEXT NOT NULL,
              issued_ms INTEGER NOT NULL, grants TEXT NOT NULL,
              history_only INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS device_phone_keys (
              device_id TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
              phone_key TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS device_history (id TEXT PRIMARY KEY);
            INSERT OR IGNORE INTO device_history SELECT id FROM devices;
        """)
        invitation_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(invitations)")}
        if "history_only" not in invitation_columns:
            with self.connection as c:
                c.execute("ALTER TABLE invitations ADD COLUMN history_only INTEGER NOT NULL DEFAULT 0")
        if "history_location" not in invitation_columns:
            # Existing codes keep the explicitly granted location scope, if any.
            with self.connection as c:
                c.execute("ALTER TABLE invitations ADD COLUMN history_location INTEGER NOT NULL DEFAULT 1")
        if "history_only" not in {row[1] for row in self.connection.execute("PRAGMA table_info(devices)")}:
            with self.connection as c:
                c.execute("BEGIN IMMEDIATE")
                c.execute("ALTER TABLE devices ADD COLUMN history_only INTEGER NOT NULL DEFAULT 0")
                c.execute("UPDATE devices SET history_only=1 WHERE label LIKE '仅记录 ·%'")
        if self.read("instance") is None:
            self.write({"instance": str(uuid4()), "simulation": config.simulation, "scenario": config.scenario})
        if self.read("simulation") is not config.simulation or self.read("scenario", "demo") != config.scenario:
            self.close()
            raise StorageStartupError("模拟与真实车辆必须使用独立的数据目录，请核对 LEAPMORE_DATA_DIR。")
        self.instance = self.read("instance")
        if recorder_io:
            # The runtime owns one ordered SQLCipher recorder worker. Its WAL
            # connection is independent from short device and grant lookups.
            self.connection.execute("PRAGMA journal_mode=WAL")
            self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="leapmore-ledger")

    def _record_op(self, operation, args):
        if not hasattr(self._local, "recorder"):
            c = open_database(self.config.directory / "service.sqlite", self.config.key, existing=True)
            try:
                row = c.execute("SELECT value FROM settings WHERE name='instance'").fetchone()
                if not row or json.loads(row[0]) != self.instance:
                    raise StorageStartupError("数据目录与运行中的实例不匹配。")
                self._local.recorder = c
            except BaseException:
                c.close()
                raise
        return operation(*args)

    async def record_io(self, operation, *args):
        if self._worker is None:  # Offline setup and restore run synchronously.
            return operation(*args)
        task = asyncio.get_running_loop().run_in_executor(self._worker, self._record_op, operation, args)
        return await finish_write(task)

    def _close_recorder(self):
        if hasattr(self._local, "recorder"):
            self._local.recorder.close()
            del self._local.recorder

    def close(self):
        try:
            if self._worker is not None:
                try:
                    self._worker.submit(self._close_recorder).result()
                finally:
                    self._worker.shutdown()
                    self._worker = None
        finally:
            self.connection.close()

    def read(self, name, default=None):
        connection = getattr(self._local, "recorder", self.connection)
        row = connection.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def write(self, values):
        # Keep JSON conversion outside the short SQL writer lock, including
        # when one sample completes a monthly track and updates its ledger.
        entries = [(name, json.dumps(value, allow_nan=False, separators=(",", ":"), ensure_ascii=False)
                    if value is not None else None) for name, value in values.items()]
        with getattr(self._local, "recorder", self.connection) as c:
            for name, raw in entries:
                if raw is None:
                    c.execute("DELETE FROM settings WHERE name=?", (name,))
                else:
                    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, raw))

    def invite(self, grants: dict, vehicles: dict, *, history_only=False, history_location=True):
        require(isinstance(grants, dict) and 0 < len(grants) <= 32)
        for ref, scopes in grants.items():
            require(ref in vehicles, "vehicle_unavailable")
            require(isinstance(scopes, list) and len(scopes) <= len(SCOPES)
                    and all(isinstance(s, str) for s in scopes) and "state" in scopes
                    and len(set(scopes)) == len(scopes) and set(scopes) <= SCOPES)
            require(valid_bluetooth_key_scopes(scopes), "forbidden")
            if history_only:
                require("mileage" in scopes and set(scopes) <= HISTORY_SCOPES, "forbidden")
            # Snapshot only the requested car's current rights. A broader share tomorrow
            # must not activate permissions that could not be granted today.
            vehicle = vehicles[ref]
            binding = Binding(ref, "invitation", frozenset(scopes), vehicle, history_only=history_only)
            require(set(scopes) <= pairing_scopes(project_vehicle(binding, vehicle.vehicle)), "forbidden")
        code = secrets.token_urlsafe(18)
        expires = now_ms() + 5 * 60_000
        with self.connection as c:
            # Generating a fresh code invalidates any unconsumed one.
            c.execute("DELETE FROM invitations")
            c.execute("INSERT INTO invitations(digest,expires_ms,grants,history_only,history_location) "
                      "VALUES(?,?,?,?,?)", (digest(code), expires, json.dumps(grants),
                                           int(history_only), int(history_location)))
        return {"code": code, "expires_at": expires, "url": self.config.public_url}

    def pair(self, params):
        fields(params, ("code", "device_id"), ("label", "purpose", "phone_key"))
        phone_key = pairing_phone_key(params)
        require("purpose" not in params or params["purpose"] == "history")
        did = uuid(params["device_id"])
        label = params.get("label", "LeapMore")
        require(isinstance(label, str) and 0 < len(label.strip()) <= 64 and label.isprintable())
        code = params["code"]
        require(isinstance(code, str) and len(code) <= 256)
        token = secrets.token_urlsafe(32)
        with self.connection as c:
            row = c.execute("SELECT * FROM invitations WHERE digest=?", (digest(code),)).fetchone()
            require(row and row["expires_ms"] > now_ms(), "unauthorized")
            require(row["history_only"] == 0 or params.get("purpose") == "history", "history_only")
            grants = json.loads(row["grants"])
            if params.get("purpose") == "history":
                # The management page's full-access defaults do not imply consent
                # to sharing tracks with a phone that only synchronizes records.
                allowed = HISTORY_SCOPES if row["history_location"] == 1 else HISTORY_SCOPES - {"location"}
                grants = {ref: sorted(set(scopes) & allowed)
                          for ref, scopes in grants.items() if "mileage" in scopes}
                require(grants, "forbidden")
                label = "仅记录 · " + label[:50]
            elif not phone_key:
                grants = {ref: [scope for scope in scopes if scope != "bluetooth_key"]
                          for ref, scopes in grants.items()}
            # Device IDs scope command receipts. A revoked installation cannot be recreated.
            require(c.execute("INSERT OR IGNORE INTO device_history VALUES(?)", (did,)).rowcount == 1, "conflict")
            require(c.execute("DELETE FROM invitations WHERE digest=?", (digest(code),)).rowcount == 1,
                    "unauthorized")
            c.execute("INSERT INTO devices VALUES(?,?,?,?,?,?)",
                      (did, digest(token), label.strip(), now_ms(), json.dumps(grants),
                       int(params.get("purpose") == "history")))
            if phone_key and any("bluetooth_key" in paired_scopes(scopes) for scopes in grants.values()):
                c.execute("INSERT INTO device_phone_keys(device_id,phone_key) VALUES(?,?)", (did, phone_key))
        return {"token": token, "device_id": did, "instance_id": self.instance, "protocol_version": 1}

    def devices(self):
        return [{"device_id": r["id"], "label": r["label"], "grants": json.loads(r["grants"]),
                 "issued_at": r["issued_ms"], "history_only": bool(r["history_only"])} for r in self.connection.execute(
                     "SELECT id,label,grants,issued_ms,history_only FROM devices ORDER BY issued_ms DESC")]

    def editable_grants(self, device_id, ref):
        """Only an existing full pairing for this car can be edited."""
        row = self.connection.execute("SELECT grants,history_only FROM devices WHERE id=?", (device_id,)).fetchone()
        require(row, "not_found")
        require(row["history_only"] == 0, "history_only")
        grants = json.loads(row["grants"])
        require(ref in grants, "vehicle_unavailable")
        require(isinstance(grants[ref], list) and "state" in grants[ref]
                and all(isinstance(scope, str) for scope in grants[ref]), "forbidden")
        return grants

    @staticmethod
    def _replace_grants(connection, device_id, grants):
        connection.execute("UPDATE devices SET grants=? WHERE id=?", (json.dumps(grants), device_id))
        if not any("bluetooth_key" in paired_scopes(scopes) for scopes in grants.values()):
            connection.execute("DELETE FROM device_phone_keys WHERE device_id=?", (device_id,))

    def set_device_scope(self, device_id, ref, scope, enabled, vehicles):
        """Change one permission in place. Never restore a dependent key grant."""
        require(scope in EDITABLE_SCOPES and type(enabled) is bool)
        with self.connection as c:
            # Re-read after the network check. A phone can revoke itself in the meantime.
            grants = self.editable_grants(device_id, ref)
            scopes = paired_scopes(grants[ref])
            if enabled:
                vehicle = vehicles.get(ref)
                require(vehicle and not vehicle.options.get("removed"), "vehicle_unavailable")
                scopes |= {scope}
                projected = project_vehicle(Binding(ref, device_id, scopes, vehicle), vehicle.vehicle)
                require(scope in pairing_scopes(projected), "forbidden")
            else:
                scopes -= {scope}
                if scope == "control":
                    scopes -= {"bluetooth_key"}
            grants[ref] = [name for name in grants[ref] if name in scopes]
            if enabled and scope not in grants[ref]:
                grants[ref].append(scope)
            self._replace_grants(c, device_id, grants)

    def resolve(self, token: str, vehicles):
        require(isinstance(token, str) and 24 <= len(token) <= 512, "unauthorized")
        row = self.connection.execute("""
            SELECT d.id, d.grants, d.history_only, k.phone_key
            FROM devices d LEFT JOIN device_phone_keys k ON d.id=k.device_id
            WHERE d.digest=?
        """, (digest(token),)).fetchone()
        require(row and row["history_only"] in (0, 1), "unauthorized")
        history = bool(row["history_only"])
        bindings = []
        for ref, granted in json.loads(row["grants"]).items():
            if ref in vehicles:
                scopes = paired_scopes(granted, history_only=history)
                phone_key = (row["phone_key"] or "") if "bluetooth_key" in scopes else ""
                bindings.append(Binding(ref, row["id"], scopes, vehicles[ref], history_only=history,
                                        phone_key=phone_key))
        return bindings

    def revoke(self, params, token=None):
        fields(params, ("device_id",))
        did = uuid(params["device_id"])
        with self.connection as c:
            if token is None:
                c.execute("DELETE FROM devices WHERE id=?", (did,))
            else:
                require(c.execute("DELETE FROM devices WHERE id=? AND digest=?", (did, digest(token))).rowcount,
                        "unauthorized")
        return {"revoked": True}

    def forget_vehicle(self, ref):
        """Do not restore a removed vehicle's grants when the VIN is re-added."""
        with self.connection as c:
            for item in c.execute("SELECT id,grants FROM devices").fetchall():
                grants = json.loads(item["grants"])
                if ref in grants:
                    del grants[ref]
                    if grants:
                        self._replace_grants(c, item["id"], grants)
                    else:
                        c.execute("DELETE FROM devices WHERE id=?", (item["id"],))
            for item in c.execute("SELECT digest,grants FROM invitations").fetchall():
                if ref in json.loads(item["grants"]):
                    c.execute("DELETE FROM invitations WHERE digest=?", (item["digest"],))

    def revoke_all(self):
        with self.connection as c:
            c.execute("DELETE FROM devices")
            c.execute("DELETE FROM invitations")
