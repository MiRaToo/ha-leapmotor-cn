"""Small durable, fail-closed submission journal, separate from telemetry storage."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

from .app_models import AppError, now_ms, require


def fingerprint(command):
    try:
        raw = json.dumps(command, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        require(len(raw) < 32_000)
        return hashlib.sha256(raw.encode()).hexdigest()
    except (ValueError, TypeError, RecursionError):
        raise AppError("invalid_format") from None


class Journal:
    """Every transaction opens and closes its own connection on an executor thread."""

    def __init__(self, path: Path, *, connect=None):
        self.path = path
        self.connect = connect

    def _connect(self):
        if self.connect is not None:
            return self.connect(self.path)
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def ensure_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS commands (
            request_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, vehicle_ref TEXT NOT NULL,
            digest TEXT NOT NULL, kind TEXT NOT NULL, created_ms INTEGER NOT NULL,
            stage TEXT NOT NULL, receipt TEXT, updated_ms INTEGER NOT NULL
        )""")

    def _run(self, sql, args):
        try:
            with closing(self._connect()) as db, db:
                self.ensure_schema(db)
                cur = db.execute(sql, args)
                return cur.fetchone() if cur.description else cur.rowcount
        except Exception:
            raise AppError("unavailable") from None

    def find(self, binding, request_id, digest=None):
        row = self._run("SELECT * FROM commands WHERE request_id=?", (request_id,))
        if row is not None:
            require(row["device_id"] == binding.device_id and row["vehicle_ref"] == binding.vehicle_ref,
                    "conflict" if digest else "forbidden")
            require(digest is None or row["digest"] == digest, "conflict")
        return row

    def reserve(self, binding, request_id, digest, kind):
        # A second process, a crash or an interrupted delivery must never cause a retry.
        inserted = self._run("""INSERT INTO commands
            (request_id, device_id, vehicle_ref, digest, kind, created_ms, stage, updated_ms)
            VALUES (?,?,?,?,?,?,'checking',?) ON CONFLICT(request_id) DO NOTHING""",
            (request_id, binding.device_id, binding.vehicle_ref, digest, kind, now_ms(), now_ms()))
        if not inserted:
            self.find(binding, request_id, digest)
            raise AppError("delivery_unknown")

    def update(self, request_id, stage, receipt=None):
        changed = self._run("""UPDATE commands SET stage=?, receipt=coalesce(?,receipt), updated_ms=?
            WHERE request_id=? AND stage NOT IN ('confirmed','failed')""",
            (stage, receipt, now_ms(), request_id))
        require(changed == 1, "unavailable")

    def finish_receipt(self, binding, request_id, receipt, stage):
        """Only resolve an accepted delivery. Concurrent readers must agree after a restart too."""
        require(stage in ("confirmed", "failed"), "unavailable")
        changed = self._run("""UPDATE commands SET stage=?, updated_ms=?
            WHERE request_id=? AND device_id=? AND vehicle_ref=? AND receipt=? AND stage='accepted'""",
            (stage, now_ms(), request_id, binding.device_id, binding.vehicle_ref, receipt))
        if changed == 1:
            return stage
        row = self.find(binding, request_id)
        require(row is not None and row["receipt"] == receipt and
                row["stage"] in ("confirmed", "failed"), "unavailable")
        if row["stage"] != stage:
            logging.getLogger(__name__).warning("Conflicting receipt results. Retaining the recorded outcome.")
        return row["stage"]
