"""Minimal, bounded per-pairing diagnostics. Never retain request or response bodies."""
from __future__ import annotations

from collections import OrderedDict
import time

from .app_actions import can
from .app_journal import fingerprint
from .app_models import now_ms, recording_status, state_times

# Only these names may leave the backend. No free text, handles or identifiers.
_OPERATIONS = {
    "state": ("state", 2), "control/submit": ("submit", 2), "control/status": ("receipt", 2),
    "bluetooth/status": ("eligibility", 2), "bluetooth/authorize": ("approval", 3),
    "bluetooth/complete": ("delivery", 3),
}
_RESULTS = frozenset({
    "ok", "cancelled", "invalid_format", "forbidden", "expired", "conflict", "rate_limited",
    "unauthorized", "upstream_auth", "vehicle_unavailable", "upstream_unavailable", "unavailable",
    "archive_unavailable", "unsupported", "delivery_unknown", "bluetooth_signature", "bluetooth_address", "bluetooth_not_sent", "pairing_scope_required",
    "phone_binding_required", "account_unavailable", "phone_already_bound", "device_binding_unverified",
    "stale_state", "pin_rejected", "pin_unset", "pin_locked", "timeout",
})
_STAGES = frozenset({"access", "profile", "service", "configuration", "issue", "envelope", "response"})
_TTL_MS = 24 * 3600_000


def safe_result(code):
    return code if type(code) is str and code in _RESULTS else "unavailable"


def _identity(b, token):
    # A changed grant, re-pair, vehicle switch or different handset gets an empty history.
    return fingerprint([token, b.device_id, b.vehicle_ref, b.coordinator.vin, sorted(b.scopes),
                        b.history_only, b.phone_key])


class Attempt:
    def __init__(self, kind, purpose):
        self.started = time.monotonic_ns()
        self.row = {"at": now_ms(), "kind": kind, "steps": []}
        if kind in ("approval", "delivery") and type(purpose) is str and purpose in ("enroll", "continue"):
            self.row["purpose"] = purpose
        self.stage = "access"

    def elapsed(self):
        return min(3_600_000, max(0, (time.monotonic_ns() - self.started) // 1_000_000))

    def enter(self, stage):
        if stage in _STAGES and stage != self.stage and len(self.row["steps"]) < 8:
            self.row["steps"].append({"stage": self.stage, "ms": self.elapsed()})
            self.stage = stage


class RecentRequests:
    """Event-loop only. At most 128 device/vehicle grants with a fixed number per operation."""
    def __init__(self):
        self._rows = OrderedDict()

    def start(self, operation, binding, token, params):
        descriptor = ("history", 3) if operation.startswith("history/") else _OPERATIONS.get(operation)
        if descriptor is None:
            return None
        kind, limit = descriptor
        attempt = Attempt(kind, params.get("purpose"))
        attempt.key = _identity(binding, token)
        attempt.limit = limit
        return attempt

    def finish(self, attempt, code):
        row = {**attempt.row, "ms": attempt.elapsed(), "stage": attempt.stage, "result": safe_result(code)}
        key = attempt.key
        rows = self._rows.pop(key, {})
        rows[row["kind"]] = [row, *rows.get(row["kind"], [])][:attempt.limit]
        self._rows[key] = rows
        if len(self._rows) > 128:
            self._rows.popitem(last=False)

    def read(self, b, token):
        now = now_ms()
        rows = self._rows.get(_identity(b, token), {})
        return sorted((row for group in rows.values() for row in group
                       if 0 <= now - row["at"] <= _TTL_MS and (not b.history_only or row["kind"] == "history")),
                      key=lambda r: r["at"], reverse=True)


def _interval(c):
    timer = getattr(c, "update_interval", None)
    if timer is not None and callable(getattr(timer, "total_seconds", None)):
        seconds = timer.total_seconds()
    elif getattr(c, "polling", False) and callable(getattr(c, "interval", None)):
        seconds = c.interval()
    else:
        return None
    return int(seconds) if type(seconds) in (int, float) and 1 <= seconds <= 86400 else None


def _timestamp(value, now):
    return value if type(value) is int and 1_000_000_000_000 <= value <= now + 60_000 else None


def summary(b, vehicle, code, recent):
    """Snapshot only the current device's authorized projected facts. No new telemetry or BLE calls."""
    now = now_ms()
    data = {"version": 1, "at": now, "historyOnly": b.history_only, "check": safe_result(code), "recent": recent}
    if vehicle is None:
        return data
    c = b.coordinator
    if "mileage" in b.scopes and vehicle["grants"]["mileage"]:
        data["recording"] = recording_status(c)
    if b.history_only:
        return data
    state = getattr(c, "state", None)
    reported = state_times(state, now)[0] if state is not None else None
    data["polling"] = {
        "viewActive": getattr(getattr(c, "app_views", None), "active", False) is True,
        "intervalSeconds": _interval(c), "inFlight": getattr(c, "app_frame_in_flight", False) is True,
        "receivedAt": _timestamp(getattr(c, "app_received_at", None), now),
        "reportedAt": _timestamp(reported, now),
        "problem": safe_result(getattr(c, "session_problem", None) or getattr(c, "car_state_problem", None) or "ok"),
    }
    if "bluetooth" in b.scopes:
        data["bluetooth"] = {
            "controlGranted": "control" in b.scopes,
            "keyGranted": "bluetooth_key" in b.scopes,
            "installationRegistered": bool(b.phone_key),
            "doorAllowed": can(vehicle, 110),
        }
    return data
