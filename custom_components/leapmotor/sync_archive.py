"""Independent, serialized SQLite archive for raw vehicle observations and sync history."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import shutil
import sqlite3
import math
import threading
import time
import uuid
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
FIELD_SCHEMA = "leapmotor.raw.v1"
_FIELD_NAMES = {"2":"longitude","3":"latitude","3724":"longitude_backup_1","3725":"latitude_backup_1","2191":"longitude_backup_2","2190":"latitude_backup_2",
           "minSingleTemp":"battery_min_temp","minBatteryTemp":"battery_min_temp","1182":"battery_min_temp","100003":"soc_precise","1204":"soc","1318":"odometer","1319":"speed","1010":"gear","1944":"vehicle_state","1258":"ready",
           "1149":"charge_connection","1197":"dc_cable_connected","47":"charge_plug","1177":"charging_voltage","1178":"charging_current","bcmKeyPositionOn3":"ready",
           "sts":"signal_time","collectTime":"collect_time","collectTimeMs":"collect_time_ms","signalMap.sts":"signal_time",
           "longitude":"longitude","latitude":"latitude","soc":"soc","totalMileage":"odometer","speed":"speed","gearStatus":"gear",
           "batteryVoltage":"charging_voltage","batteryCurrent":"charging_current","chargeState":"charge_state","vehicleState":"vehicle_state","plugStatus":"charge_plug","dcInputFastCharge":"dc_charge",
           "acInputSlowCharge":"ac_charge","socPrecise":"soc_precise"}
_FIELDS = {key:{"name":name,"unit":("degrees" if "longitude" in name or "latitude" in name else "%" if name.startswith("soc") else "km" if name=="odometer" else "km/h" if name=="speed" else "V" if name=="charging_voltage" else "A" if name=="charging_current" else "ms" if key.startswith("collectTime") else "unknown"),"notes":"Raw value as provided; no unit conversion." if key not in ("2","3","3724","3725","2191","2190","100003","1204","1318","1319","1177","1178","collectTime","collectTimeMs") else ("Vehicle supplied timestamp; original key and value retained." if key in ("sts","collectTime","collectTimeMs","signalMap.sts") else "Raw signal identifier; enum values retained without normalization.")} for key,name in _FIELD_NAMES.items()}
_FIELDS["1149"]["known_values"] = {"0":"not_connected", "1":"charging", "2":"connected_standby", "3":"connected", "4":"connected", "5":"not_connected"}
_FIELDS["1149"]["notes"] = "Observed mapping; model differences and contradictory driving frames are possible. Preserve original value."
_FIELDS["chargeState"]["notes"] = "Named T03 state; do not assume every model shares the same enum."
for _temperature_key in ("1182", "minSingleTemp", "minBatteryTemp"):
    _FIELDS[_temperature_key]["unit"] = "°C"
_TIME_FIELDS = {f"{prefix}{key}": {"name":"provider_time", "unit":"ms" if key in ("collectTime", "collectTimeMs") else "unknown"}
                for prefix in ("", "signalMap.", "data.", "source.") for key in ("collectTime", "collectTimeMs", "sts")}
_LEGACY_FIELDS = {"legacy_latitude_wgs84":{"name":"latitude", "unit":"degrees"},
                  "legacy_longitude_wgs84":{"name":"longitude", "unit":"degrees"},
                  "legacy_speed_kmh":{"name":"speed", "unit":"km/h"},
                  "legacy_soc_percent":{"name":"soc", "unit":"%"}}

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

def _has_reliable_timestamp(values):
    for value in (values or {}).values():
        if isinstance(value,bool) or value is None: continue
        try:
            number = float(value)
            if math.isfinite(number) and number > 0: return True
        except (ValueError,TypeError,OverflowError):
            if isinstance(value,str):
                try:
                    datetime.fromisoformat(value.replace("Z","+00:00")); return True
                except ValueError: pass
    return False

def _install_ha_membership_view(c):
    """Keep the original HA reader and its INSERTs working across a downgrade."""
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='record_membership_items'").fetchone():
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='insert_legacy_membership' "
                         "AND tbl_name='record_membership_items'").fetchone():
            raise sqlite3.OperationalError("unexpected membership view")
        c.execute("SELECT observation_id FROM record_membership_baselines LIMIT 0")
        return
    columns = [(r[1], r[5]) for r in c.execute("PRAGMA table_info(record_membership_items)")]
    if columns != [("vehicle_id", 1), ("kind", 2), ("record_id", 3), ("membership_revision", 4),
                   ("ordinal", 5), ("observation_id", 0)]:
        raise sqlite3.OperationalError("unexpected membership table")
    # Rename in place, retaining rows, uniqueness constraints and both indexes.
    # Only the old reader expands the requested revision. It sees either a full
    # baseline or the baseline followed by the appends up to that revision.
    c.execute("ALTER TABLE record_membership_items RENAME TO record_membership_baselines")
    c.execute("""
        CREATE VIEW record_membership_items AS
        SELECT * FROM record_membership_baselines
        UNION ALL
        SELECT a.vehicle_id,a.kind,a.record_id,a.membership_revision,b.ordinal,b.observation_id
        FROM record_membership_appends a JOIN record_membership_baselines b USING(vehicle_id,kind,record_id)
        WHERE b.membership_revision=a.base_revision
        UNION ALL
        SELECT a.vehicle_id,a.kind,a.record_id,a.membership_revision,m.observation_count-1,t.observation_id
        FROM record_membership_appends a JOIN record_membership_appends t USING(vehicle_id,kind,record_id)
        JOIN record_memberships m USING(vehicle_id,kind,record_id)
        WHERE t.membership_revision>a.base_revision AND t.membership_revision<=a.membership_revision
          AND m.membership_revision=t.membership_revision
    """)
    c.execute("""
        CREATE TRIGGER insert_legacy_membership INSTEAD OF INSERT ON record_membership_items
        BEGIN
            INSERT INTO record_membership_baselines VALUES
                (NEW.vehicle_id,NEW.kind,NEW.record_id,NEW.membership_revision,NEW.ordinal,NEW.observation_id);
        END
    """)


class SyncArchive:
    """One ordered writer. On WAL volumes a separate reader serves bulk history."""
    _HISTORY = frozenset({"bootstrap", "observations", "records_page", "temperature_samples", "pull",
                          "charge_positions"})
    # Seek by the primary key. A revision must have superseded the row at the
    # frozen journal head. Use the same predicate when preparing a downgrade.
    _FROZEN_ROWS = """
        FROM changes ch
        WHERE ch.vehicle_id=? AND ch.seq>? AND ch.seq<=?
          AND (ch.op='capture_event.append'
               OR (ch.op IN ('record.upsert','observation.upsert') AND NOT EXISTS (
                 SELECT 1 FROM changes newer
                 WHERE newer.vehicle_id=ch.vehicle_id AND newer.kind=ch.kind
                   AND newer.entity_id=ch.entity_id AND newer.seq>ch.seq AND newer.seq<=?
                   AND newer.op IN ('record.upsert','record.delete','observation.delete')
                   AND (newer.op='observation.delete')=(ch.op='observation.upsert')
               )))
        ORDER BY ch.seq
    """
    _ROLLBACK_SESSIONS = 8
    _ROLLBACK_CHANGES = 360_000
    _ROLLBACK_SECONDS = 0.75

    def __init__(self, path: str | Path, *, compact_memberships: bool = False, ha_compat: bool = False):
        self.path = str(path)
        self.compact_memberships = compact_memberships or ha_compat
        self._ha_compat = ha_compat
        self._baseline_table = "record_membership_items"
        self._has_appends = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="leapmotor-archive")
        self._reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="leapmotor-history")
        self._local = threading.local()
        self._wal = False
        self._unfinished = {}
        self._conn: sqlite3.Connection | None = None
        self.ready = False
        self.error = ""

    def run(self, method: str, *args):
        if method in self._HISTORY and self._wal and self.ready:
            # Only the writer registers snapshot lifetimes. Pages need neither
            # a write lock nor a transaction held open between requests.
            if method == "bootstrap" and args and (len(args) == 1 or not args[1]):
                token = self._executor.submit(self._begin_bootstrap, args[0]).result()
                args = (args[0], token, *args[2:])
            return self._reader.submit(self._read_history, method, *args).result()
        return self._executor.submit(getattr(self, method), *args).result()

    def _read_history(self, method, *args):
        if not self.ready:
            raise RuntimeError("archive_unavailable")
        if not hasattr(self._local, "reader"):
            reader = self._connect(read_only=True)
            try:
                reader.execute("PRAGMA query_only=ON")
                if reader.execute("SELECT v FROM metadata WHERE k='dataset_id'").fetchone()[0] != self._dataset:
                    raise RuntimeError("archive_unavailable")
                self._local.reader = reader
            except BaseException:
                reader.close()
                raise
        reader = self._local.reader
        # Keep vehicle checks, cursors and rows at a single committed point even
        # if the writer accepts new samples or a deletion during this request.
        reader.execute("BEGIN")
        try:
            return getattr(self, method)(*args)
        finally:
            reader.rollback()

    def _close_reader(self):
        if hasattr(self._local, "reader"):
            self._local.reader.close()
            del self._local.reader

    def _connect(self, *, read_only=False):
        uri = Path(self.path).absolute().as_uri() + "?mode=ro" if read_only else self.path
        connection = sqlite3.connect(uri, timeout=10, uri=read_only)
        connection.row_factory = sqlite3.Row
        return connection

    def open(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        c = self._connect()
        try:
            self._initialize(c)
        except BaseException:
            self._conn = None
            self.ready = False
            c.close()
            raise

    def _initialize(self, c):
        c.execute("PRAGMA foreign_keys=ON")
        wal = c.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        c.executescript("""
        CREATE TABLE IF NOT EXISTS metadata(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS vehicles(vehicle_id TEXT PRIMARY KEY,vin TEXT UNIQUE NOT NULL,display_name TEXT NOT NULL DEFAULT '',entry_id TEXT NOT NULL DEFAULT '',device_id TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS observations(observation_id TEXT PRIMARY KEY,vehicle_id TEXT NOT NULL REFERENCES vehicles(vehicle_id),origin TEXT NOT NULL,fidelity TEXT NOT NULL,field_schema TEXT NOT NULL,layout TEXT NOT NULL,coordinate_system TEXT NOT NULL,received_at_ms INTEGER NOT NULL,source_timestamps TEXT NOT NULL,signals_raw TEXT NOT NULL,legacy_record TEXT,source_key TEXT,deleted INTEGER NOT NULL DEFAULT 0,UNIQUE(vehicle_id,source_key));
        CREATE TABLE IF NOT EXISTS records(vehicle_id TEXT NOT NULL REFERENCES vehicles(vehicle_id),kind TEXT NOT NULL,record_id TEXT NOT NULL,data TEXT NOT NULL,deleted INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(vehicle_id,kind,record_id));
        CREATE TABLE IF NOT EXISTS record_observations(vehicle_id TEXT NOT NULL,kind TEXT NOT NULL,record_id TEXT NOT NULL,observation_id TEXT NOT NULL,ordinal INTEGER NOT NULL,PRIMARY KEY(vehicle_id,kind,record_id,observation_id));
        CREATE TABLE IF NOT EXISTS record_memberships(vehicle_id TEXT NOT NULL,kind TEXT NOT NULL,record_id TEXT NOT NULL,membership_revision INTEGER NOT NULL CHECK(membership_revision>=1),coverage TEXT NOT NULL CHECK(coverage IN ('complete','partial','unavailable')),observation_count INTEGER NOT NULL CHECK(observation_count>=0),snapshot_id TEXT NOT NULL UNIQUE,created_at_ms INTEGER NOT NULL,PRIMARY KEY(vehicle_id,kind,record_id,membership_revision));
        CREATE TABLE IF NOT EXISTS record_membership_items(vehicle_id TEXT NOT NULL,kind TEXT NOT NULL,record_id TEXT NOT NULL,membership_revision INTEGER NOT NULL,ordinal INTEGER NOT NULL,observation_id TEXT NOT NULL,PRIMARY KEY(vehicle_id,kind,record_id,membership_revision,ordinal),UNIQUE(vehicle_id,kind,record_id,membership_revision,observation_id));
        CREATE TABLE IF NOT EXISTS capture_events(event_id TEXT PRIMARY KEY,vehicle_id TEXT NOT NULL REFERENCES vehicles(vehicle_id),data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS changes(vehicle_id TEXT NOT NULL,seq INTEGER NOT NULL,commit_id TEXT NOT NULL,op TEXT NOT NULL,entity_id TEXT NOT NULL,data TEXT NOT NULL,kind TEXT NOT NULL DEFAULT '',PRIMARY KEY(vehicle_id,seq));
        CREATE TABLE IF NOT EXISTS snapshots(snapshot_id TEXT PRIMARY KEY,vehicle_id TEXT NOT NULL,head_seq INTEGER NOT NULL,expires INTEGER NOT NULL,items TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshot_items(snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,ordinal INTEGER NOT NULL,seq INTEGER NOT NULL,PRIMARY KEY(snapshot_id,ordinal));
        CREATE TABLE IF NOT EXISTS legacy_imports(vehicle_id TEXT NOT NULL,kind TEXT NOT NULL,record_id TEXT NOT NULL,PRIMARY KEY(vehicle_id,kind,record_id));
        CREATE TABLE IF NOT EXISTS migration_status(vehicle_id TEXT PRIMARY KEY,status TEXT NOT NULL,updated_at_ms INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS observations_vehicle_time ON observations(vehicle_id,received_at_ms,observation_id);
        """)
        # Standalone opt-in only. Standard HA archives keep their original schema.
        # A full replacement, deletion or legacy import still creates a dense
        # baseline. Each subsequent append stores its single new observation.
        if self.compact_memberships:
            schema = """
                CREATE TABLE IF NOT EXISTS record_membership_appends(
                    vehicle_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
                    membership_revision INTEGER NOT NULL,
                    base_revision INTEGER NOT NULL CHECK(base_revision >= 0 AND base_revision < membership_revision),
                    observation_id TEXT NOT NULL,
                    PRIMARY KEY(vehicle_id, kind, record_id, membership_revision),
                    FOREIGN KEY(vehicle_id, kind, record_id, membership_revision)
                        REFERENCES record_memberships(vehicle_id, kind, record_id, membership_revision)
                        ON DELETE CASCADE
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS record_observations_ordinal
                    ON record_observations(vehicle_id, kind, record_id, ordinal);
            """
            if self._ha_compat:
                try:
                    # No history rewrite. Even a failure after the rename rolls
                    # the schema back before the first compact append can run.
                    with c:
                        c.executescript("BEGIN IMMEDIATE;\n" + schema)
                        _install_ha_membership_view(c)
                    self._baseline_table = "record_membership_baselines"
                except sqlite3.Error as err:
                    self.compact_memberships = False
                    self._baseline_table = "record_membership_items"
                    logging.getLogger(__name__).warning(
                        "同步档案暂时沿用完整成员清单，紧凑存储初始化失败 (%s)", type(err).__name__)
            else:
                c.executescript(schema)
        # Always honor existing snapshots, even if a later writer opts out.
        self._has_appends = bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_membership_appends'"
        ).fetchone())
        self._upgrade_journal(c)
        # Materialized pages and in-flight pages from both seek versions survive
        # restart. Old readers safely expire unconverted seek snapshots on open.
        c.execute("DELETE FROM snapshots WHERE items NOT IN ('[]','seek-v1','seek-v2')")
        for key in ("source_id", "dataset_id", "cursor_secret"):
            if c.execute("SELECT 1 FROM metadata WHERE k=?", (key,)).fetchone() is None:
                c.execute("INSERT INTO metadata VALUES(?,?)", (key, uuid.uuid4().hex if key != "cursor_secret" else os.urandom(32).hex()))
        c.execute("DELETE FROM snapshots WHERE expires < ?",(int(time.time()),))
        self._dataset = c.execute("SELECT v FROM metadata WHERE k='dataset_id'").fetchone()[0]
        c.commit(); self._conn = c; self.ready = True
        self._backfill_memberships(c); c.commit()
        self._wal = wal

    @staticmethod
    def _upgrade_journal(c):
        """Repair interrupted older kind migrations before serving any pages."""
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='changes_revisions'").fetchone():
            return
        with c:
            c.execute("BEGIN IMMEDIATE")
            if "kind" not in {row[1] for row in c.execute("PRAGMA table_info(changes)")}:
                c.execute("ALTER TABLE changes ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            # Samples and events are immutable. Only record revisions and
            # tombstones can supersede a journal entry. Keep this index small.
            c.execute("""CREATE INDEX changes_revisions ON changes(vehicle_id,kind,entity_id,seq,op)
                         WHERE op IN ('record.upsert','record.delete','observation.delete')""")
            # The original ALTER could commit before the field was populated.
            # Scan just the sparse index, without retaining old payloads in RAM.
            last = ("", "", "", 0)
            while rows := c.execute("""
                SELECT vehicle_id,kind,entity_id,seq,data FROM changes INDEXED BY changes_revisions
                WHERE op IN ('record.upsert','record.delete','observation.delete')
                  AND kind='' AND op!='observation.delete' AND (vehicle_id,kind,entity_id,seq)>(?,?,?,?)
                ORDER BY vehicle_id,kind,entity_id,seq LIMIT 256
            """, last).fetchall():
                c.executemany("UPDATE changes SET kind=? WHERE vehicle_id=? AND seq=?",
                              ((json.loads(row[4]).get("kind", ""), row[0], row[3]) for row in rows))
                last = tuple(rows[-1])[:4]

    def _prepare_rollback(self, c):
        """Best effort only. Never build a full snapshot in a page request."""
        if not self._unfinished or self.path == ":memory:" or c.in_transaction:
            return
        now = int(time.time())
        deadline = time.monotonic() + self._ROLLBACK_SECONDS
        c.execute("PRAGMA busy_timeout=0")
        c.set_progress_handler(lambda: time.monotonic() >= deadline, 4096)
        try:
            # Existing legacy snapshots also count against the disk allowance,
            # so repeated restart cycles cannot keep allocating a fresh budget.
            used = c.execute("SELECT COALESCE(SUM(head_seq),0) FROM snapshots "
                             "WHERE items='[]' AND expires>=?", (now,)).fetchone()[0]
            remaining = min(self._ROLLBACK_CHANGES, 2 * self._ROLLBACK_CHANGES - used)
            for sid in reversed(self._unfinished):
                if remaining <= 0 or time.monotonic() >= deadline:
                    break
                with c:
                    c.execute("BEGIN IMMEDIATE")
                    row = c.execute("SELECT vehicle_id,head_seq FROM snapshots WHERE snapshot_id=? "
                                    "AND items='seek-v2' AND expires>=?", (sid, now)).fetchone()
                    if not row or row[1] > remaining:
                        continue
                    vid, head = row
                    # Leave room for the mapping, its index, WAL and checkpoint.
                    if shutil.disk_usage(Path(self.path).parent).free < 320 * head + 16 * 1024**2:
                        continue
                    c.execute("INSERT INTO snapshot_items(snapshot_id,ordinal,seq) "
                              "SELECT ?,ROW_NUMBER() OVER (ORDER BY ch.seq)-1,ch.seq " + self._FROZEN_ROWS,
                              (sid, vid, 0, head, head))
                    c.execute("UPDATE snapshots SET items='[]' WHERE snapshot_id=?", (sid,))
                remaining -= head
        finally:
            c.set_progress_handler(None, 0)

    def close(self, *, preserve_pages=True) -> None:
        normal = preserve_pages and self.ready
        self.ready = False
        if self._wal:
            self._wal = False
            self._reader.submit(self._close_reader).result()
        if self._conn:
            try:
                if normal:
                    self._prepare_rollback(self._conn)
            except Exception as err:
                # sqlite3 and SQLCipher have distinct error classes. A failed
                # transaction leaves a seek snapshot for this version to retry.
                logging.getLogger(__name__).warning("旧版续传准备未完成 (%s)", type(err).__name__)
            finally:
                self._unfinished.clear()
                self._conn.close()
                self._conn = None

    def recover(self):
        """Reopen after an archive I/O failure; emit recovery facts in the new connection."""
        self.close(preserve_pages=False); self.open(); self.add_recovery_events()

    def add_recovery_events(self):
        c=self._c(); now=int(time.time()*1000)
        with c:
            for row in c.execute("SELECT vehicle_id FROM vehicles").fetchall():
                vid=row[0]; eid=str(uuid.uuid4()); ev={"event":"archive_recovered","occurred_at_ms":now,"origin":"leapmotor_cloud","request_result":"archive reopened after storage error"}
                c.execute("INSERT INTO capture_events VALUES(?,?,?)",(eid,vid,_json(ev))); self._event(vid,"capture_event.append",eid,ev)

    def shutdown(self) -> None:
        """Call after close has run on the worker, from the owning event-loop thread."""
        self._executor.shutdown(wait=True, cancel_futures=False)
        self._reader.shutdown(wait=True, cancel_futures=False)

    def _c(self):
        if not self.ready or self._conn is None: raise RuntimeError("archive_unavailable")
        return getattr(self._local, "reader", self._conn)

    def _meta(self, key): return self._c().execute("SELECT v FROM metadata WHERE k=?",(key,)).fetchone()[0]
    def _require_vehicle(self, vid, expected_vin=None):
        row = self._c().execute("SELECT vin FROM vehicles WHERE vehicle_id=?", (vid,)).fetchone()
        if not row or (expected_vin is not None and row[0] != str(expected_vin).strip().upper()):
            raise ValueError("vehicle_unavailable")
    def info(self):
        rows=self._c().execute("SELECT status FROM migration_status").fetchall()
        migration="complete" if rows and all(r[0]=="complete" for r in rows) else "pending_or_partial"
        return {"protocol_version":1,"source_id":self._meta("source_id"),"dataset_id":self._meta("dataset_id"),"ready":self.ready,"commands":["info","vehicles","bootstrap","pull","observations","records","membership"],"membership_contract_version":1,"capabilities":{"membership_v1":1,"stable_membership_revisions":True,"membership_coverage":True,"membership_count":True},"field_schema":"leapmotor.raw.v1","fields":_FIELDS,
                "schemas": {FIELD_SCHEMA:{"fields":_FIELDS,"source_timestamps":_TIME_FIELDS}, "leapmotor.legacy.v1":{"fields":_LEGACY_FIELDS,"source_timestamps":{"legacy_ha_sample_time_seconds":{"unit":"s"}}}},
                "raw_full_retention":True,"retention":"unbounded; explicit deletion only","migration":{"status":migration,"fidelity":"legacy_processed/legacy_partial"},"limitations":["administrator_only","no_data_purge_command","legacy files already evicted by HA are unrecoverable","archive I/O failures retry on a later vehicle poll"]}

    def ensure_vehicle(self, vin: str, name="", entry_id="", device_id=""):
        vin=str(vin or "").strip().upper()
        if not vin: raise ValueError("vehicle_unavailable")
        c=self._c(); row=c.execute("SELECT vehicle_id FROM vehicles WHERE vin=?",(vin,)).fetchone()
        if row: c.execute("UPDATE vehicles SET display_name=?,entry_id=?,device_id=? WHERE vin=?",(name,entry_id,device_id,vin)); c.commit(); return row[0]
        vid=str(uuid.uuid4())
        with c:
            c.execute("INSERT INTO vehicles(vehicle_id,vin,display_name,entry_id,device_id) VALUES(?,?,?,?,?)",(vid,vin,name,entry_id,device_id))
            c.execute("INSERT INTO migration_status VALUES(?,?,?)",(vid,"pending",int(time.time()*1000)))
        return vid

    def set_migration_status(self, vid, status, expected_vin=None):
        self._require_vehicle(vid, expected_vin)
        if status not in ("pending","partial","complete"): raise ValueError("invalid_format")
        self._c().execute("INSERT INTO migration_status VALUES(?,?,?) ON CONFLICT(vehicle_id) DO UPDATE SET status=excluded.status,updated_at_ms=excluded.updated_at_ms",(vid,status,int(time.time()*1000))); self._c().commit()

    def add_stop_events(self, vehicle_ids=()):
        """Accept legacy IDs. Live collectors pass (archive ID, VIN) pairs."""
        c = self._c()
        now = int(time.time() * 1000)
        verified = set()
        with c:
            for target in vehicle_ids:
                if isinstance(target, tuple):
                    vid, vin = target
                    try:
                        self._require_vehicle(vid, vin or "")
                    except ValueError:
                        # An obsolete binding must not cancel the shutdown facts
                        # of healthy siblings or interrupt the final checkpoint.
                        logging.getLogger(__name__).warning("停止采集时跳过未匹配的车辆")
                        continue
                else:
                    vid = target
                    self._require_vehicle(vid)
                verified.add(vid)
            for vid in verified:
                eid=str(uuid.uuid4()); ev={"event":"collector_stopped","occurred_at_ms":now,"origin":"leapmotor_cloud","request_result":"HA stopping; exact last sample boundary may be unknown"}
                c.execute("INSERT INTO capture_events VALUES(?,?,?)",(eid,vid,_json(ev))); self._event(vid,"capture_event.append",eid,ev)

    def vehicles(self, configured=()):
        c=self._c(); rows=[]
        for r in c.execute("SELECT * FROM vehicles ORDER BY vin"):
            cfg=next((x for x in configured if str(x.get("vin","")).strip().upper()==r["vin"]),{})
            migration=c.execute("SELECT status FROM migration_status WHERE vehicle_id=?",(r["vehicle_id"],)).fetchone()
            rows.append({"vehicle_id":r["vehicle_id"],"vin":r["vin"],"name":cfg.get("name") or r["display_name"],"entry_id":cfg.get("entry_id") or None,"device_id":cfg.get("device_id") or None,"loaded":bool(cfg.get("loaded")),"archive_ready":self.ready,"migration_status":migration[0] if migration else "pending"})
        return rows

    def app_scope(self, vid, vin):
        """Resolve a paired archive ID and VIN together, without reading the rest of the fleet."""
        row = self._c().execute("""
            SELECT v.vehicle_id, v.vin, v.display_name, m.status FROM vehicles v
            LEFT JOIN migration_status m ON m.vehicle_id = v.vehicle_id
            WHERE v.vehicle_id = ? AND v.vin = ?
        """, (vid, vin)).fetchone()
        if row is None:
            raise ValueError("vehicle_unavailable")
        return {
            "protocol_version": PROTOCOL_VERSION, "source_id": self._meta("source_id"),
            "dataset_id": self._meta("dataset_id"), "ready": self.ready, "membership_contract_version": 1,
            "vehicle": {"vehicle_id": row[0], "vin": row[1], "name": row[2],
                        "migration_status": row[3] or "pending"},
        }

    def _event(self, vid, op, eid, data):
        if op == "capture_event.append":
            data = {**data, "event_id": eid, "vehicle_id": vid}
        c=self._c(); seq=(c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM changes WHERE vehicle_id=?",(vid,)).fetchone()[0]); cid=str(uuid.uuid4())
        c.execute("INSERT INTO changes(vehicle_id,seq,commit_id,op,entity_id,data,kind) VALUES(?,?,?,?,?,?,?)",
                  (vid,seq,cid,op,eid,_json(data),data.get("kind", "") if op.startswith("record.") else "")); return seq

    def _backfill_memberships(self, c):
        rows=c.execute("""
            SELECT r.vehicle_id,r.kind,r.record_id FROM records r
            WHERE r.deleted=0 AND NOT EXISTS (
                SELECT 1 FROM record_memberships m
                WHERE m.vehicle_id=r.vehicle_id AND m.kind=r.kind AND m.record_id=r.record_id
            )
        """).fetchall()
        for row in rows:
            ids=[item[0] for item in c.execute("""
                SELECT ro.observation_id FROM record_observations ro
                JOIN observations o ON o.vehicle_id=ro.vehicle_id AND o.observation_id=ro.observation_id
                WHERE o.deleted=0 AND ro.vehicle_id=? AND ro.kind=? AND ro.record_id=?
                ORDER BY ro.ordinal,ro.observation_id
            """,(row[0],row[1],row[2])).fetchall()]
            self._write_membership(c,row[0],row[1],row[2],ids,
                                   "unavailable" if not ids else "partial",1)
            stored=c.execute("SELECT data FROM records WHERE vehicle_id=? AND kind=? AND record_id=?",
                             (row[0],row[1],row[2])).fetchone()
            if stored:
                data=json.loads(stored[0])
                data=self._record_with_membership(c,row[0],row[1],row[2],data)
                c.execute("UPDATE records SET data=? WHERE vehicle_id=? AND kind=? AND record_id=?",
                          (_json(data),row[0],row[1],row[2]))
                self._event(row[0],"record.upsert",row[2],data)

    def _write_membership(self, c, vid, kind, record_id, observation_ids, coverage, revision):
        if coverage not in ("complete","partial","unavailable"):
            raise ValueError("invalid_format")
        ids=list(dict.fromkeys(observation_ids))
        if coverage=="unavailable" and ids:
            raise ValueError("invalid_format")
        for observation_id in ids:
            if not c.execute("SELECT 1 FROM observations WHERE vehicle_id=? AND observation_id=? AND deleted=0",
                             (vid,observation_id)).fetchone():
                raise ValueError("not_found")
        snapshot_id=self._membership_header(c, vid, kind, record_id, revision, coverage, len(ids))
        for ordinal,observation_id in enumerate(ids):
            c.execute(f"INSERT INTO {self._baseline_table} VALUES(?,?,?,?,?,?)",
                      (vid,kind,record_id,revision,ordinal,observation_id))
        return snapshot_id

    @staticmethod
    def _membership_header(c, vid, kind, record_id, revision, coverage, count):
        snapshot_id = str(uuid.uuid4())
        c.execute("INSERT INTO record_memberships VALUES(?,?,?,?,?,?,?,?)",
                  (vid, kind, record_id, revision, coverage, count, snapshot_id, int(time.time() * 1000)))
        return snapshot_id

    def _append_membership(self, c, vid, kind, record_id, previous, observation_id):
        """Append one newly linked, verified observation in the recorder's transaction."""
        previous_revision = int(previous["membership_revision"]) if previous else 0
        count = int(previous["observation_count"]) if previous else 0
        key = (vid, kind, record_id)
        base = c.execute("""
            SELECT base_revision FROM record_membership_appends
            WHERE vehicle_id=? AND kind=? AND record_id=? AND membership_revision=?
        """, (*key, previous_revision)).fetchone()
        base_revision = base[0] if base else previous_revision
        revision = previous_revision + 1
        self._membership_header(c, *key, revision, "partial", count + 1)
        c.execute("INSERT INTO record_membership_appends VALUES(?,?,?,?,?,?)",
                  (*key, revision, base_revision, observation_id))

    def _member_rows(self, c, vid, kind, record_id, membership, offset, size):
        """Read a stable page with at most two indexed ranges, without replaying a chain."""
        key = (vid, kind, record_id)
        revision = membership["membership_revision"]
        count = membership["observation_count"]
        if not self._has_appends:
            return c.execute("""
                SELECT observation_id FROM record_membership_items
                WHERE vehicle_id=? AND kind=? AND record_id=? AND membership_revision=?
                ORDER BY ordinal LIMIT ? OFFSET ?
            """, (*key, revision, size, offset)).fetchall()
        base = c.execute("""
            SELECT base_revision FROM record_membership_appends
            WHERE vehicle_id=? AND kind=? AND record_id=? AND membership_revision=?
        """, (*key, revision)).fetchone()
        base_revision = base[0] if base else revision
        # Every revision after the baseline added exactly one member. Revision
        # zero is a virtual empty baseline for a newly started recording.
        base_count = count - (revision - base_revision)
        if base_count < 0 or (base_revision == 0 and base_count):
            raise ValueError("invalid_format")
        rows = []
        if offset < base_count:
            rows = c.execute(f"""
                SELECT observation_id FROM {self._baseline_table}
                WHERE vehicle_id=? AND kind=? AND record_id=? AND membership_revision=?
                  AND ordinal>=? AND ordinal<? ORDER BY ordinal LIMIT ?
            """, (*key, base_revision, offset, base_count, size)).fetchall()
        if base and len(rows) < size:
            after = base_revision + max(offset - base_count, 0)
            rows.extend(c.execute("""
                SELECT observation_id FROM record_membership_appends
                WHERE vehicle_id=? AND kind=? AND record_id=? AND base_revision=?
                  AND membership_revision>? AND membership_revision<=?
                ORDER BY membership_revision LIMIT ?
            """, (*key, base_revision, after, revision, size - len(rows))).fetchall())
        if len(rows) != min(size, max(count - offset, 0)):
            raise ValueError("invalid_format")
        return rows

    def _current_membership(self, c, vid, kind, record_id):
        return c.execute("""
            SELECT * FROM record_memberships WHERE vehicle_id=? AND kind=? AND record_id=?
            ORDER BY membership_revision DESC LIMIT 1
        """,(vid,kind,record_id)).fetchone()

    def _record_with_membership(self, c, vid, kind, record_id, data):
        membership=self._current_membership(c,vid,kind,record_id)
        return {**data,
                "membership_revision":int(membership["membership_revision"]) if membership else None,
                "membership_coverage":membership["coverage"] if membership else "unavailable",
                "observation_count":int(membership["observation_count"]) if membership else 0}

    def put_record(self, vid, kind, record_id, data):
        self._require_vehicle(vid)
        if kind not in ("trip", "charge") or not record_id: raise ValueError("invalid_format")
        # Strictly retain protocol metadata; discard all derived business statistics.
        allowed={k:data[k] for k in ("record_id","kind","phase","revision","boundary_hint","algorithm_version","legacy_source") if k in data}
        allowed.update(record_id=record_id,kind=kind)
        c=self._c()
        with c:
            if not self._current_membership(c,vid,kind,record_id):
                self._write_membership(c,vid,kind,record_id,[],"unavailable",1)
            allowed=self._record_with_membership(c,vid,kind,record_id,allowed)
            c.execute("INSERT INTO records VALUES(?,?,?,?,0) ON CONFLICT(vehicle_id,kind,record_id) DO UPDATE SET data=excluded.data,deleted=0",(vid,kind,record_id,_json(allowed)))
            self._event(vid,"record.upsert",record_id,allowed)

    def associate_observation(self, vid, kind, record_id, observation_id, phase, started_at_ms, ended_at_ms=None,
                              expected_vin=None):
        self._require_vehicle(vid, expected_vin)
        if kind not in ("trip","charge"): raise ValueError("invalid_format")
        c=self._c()
        with c:
            old = c.execute("SELECT data,deleted FROM records WHERE vehicle_id=? AND kind=? AND record_id=?",
                            (vid, kind, record_id)).fetchone()
            if old and old["deleted"]:
                return False
            linked = False
            ordinal = None
            if observation_id:
                if not c.execute("SELECT 1 FROM observations WHERE vehicle_id=? AND observation_id=? AND deleted=0",(vid,observation_id)).fetchone(): raise ValueError("not_found")
                ordinal=c.execute("SELECT COALESCE(MAX(ordinal),-1)+1 FROM record_observations WHERE vehicle_id=? AND kind=? AND record_id=?",(vid,kind,record_id)).fetchone()[0]
                cur=c.execute("INSERT OR IGNORE INTO record_observations VALUES(?,?,?,?,?)",(vid,kind,record_id,observation_id,ordinal))
                linked = bool(cur.rowcount)
            boundary={"source":"HA grouping hint","started_at_ms":started_at_ms,"ended_at_ms":ended_at_ms}
            previous = json.loads(old["data"]) if old else {}
            if phase == "recording" and previous.get("phase") in ("completed", "partial"):
                # An interrupted delivery may replay a prior active sample after
                # its closing boundary committed. Preserve the terminal phase.
                if not linked:
                    return False
                phase = previous["phase"]
                boundary = previous.get("boundary_hint")
            membership=self._current_membership(c,vid,kind,record_id)
            if (not linked and old and previous.get("phase") == phase
                    and previous.get("boundary_hint") == boundary and membership):
                return False
            rev = int(previous.get("revision", 0)) + 1
            data={"record_id":record_id,"kind":kind,"phase":phase,"revision":rev,"algorithm_version":"ha-grouping-v1","legacy_source":previous.get("legacy_source"),"boundary_hint":boundary}
            if self.compact_memberships and linked and (membership is not None or ordinal == 0):
                self._append_membership(c, vid, kind, record_id, membership, observation_id)
            elif linked or membership is None:
                ids=[item[0] for item in c.execute("""
                    SELECT ro.observation_id FROM record_observations ro
                    JOIN observations o ON o.vehicle_id=ro.vehicle_id AND o.observation_id=ro.observation_id
                    WHERE o.deleted=0 AND ro.vehicle_id=? AND ro.kind=? AND ro.record_id=?
                    ORDER BY ro.ordinal,ro.observation_id
                """,(vid,kind,record_id)).fetchall()]
                membership_revision=(int(membership["membership_revision"])+1) if membership else 1
                self._write_membership(c,vid,kind,record_id,ids,
                                       "partial" if ids else "unavailable",membership_revision)
            data=self._record_with_membership(c,vid,kind,record_id,data)
            c.execute("INSERT INTO records VALUES(?,?,?,?,0) ON CONFLICT(vehicle_id,kind,record_id) DO UPDATE SET data=excluded.data,deleted=0",(vid,kind,record_id,_json(data)))
            self._event(vid,"record.upsert",record_id,data)
        return True

    def replace_record_membership(self, vid, kind, record_id, observation_ids, coverage):
        self._require_vehicle(vid); c=self._c()
        if kind not in ("trip","charge") or not record_id: raise ValueError("invalid_format")
        if not isinstance(observation_ids,(list,tuple)): raise ValueError("invalid_format")
        ids=[str(value) for value in observation_ids]
        if any(not value or len(value)>192 or value.strip()!=value for value in ids):
            raise ValueError("invalid_format")
        if len(ids)!=len(set(ids)): raise ValueError("invalid_format")
        with c:
            old=c.execute("SELECT data FROM records WHERE vehicle_id=? AND kind=? AND record_id=? AND deleted=0",
                          (vid,kind,record_id)).fetchone()
            if not old: raise ValueError("not_found")
            membership=self._current_membership(c,vid,kind,record_id)
            revision=(int(membership["membership_revision"])+1) if membership else 1
            self._write_membership(c,vid,kind,record_id,ids,coverage,revision)
            c.execute("DELETE FROM record_observations WHERE vehicle_id=? AND kind=? AND record_id=?",
                      (vid,kind,record_id))
            for ordinal,observation_id in enumerate(ids):
                c.execute("INSERT INTO record_observations VALUES(?,?,?,?,?)",
                          (vid,kind,record_id,observation_id,ordinal))
            data=json.loads(old[0]); data["revision"]=int(data.get("revision",0))+1
            data=self._record_with_membership(c,vid,kind,record_id,data)
            c.execute("UPDATE records SET data=?,deleted=0 WHERE vehicle_id=? AND kind=? AND record_id=?",
                      (_json(data),vid,kind,record_id))
            self._event(vid,"record.upsert",record_id,data)
        return {"membership_revision":revision,"coverage":coverage,"observation_count":len(ids)}

    def membership_page(self, vid, kind, record_id, membership_revision=None, page_token=None, limit=100):
        self._require_vehicle(vid); c=self._c()
        if kind not in ("trip","charge") or not record_id: raise ValueError("invalid_format")
        if not c.execute("SELECT 1 FROM records WHERE vehicle_id=? AND kind=? AND record_id=? AND deleted=0",
                         (vid,kind,record_id)).fetchone():
            raise ValueError("not_found")
        if self._current_membership(c,vid,kind,record_id) is None:
            with c: self._backfill_memberships(c)
        current=self._current_membership(c,vid,kind,record_id)
        token_data=None
        if page_token:
            token_data=self._untoken(page_token)
            if membership_revision is None:
                membership_revision=token_data.get("membership_revision")
        if membership_revision is None: membership_revision=int(current["membership_revision"])
        if type(membership_revision) is not int or membership_revision<1:
            raise ValueError("invalid_format")
        membership=c.execute("""SELECT * FROM record_memberships
                                WHERE vehicle_id=? AND kind=? AND record_id=? AND membership_revision=?""",
                             (vid,kind,record_id,membership_revision)).fetchone()
        if not membership: raise ValueError("not_found")
        offset=0
        scope=hashlib.sha256(_json([vid,kind,record_id,membership_revision,membership["snapshot_id"]]).encode()).hexdigest()
        if page_token:
            t=token_data
            if (t.get("view")!="membership" or t.get("vehicle_id")!=vid or t.get("scope")!=scope
                    or type(t.get("offset")) is not int or t["offset"]<0
                    or t.get("kind")!=kind or t.get("record_id")!=record_id
                    or t.get("membership_revision")!=membership_revision
                    or t.get("source_id")!=self._meta("source_id")
                    or t.get("dataset_id")!=self._meta("dataset_id")):
                raise ValueError("invalid_cursor")
            offset=t["offset"]
        lim=min(max(int(limit),1),200)
        rows=self._member_rows(c, vid, kind, record_id, membership, offset, lim + 1)
        more=len(rows)>lim; rows=rows[:lim]
        token=self._token({"source_id":self._meta("source_id"),"dataset_id":self._meta("dataset_id"),
                           "vehicle_id":vid,"view":"membership","scope":scope,"kind":kind,
                           "record_id":record_id,"membership_revision":membership_revision,
                           "offset":offset+len(rows)}) if more else None
        return {"record_id":record_id,"kind":kind,"membership_revision":membership_revision,
                "coverage":membership["coverage"],"observation_count":membership["observation_count"],
                "snapshot_id":membership["snapshot_id"],"observation_ids":[row[0] for row in rows],
                "next_page_token":token,"has_more":more}

    def membership_pages(self, vid, records, limit):
        """Read fixed membership revisions in order, on one archive worker turn."""
        return [self.membership_page(vid, kind, rid, revision, None, limit)
                for kind, rid, revision in records]

    def discard_trip_groups(self, vid, ids, expected_vin=None):
        """Publish recorder-confirmed discards, preserving the underlying observations."""
        self._require_vehicle(vid, expected_vin)
        c = self._c()
        with c:
            for rid in ids:
                row = c.execute(
                    "SELECT deleted,data FROM records WHERE vehicle_id=? AND kind='trip' AND record_id=?",
                    (vid, rid)).fetchone()
                if row and (row["deleted"] or json.loads(row["data"]).get("phase") != "recording"):
                    continue
                data = _json({"record_id": rid, "kind": "trip"})
                c.execute("INSERT INTO records VALUES(?,'trip',?,?,1) "
                          "ON CONFLICT(vehicle_id,kind,record_id) DO UPDATE SET deleted=1",
                          (vid, rid, data))
                self._event(vid, "record.delete", rid, {"vehicle_id": vid, "kind": "trip"})

    def legacy_pending(self, vid, kind, ids, expected_vin=None):
        """Skip loading track shards whose raw grouping already exists or was deleted."""
        self._require_vehicle(vid, expected_vin)
        if kind not in ("trip", "charge"):
            raise ValueError("invalid_format")
        c = self._c()
        ordered = list(dict.fromkeys(ids))
        known = set()
        for start in range(0, len(ordered), 400):
            part = ordered[start:start + 400]
            scope = "vehicle_id=? AND kind=? AND record_id IN (" + ",".join("?" for _ in part) + ")"
            for table in ("records", "legacy_imports"):
                known.update(row[0] for row in c.execute(
                    f"SELECT record_id FROM {table} WHERE {scope}", (vid, kind, *part)))
        return [rid for rid in ordered if rid not in known]

    def import_legacy(self, vid, kind, record_id, points, meta, expected_vin=None):
        """Idempotently import actually retained legacy points; never promote derived charge power."""
        self._require_vehicle(vid, expected_vin)
        c=self._c()
        if kind not in ("trip","charge"): raise ValueError("invalid_format")
        with c:
            if c.execute("SELECT 1 FROM legacy_imports WHERE vehicle_id=? AND kind=? AND record_id=?",(vid,kind,record_id)).fetchone(): return 0
            # Native records already have complete new samples; do not re-import their
            # lossy card representation on every HA restart.
            if c.execute("SELECT 1 FROM records WHERE vehicle_id=? AND kind=? AND record_id=?",(vid,kind,record_id)).fetchone():
                c.execute("INSERT INTO legacy_imports VALUES(?,?,?)",(vid,kind,record_id))
                return 0
            phase="recording" if meta.get("recording") else "partial" if meta.get("partial") or meta.get("track_dropped") else "completed"
            rec={"record_id":record_id,"kind":kind,"phase":phase,"revision":1,"legacy_source":"legacy_ha_trip" if kind=="trip" else "legacy_ha_charge","boundary_hint":{"source":"HA legacy grouping","started_at_ms":int(meta["started_at"]*1000) if meta.get("started_at") else None,"ended_at_ms":int(meta["ended_at"]*1000) if meta.get("ended_at") else None}}
            c.execute("INSERT INTO records VALUES(?,?,?,?,0)",(vid,kind,record_id,_json(rec)))
            self._event(vid,"record.upsert",record_id,rec)
            count=0
            for index,p in enumerate(points or []):
                try:
                    if kind=="trip":
                        lat,lon=p[0],p[1]; signals={"legacy_latitude_wgs84":lat,"legacy_longitude_wgs84":lon}
                        if len(p)>2 and p[2] is not None: signals["legacy_speed_kmh"] = p[2]
                        if len(p)>4 and p[4] is not None: signals["legacy_soc_percent"] = p[4]
                        ts=p[3] if len(p)>3 else None; legacy={"record_id":record_id,"point_index":index,"stored_coordinate_system":"wgs84","coordinate_version":meta.get("coordinate_version")}
                    else:
                        # Old charge store has SOC samples but power_samples are computed values and are excluded.
                        ts=p[0] if len(p)>0 else None; soc=p[1] if len(p)>1 else None
                        signals={"legacy_soc_percent":soc} if soc is not None else {}
                        legacy={"record_id":record_id,"point_index":index,"source_time_semantics":"legacy HA sample time"}
                    oid=str(uuid.uuid4()); received=int(time.time()*1000)
                    timestamps={"legacy_ha_sample_time_seconds":ts} if ts is not None else {}
                    fidelity="legacy_processed" if kind=="trip" else "legacy_partial"
                    payload={"observation_id":oid,"vehicle_id":vid,"origin":"legacy_ha_trip" if kind=="trip" else "legacy_ha_charge","fidelity":fidelity,"field_schema":"leapmotor.legacy.v1","layout":"legacy_points","coordinate_system":"wgs84" if kind=="trip" else "unknown","received_at_ms":received,"source_timestamps":timestamps,"signals_raw":signals,"legacy_record":legacy}
                    c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?, ?,0)",(oid,vid,payload["origin"],fidelity,payload["field_schema"],"legacy_points",payload["coordinate_system"],received,_json(timestamps),_json(signals),_json(legacy),f"legacy:{kind}:{record_id}:{index}"))
                    c.execute("INSERT INTO record_observations VALUES(?,?,?,?,?)",(vid,kind,record_id,oid,index))
                    self._event(vid,"observation.upsert",oid,payload); count+=1
                except (IndexError,TypeError,ValueError):
                    continue
            ids=[item[0] for item in c.execute("""
                SELECT observation_id FROM record_observations
                WHERE vehicle_id=? AND kind=? AND record_id=? ORDER BY ordinal
            """,(vid,kind,record_id)).fetchall()]
            membership=self._current_membership(c,vid,kind,record_id)
            revision=(int(membership["membership_revision"])+1) if membership else 1
            self._write_membership(c,vid,kind,record_id,ids,
                                   "partial" if ids else "unavailable",revision)
            stored=c.execute("SELECT data FROM records WHERE vehicle_id=? AND kind=? AND record_id=?",
                             (vid,kind,record_id)).fetchone()
            if stored:
                current=json.loads(stored[0])
                current=self._record_with_membership(c,vid,kind,record_id,current)
                c.execute("UPDATE records SET data=? WHERE vehicle_id=? AND kind=? AND record_id=?",
                          (_json(current),vid,kind,record_id))
                self._event(vid,"record.upsert",record_id,current)
            c.execute("INSERT INTO legacy_imports VALUES(?,?,?)",(vid,kind,record_id))
        return count

    def delete_entity(self, vid, entity_type, entity_id, kind=None, allow_missing_record=False):
        self._require_vehicle(vid); c=self._c()
        with c:
            if entity_type=="observation":
                row=c.execute("SELECT observation_id FROM observations WHERE vehicle_id=? AND observation_id=? AND deleted=0",(vid,entity_id)).fetchone()
                if not row: raise ValueError("not_found")
                c.execute("UPDATE observations SET deleted=1 WHERE vehicle_id=? AND observation_id=?",(vid,entity_id)); op="observation.delete"
                affected=c.execute("""SELECT ro.kind,ro.record_id FROM record_observations ro
                                      JOIN records r USING(vehicle_id,kind,record_id)
                                      WHERE ro.vehicle_id=? AND ro.observation_id=? AND r.deleted=0""",
                                   (vid,entity_id)).fetchall()
                for member_kind,record_id in affected:
                    ids=[item[0] for item in c.execute("""
                        SELECT ro.observation_id FROM record_observations ro
                        JOIN observations o ON o.vehicle_id=ro.vehicle_id AND o.observation_id=ro.observation_id
                        WHERE o.deleted=0 AND ro.vehicle_id=? AND ro.kind=? AND ro.record_id=?
                        ORDER BY ro.ordinal,ro.observation_id
                    """,(vid,member_kind,record_id)).fetchall()]
                    current=self._current_membership(c,vid,member_kind,record_id)
                    if current:
                        next_revision=int(current["membership_revision"])+1
                        coverage=current["coverage"]
                        if not ids and coverage=="unavailable": coverage="unavailable"
                        self._write_membership(c,vid,member_kind,record_id,ids,coverage,next_revision)
                        stored=c.execute("""SELECT data FROM records
                                            WHERE vehicle_id=? AND kind=? AND record_id=?""",
                                         (vid,member_kind,record_id)).fetchone()
                        if stored:
                            data=json.loads(stored[0])
                            data["revision"]=int(data.get("revision",0))+1
                            data=self._record_with_membership(c,vid,member_kind,record_id,data)
                            c.execute("""UPDATE records SET data=?
                                         WHERE vehicle_id=? AND kind=? AND record_id=?""",
                                      (_json(data),vid,member_kind,record_id))
                            self._event(vid,"record.upsert",record_id,data)
            elif entity_type=="record":
                if kind not in ("trip", "charge"): raise ValueError("invalid_format")
                row=c.execute("SELECT deleted FROM records WHERE vehicle_id=? AND kind=? AND record_id=?",(vid,kind,entity_id)).fetchone()
                if (not row or row["deleted"]) and not allow_missing_record: raise ValueError("not_found")
                if row and row["deleted"]:
                    return  # A retried deletion was already published.
                if not row:
                    # HA may delete a legacy trip while its background import is pending.
                    # Persist the tombstone first so that importer cannot resurrect it.
                    c.execute("INSERT OR IGNORE INTO records VALUES(?,?,?,?,1)",
                              (vid,kind,entity_id,_json({"record_id":entity_id,"kind":kind})))
                c.execute("UPDATE records SET deleted=1 WHERE vehicle_id=? AND kind=? AND record_id=?",(vid,kind,entity_id)); op="record.delete"
            else: raise ValueError("invalid_format")
            self._event(vid,op,entity_id,{"vehicle_id":vid,"kind":kind} if kind else {"vehicle_id":vid})

    def add_capture_event(self, vid, event, expected_vin=None):
        self._require_vehicle(vid, expected_vin)
        if event.get("event") not in ("collector_started","collector_stopped","poll_success","poll_failed","vehicle_unavailable","archive_recovered"): raise ValueError("invalid_format")
        observation = event.get("observation_id")
        if observation not in (None, "") and (not isinstance(observation, str) or not self._c().execute(
                "SELECT 1 FROM observations WHERE vehicle_id=? AND observation_id=?", (vid, observation)).fetchone()):
            raise ValueError("vehicle_unavailable")
        eid=str(uuid.uuid4()); c=self._c(); data={k:event[k] for k in ("event","occurred_at_ms","origin","request_result","sampling_interval_seconds","observation_id","status","business_code") if k in event}
        with c:
            c.execute("INSERT INTO capture_events VALUES(?,?,?)",(eid,vid,_json(data)))
            self._event(vid,"capture_event.append",eid,data)
        return eid

    def ingest(self, vid, layout, native, timestamps, received, coordinate="unknown", sampling_interval=None,
               expected_vin=None):
        self._require_vehicle(vid, expected_vin)
        c=self._c(); allowed={str(k):v for k,v in (native or {}).items() if str(k) in _FIELDS}
        key=None
        if _has_reliable_timestamp(timestamps): key=hashlib.sha256(_json([timestamps,layout,coordinate,allowed]).encode()).hexdigest()
        else: key=None
        with c:
            if key:
                old=c.execute("SELECT observation_id FROM observations WHERE vehicle_id=? AND source_key=?",(vid,key)).fetchone()
            else: old=None
            oid=old[0] if old else str(uuid.uuid4())
            payload={"observation_id":oid,"vehicle_id":vid,"origin":"leapmotor_cloud","fidelity":"native_raw","field_schema":FIELD_SCHEMA,"layout":layout,"coordinate_system":coordinate,"received_at_ms":int(received),"source_timestamps":timestamps or {},"signals_raw":allowed,"legacy_record":None}
            if not old:
                c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?, ?,0)",(oid,vid,"leapmotor_cloud","native_raw",FIELD_SCHEMA,layout,coordinate,int(received),_json(timestamps or {}),_json(allowed),None,key))
                self._event(vid,"observation.upsert",oid,payload)
            ev={"event":"poll_success","occurred_at_ms":int(received),"origin":"leapmotor_cloud","observation_id":oid,"request_result":"success"}
            if sampling_interval is not None:
                ev["sampling_interval_seconds"] = sampling_interval
            eid=str(uuid.uuid4()); c.execute("INSERT INTO capture_events VALUES(?,?,?)",(eid,vid,_json(ev)))
            self._event(vid,"capture_event.append",eid,ev)
        return oid

    def _token(self, body):
        raw=_json(body).encode(); sig=hmac.new(bytes.fromhex(self._meta("cursor_secret")),raw,hashlib.sha256).hexdigest()
        import base64
        return base64.urlsafe_b64encode(raw+b"."+sig.encode()).decode().rstrip("=")
    def _untoken(self, token):
        import base64
        try:
            raw=base64.urlsafe_b64decode(token+"="*(-len(token)%4)); body,sig=raw.rsplit(b".",1)
            want=hmac.new(bytes.fromhex(self._meta("cursor_secret")),body,hashlib.sha256).hexdigest().encode()
            if not hmac.compare_digest(sig,want): raise ValueError
            parsed = json.loads(body)
            if not isinstance(parsed, dict): raise ValueError
            return parsed
        except Exception: raise ValueError("invalid_cursor") from None

    def pull(self, vid, cursor=None, limit=100):
        c=self._c(); self._require_vehicle(vid); head=c.execute("SELECT COALESCE(MAX(seq),0) FROM changes WHERE vehicle_id=?",(vid,)).fetchone()[0]
        if not cursor: raise ValueError("invalid_cursor")
        seq=0
        t=self._untoken(cursor)
        if (t.get("view") != "pull" or type(t.get("seq")) is not int
                or t["seq"] < 0 or not isinstance(t.get("commit_id"), str)):
            raise ValueError("invalid_cursor")
        if t.get("vehicle_id")!=vid: raise ValueError("invalid_cursor")
        if t.get("source_id")!=self._meta("source_id") or t.get("dataset_id")!=self._meta("dataset_id"): raise ValueError("reset_required")
        seq=int(t["seq"]); committed=c.execute("SELECT commit_id FROM changes WHERE vehicle_id=? AND seq=?",(vid,seq)).fetchone()
        if seq and (not committed or committed[0]!=t.get("commit_id")): raise ValueError("reset_required")
        rows=c.execute("SELECT * FROM changes WHERE vehicle_id=? AND seq>? ORDER BY seq LIMIT ?",(vid,seq,min(max(int(limit),1),200)))
        changes=[]; size=2
        for r in rows:
            item={"seq":r["seq"],"op":r["op"],"entity_id":r["entity_id"],"data":json.loads(r["data"])}
            item_size=len(_json(item).encode("utf-8"))
            if changes and size+item_size+1>500*1024: break
            if not changes and item_size>500*1024: raise ValueError("invalid_format")
            size += item_size + (1 if changes else 0)
            changes.append(item)
        end=changes[-1]["seq"] if changes else seq; commit=(c.execute("SELECT commit_id FROM changes WHERE vehicle_id=? AND seq=?",(vid,end)).fetchone() or [""])[0]
        token=self._token({"source_id":self._meta("source_id"),"dataset_id":self._meta("dataset_id"),"vehicle_id":vid,"view":"pull","seq":end,"commit_id":commit})
        return {"changes":changes,"next_cursor":token,"has_more":end<head}

    def _begin_bootstrap(self, vid):
        """Freeze one journal position. All later pages only read immutable rows."""
        self._require_vehicle(vid)
        c = self._c()
        now = int(time.time())
        sid = str(uuid.uuid4())
        with c:
            c.execute("DELETE FROM snapshots WHERE expires < ?", (now,))
            head = c.execute("SELECT COALESCE(MAX(seq),0) FROM changes WHERE vehicle_id=?", (vid,)).fetchone()[0]
            c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (sid, vid, head, now + 1800, "seek-v2"))
        return self._token({"source_id": self._meta("source_id"), "dataset_id": self._meta("dataset_id"),
                            "vehicle_id": vid, "view": "bootstrap", "snapshot_id": sid, "after": 0, "offset": 0})

    def bootstrap(self, vid, page_token=None, limit=100):
        c = self._c()
        self._require_vehicle(vid)
        token = self._untoken(page_token or self._begin_bootstrap(vid))
        if (token.get("vehicle_id") != vid or token.get("view") != "bootstrap"
                or not isinstance(token.get("snapshot_id"), str)):
            raise ValueError("invalid_cursor")
        if token.get("source_id") != self._meta("source_id") or token.get("dataset_id") != self._meta("dataset_id"):
            raise ValueError("reset_required")
        sid = token["snapshot_id"]
        snap = c.execute("SELECT * FROM snapshots WHERE snapshot_id=? AND vehicle_id=?", (sid, vid)).fetchone()
        if not snap or snap["expires"] < int(time.time()):
            raise ValueError("snapshot_expired")
        head = snap["head_seq"]
        legacy = snap["items"] == "[]"
        key = "offset" if legacy else "after"
        after = token.get(key)
        if type(after) is not int or not 0 <= after <= head:
            raise ValueError("invalid_cursor")
        convertible = snap["items"] == "seek-v2"
        if convertible and (type(token.get("offset")) is not int or not 0 <= token["offset"] <= after):
            raise ValueError("invalid_cursor")
        lim = min(max(int(limit), 1), 200)
        if legacy:
            # A client may be partway through a materialized v0.4.0 snapshot.
            rows = c.execute("""
                SELECT ch.* FROM snapshot_items si JOIN changes ch
                  ON ch.vehicle_id=? AND ch.seq=si.seq
                WHERE si.snapshot_id=? AND si.ordinal>=? ORDER BY si.ordinal LIMIT ?
            """, (vid, sid, after, lim + 1))
        else:
            rows = c.execute("SELECT ch.* " + self._FROZEN_ROWS + " LIMIT ?", (vid, after, head, head, lim + 1))
        page, size, more = [], 2, False
        for row in rows:
            if len(page) == lim:
                more = True
                break
            entity_type = row["op"].partition(".")[0]
            data = json.loads(row["data"])
            if entity_type == "capture_event":
                data = {**data, "event_id": row["entity_id"], "vehicle_id": vid}
            item = {"entity_type": entity_type, "data": data}
            item_size = len(_json(item).encode("utf-8")) + 1
            if page and size + item_size > 500 * 1024:
                more = True
                break
            if item_size > 500 * 1024:
                raise ValueError("invalid_format")
            page.append(item)
            size += item_size
            after = after + 1 if legacy else row["seq"]
        if convertible:
            # Pages are serialized on the history worker. Close drains that
            # worker before consulting this bounded, most-recent-first list.
            self._unfinished.pop(sid, None)
            if more:
                self._unfinished[sid] = None
                if len(self._unfinished) > self._ROLLBACK_SESSIONS:
                    self._unfinished.pop(next(iter(self._unfinished)))
                token["offset"] += len(page)
        if more:
            next_page = self._token({**token, key: after})
            cursor = None
        else:
            commit = c.execute("SELECT commit_id FROM changes WHERE vehicle_id=? AND seq=?", (vid, head)).fetchone()
            if head and not commit:
                raise ValueError("reset_required")
            next_page = None
            cursor = self._token({"source_id": token["source_id"], "dataset_id": token["dataset_id"],
                                  "vehicle_id": vid, "view": "pull", "seq": head, "commit_id": commit[0] if head else ""})
        return {"items": page, "next_page_token": next_page, "has_more": more, "cursor": cursor}

    def charge_positions(self, vid, vin, windows, decode):
        """Resolve old charge fixes by exact record membership, never a nearby drive."""
        self._require_vehicle(vid, vin)
        c = self._c()
        positions = {}
        for rid, (start, end) in windows.items():
            # A stop or plug-change observation can belong to both records.
            # Read in recorder order, stopping at the first valid in-session fix.
            rows = c.execute("""
                SELECT o.signals_raw, o.source_timestamps, o.received_at_ms, o.coordinate_system, o.layout
                FROM records r
                JOIN record_observations m USING (vehicle_id, kind, record_id)
                JOIN observations o ON o.vehicle_id=m.vehicle_id AND o.observation_id=m.observation_id
                WHERE r.vehicle_id=? AND r.kind='charge' AND r.record_id=? AND r.deleted=0
                  AND o.deleted=0 AND o.origin='leapmotor_cloud' AND o.coordinate_system IN ('gcj02','wgs84')
                ORDER BY m.ordinal
            """, (vid, rid))
            for sample in rows:
                try:
                    point = decode(sample, vin)
                except (TypeError, ValueError, OverflowError, AttributeError):
                    continue
                if point and start <= point["at_ms"] <= end:
                    positions[rid] = point
                    break
        return positions

    def temperature_samples(self, vid, begin, end):
        """Historical temperature only. Never expose the other signals in a sample."""
        self._require_vehicle(vid)
        rows = self._c().execute(
            "SELECT received_at_ms, signals_raw FROM observations "
            "WHERE vehicle_id=? AND deleted=0 AND received_at_ms BETWEEN ? AND ? "
            "ORDER BY received_at_ms", (vid, begin, end))
        samples = []
        for stamp, raw in rows:
            signals = json.loads(raw)
            for name in ("1182", "minSingleTemp", "minBatteryTemp"):
                value = signals.get(name)
                if type(value) not in (int, float, str):
                    continue
                try:
                    temperature = float(value)
                except (ValueError, OverflowError):
                    continue
                if -60 <= temperature <= 100:
                    samples.append([stamp, temperature])
                    break
        return samples

    def observations(self, vid, after=None, limit=100, record_id=None, kind=None):
        self._require_vehicle(vid); offset=0
        scope=hashlib.sha256(_json([record_id,kind]).encode()).hexdigest()
        if after:
            t=self._untoken(after)
            if t.get("vehicle_id")!=vid or t.get("view")!="observations": raise ValueError("invalid_cursor")
            if t.get("source_id")!=self._meta("source_id") or t.get("dataset_id")!=self._meta("dataset_id"): raise ValueError("reset_required")
            if t.get("scope")!=scope: raise ValueError("invalid_cursor")
            offset=int(t["offset"])
        c=self._c(); args=[vid]; where="o.vehicle_id=? AND o.deleted=0"
        join=""
        if record_id:
            if kind not in ("trip","charge"): raise ValueError("invalid_format")
            if not c.execute("SELECT 1 FROM records WHERE vehicle_id=? AND kind=? AND record_id=? AND deleted=0",(vid,kind,record_id)).fetchone(): raise ValueError("not_found")
            join=" JOIN record_observations ro ON ro.vehicle_id=o.vehicle_id AND ro.observation_id=o.observation_id"
            where+=" AND ro.record_id=? AND ro.kind=?"; args.extend([record_id,kind])
        rows=c.execute(f"SELECT o.* FROM observations o{join} WHERE {where} ORDER BY o.received_at_ms,o.observation_id LIMIT ? OFFSET ?",(*args,min(max(int(limit),1),200)+1,offset)).fetchall()
        lim=min(max(int(limit),1),200); more=len(rows)>lim; rows=rows[:lim]
        points=[{"observation_id":r["observation_id"],"vehicle_id":vid,"origin":r["origin"],"fidelity":r["fidelity"],"field_schema":r["field_schema"],"layout":r["layout"],"coordinate_system":r["coordinate_system"],"received_at_ms":r["received_at_ms"],"source_timestamps":json.loads(r["source_timestamps"]),"signals_raw":json.loads(r["signals_raw"]),"legacy_record":json.loads(r["legacy_record"]) if r["legacy_record"] else None} for r in rows]
        points_page, size = [], 2
        for point in points:
            item_size = len(_json(point).encode("utf-8"))
            if points_page and size + 1 + item_size > 500 * 1024:
                break
            if not points_page and item_size > 500 * 1024:
                raise ValueError("invalid_format")
            size += item_size + bool(points_page)
            points_page.append(point)
        more=more or len(points_page)<len(points)
        nxt=self._token({"source_id":self._meta("source_id"),"dataset_id":self._meta("dataset_id"),"vehicle_id":vid,"view":"observations","scope":scope,"offset":offset+len(points_page)}) if more else None
        return {"points":points_page,"next_page_token":nxt,"has_more":more}

    def records_page(self, vid, after=None, limit=100, kind=None):
        self._require_vehicle(vid); offset=0
        scope=hashlib.sha256(_json(kind).encode()).hexdigest()
        if after:
            t=self._untoken(after)
            if t.get("vehicle_id")!=vid or t.get("view")!="records": raise ValueError("invalid_cursor")
            if t.get("source_id")!=self._meta("source_id") or t.get("dataset_id")!=self._meta("dataset_id"): raise ValueError("reset_required")
            if t.get("scope")!=scope: raise ValueError("invalid_cursor")
            offset=int(t["offset"])
        c=self._c(); args=[vid]; where="vehicle_id=? AND deleted=0"
        if kind:
            if kind not in ("trip","charge"): raise ValueError("invalid_format")
            where+=" AND kind=?"; args.append(kind)
        lim=min(max(int(limit),1),200); rows=c.execute(f"SELECT data FROM records WHERE {where} ORDER BY kind,record_id LIMIT ? OFFSET ?",(*args,lim+1,offset)).fetchall(); more=len(rows)>lim; rows=rows[:lim]
        return {"records":[json.loads(r[0]) for r in rows],"next_page_token":self._token({"source_id":self._meta("source_id"),"dataset_id":self._meta("dataset_id"),"vehicle_id":vid,"view":"records","scope":scope,"offset":offset+len(rows)}) if more else None,"has_more":more}

