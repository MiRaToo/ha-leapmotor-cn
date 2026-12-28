"""LeapMore v1 data and permission projections. No HA or HTTP dependencies."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
import re
import time
from typing import Any
from uuid import UUID

CST = timezone(timedelta(hours=8))
DAY = 86_400_000
SCOPES = frozenset({"state", "location", "mileage", "control", "media", "bluetooth", "bluetooth_key"})
HISTORY_SCOPES = frozenset({"state", "location", "mileage"})


def valid_bluetooth_key_scopes(scopes) -> bool:
    return "bluetooth_key" not in scopes or ("control" in scopes and "bluetooth" in scopes)


def paired_scopes(scopes, *, history_only=False) -> frozenset[str]:
    """Only narrow a saved device grant, including after a partial revocation."""
    granted = frozenset(scopes) & (HISTORY_SCOPES if history_only else SCOPES)
    return granted if valid_bluetooth_key_scopes(granted) else granted - {"bluetooth_key"}


async def coalesce(inflight: dict[tuple, asyncio.Task], key: tuple, run):
    """Share only outstanding reads. Cancelling one waiter must not cancel its peers."""
    task = inflight.get(key)
    if task is None or task.done():
        task = asyncio.create_task(run())
        inflight[key] = task

        def finished(done):
            if inflight.get(key) is done:
                inflight.pop(key)
            if not done.cancelled():
                done.exception()  # All HTTP clients may have disconnected.

        task.add_done_callback(finished)
    return await asyncio.shield(task)


class AppError(Exception):
    """Public protocol errors must never contain upstream messages or user parameters."""

    def __init__(self, code: str, *, signature_field: str | None = None):
        self.code = code
        # Keep the original error for older clients and journal recovery. Only
        # this fixed classification can cross the mobile boundary.
        self.signature_field = (signature_field if code == "delivery_unknown" and
                                signature_field in ("code", "status", "result") else None)
        super().__init__(code)

    def public_error(self):
        if self.signature_field:
            return {"code": self.code, "reason": "bluetooth_signature"}
        return {"code": self.code}


@dataclass(frozen=True, slots=True)
class Binding:
    vehicle_ref: str
    device_id: str
    scopes: frozenset[str]
    coordinator: Any
    history_only: bool = False
    phone_key: str = field(default="", repr=False)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


VIEW_SECONDS = 6
VIEW_TTL = 3 * VIEW_SECONDS


class VehicleViews:
    """Per-car foreground viewers. One expiry timer, no additional polling loop."""

    def __init__(self, changed):
        self._changed = changed
        self._until: dict[tuple[str, str], float] = {}
        self._closed: dict[tuple[str, str], float] = {}
        self._timer = None

    @property
    def active(self) -> bool:
        return bool(self._until)

    def update(self, device: str, view: str, *, leave=False) -> bool:
        """Return true when this is the first active viewer."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        was_active = self.active
        key = device, view
        self._closed = {k: t for k, t in self._closed.items() if t > now}
        if leave:
            self._until.pop(key, None)
            # A slow authorization check can finish after the phone has left.
            self._closed[key] = now + 60
            if len(self._closed) > 128:
                del self._closed[next(iter(self._closed))]
        elif key not in self._closed:
            require(key in self._until or len(self._until) < 64, "unavailable")
            self._until[key] = now + VIEW_TTL
        self._schedule()
        if was_active != self.active:
            self._changed()
        return self.active and not was_active

    def _schedule(self):
        if self._timer is not None:
            self._timer.cancel()
        self._timer = (asyncio.get_running_loop().call_at(min(self._until.values()), self._expire)
                       if self._until else None)

    def _expire(self):
        now = asyncio.get_running_loop().time()
        self._until = {k: t for k, t in self._until.items() if t > now}
        self._schedule()
        if not self.active:
            self._changed()

    def close(self):
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._until.clear()
        self._closed.clear()


def require(condition: Any, code: str = "invalid_format") -> None:
    if not condition:
        raise AppError(code)


def fields(value, required=(), optional=()) -> None:
    require(isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional))


def pairing_phone_key(params: dict) -> str:
    """Accept only canonical Base64 of a DER SPKI with an uncompressed P-256 point."""
    if "phone_key" not in params:
        return ""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    value = params["phone_key"]
    require(isinstance(value, str) and len(value) == 124)
    try:
        raw = base64.b64decode(value, validate=True)
        require(len(raw) == 91 and base64.b64encode(raw).decode("ascii") == value)
        key = serialization.load_der_public_key(raw)
        require(isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1))
        require(key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) == raw)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise AppError("invalid_format") from None
    return value


def uuid(value) -> str:
    try:
        require(isinstance(value, str) and str(UUID(value)) == value.lower())
    except ValueError:
        raise AppError("invalid_format") from None
    return value.lower()


def num(value, lo=-math.inf, hi=math.inf):
    if type(value) not in (int, str, float):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isfinite(n) and lo <= n <= hi:
        return int(n) if n.is_integer() else n
    return None


def integer(value, lo, hi):
    n = num(value, lo, hi)
    return n if type(n) is int else None


def model_year(*values):
    for value in values:
        if type(value) in (str, int):
            text = str(value).strip()
            if year := re.search(r"(?<![0-9])(20[0-9]{2})(?![0-9])", text):
                return int(year[1])
            if short := re.fullmatch(r"([0-9]{2})(?:\s*款)?", text):
                return 2000 + int(short[1])
    return None


def as_flag(value, *, heater=False):
    if type(value) is bool:
        return value
    n = num(value)
    return bool(n) if n in ((0, 1, 2) if heater else (0, 1)) else None


def pick(*values):
    return next((v for v in values if v is not None), None)


def codes(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        return []
    return sorted({str(x).strip() for x in value if type(x) in (int, str)
                   and re.fullmatch(r"[0-9]{1,6}", str(x).strip())})


def local_time_ms(value) -> int:
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?", value):
        return -1
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        return int(dt.timestamp() * 1000)
    except (ValueError, OverflowError):
        return -1


def share_expiry(raw: dict) -> int:
    expires = str(pick(raw.get("expireTime"), "")).strip()
    duration = str(pick(raw.get("durationType"), "")).strip()
    if expires in ("", "0"):
        return 0 if duration in ("", "0") else -1
    if re.fullmatch("[0-9]{10}|[0-9]{13}", expires):
        return int(expires) * (1000 if len(expires) == 10 else 1) or -1
    return local_time_ms(expires)


def hvac_limits(raw: dict) -> dict:
    config = raw.get("funcConfig")
    if not isinstance(config, dict):
        return {}
    hvac = config.get("HVAC", config.get("hvac"))
    if not isinstance(hvac, dict):
        return {}
    result = {}
    for name, lo, hi in (("temperature", 16, 32), ("fan", 1, 9)):
        spec = hvac.get(name)
        if not isinstance(spec, dict):
            continue
        first, last = spec.get("min"), spec.get("max")
        if name == "temperature" and spec.get("unit") == "gear":
            mapping = spec.get("gearMapCelsius")
            if not isinstance(mapping, dict):
                continue
            a, b = mapping.get(str(first)), mapping.get(str(last))
            if not isinstance(a, list) or not a or not isinstance(b, list) or not b:
                continue
            first, last = a[0], b[-1]
        low, high = integer(first, lo, hi), integer(last, lo, hi)
        if low is not None and high is not None and low <= high:
            result[name] = {"min": low, "max": high}
    return result


# remote position, preset position, row, (heat ability, signal), (vent ability, signal)
SEATS = {
    "driver": ("driver", "left_front", 1, ("21", "2100"), ("42", "2101")),
    "copilot": ("copilot", "right_front", 1, ("21", "2118"), ("43", "2119")),
    "rearLeft": ("left_rear", "left_rear", 2, ("22", "1879"), ("67", "3727")),
    "rearRight": ("right_rear", "right_rear", 2, ("22", "1880"), ("67", "3728")),
    "thirdLeft": ("left_third", "left_third", 3, ("85", "12276"), None),
    "thirdRight": ("right_third", "right_third", 3, ("93", "12277"), None),
}
COMMANDS = {
    "lock": 110, "find": 120, "trunk": 130, "preheat": 161, "climate": 170,
    "navigation": 180, "charge": 190, "unlockChargeConnector": 192, "stopCharge": 193,
    "window": 230, "shade": 240, "seat": 301, "cabinHeat": 320, "prepare": 360,
    "prepareSchedule": 361, "sentry": 400,
}
CONTROL_CODES = set(map(str, (*COMMANDS.values(), 171, 370, 440, 480)))


def project_vehicle(binding: Binding, vehicle) -> dict:
    """Intersect the per-device grant and the latest, explicit upstream grants."""
    vin = binding.coordinator.vin
    require(vin and vin.upper() == str(vehicle.vin).strip().upper(), "vehicle_unavailable")
    require(vehicle.source in ("shared", "owner"), "forbidden")
    raw = vehicle.raw
    shared = vehicle.source == "shared"
    expiry = share_expiry(raw) if shared else 0
    require(expiry == 0 or expiry > now_ms(), "forbidden")
    scopes = binding.scopes & HISTORY_SCOPES if binding.history_only else binding.scopes
    rights = set(codes(raw.get("rightList"))) & CONTROL_CODES
    modules = codes(raw.get("moduleRights"))
    views = codes(pick(raw.get("viewPermissionList"), raw.get("carPermissionList"), raw.get("permissionList")))
    module_grants = "moduleRights" in raw
    location = "location" in scopes and (not shared or
        ("300" in modules if module_grants else "310" in views))
    mileage = "mileage" in scopes and (not shared or
        ("400" in modules if module_grants else "305" in views))
    # Vehicle.can() treats an empty list as unrestricted. Never use it for this interface.
    if "control" not in scopes or (shared and module_grants and "200" not in modules):
        rights.clear()
    if not location:
        rights.discard("180")
    if shared:
        rights.discard("400")
    kind = str(vehicle.car_type or "").strip().upper()
    abilities = pick(raw.get("abilities"), raw.get("ability"))
    vehicle_info = {
        "id": binding.vehicle_ref, "vin": vin, "source": "live",
        "nickname": str(vehicle.nick_name or "我的零跑")[:80],
        "model": str(vehicle.series_name or kind or "零跑")[:80],
        "year": model_year(raw.get("year"), raw.get("vehicleYear"), raw.get("carYear"), kind) or 0,
        "carType": kind, "shared": shared, "boundOwner": not shared, "shareExpiresAt": expiry,
        "commandRights": sorted(rights), "abilities": codes(pick(abilities, raw.get("carPer"), vehicle.abilities)),
        "abilitySource": "abilities" if abilities is not None else "legacy",
        "hvac": hvac_limits(raw), "grants": {"location": location, "mileage": mileage, "control": bool(rights)},
        "backendAccess": {"media": "media" in scopes, "bluetoothStatus": "bluetooth" in scopes,
                          **({} if binding.history_only else {"control": "control" in scopes}),
                          "historyOnly": binding.history_only},
    }
    # An empty upload or an absent availability signal is not a hardware denial.
    if location and "media" in scopes and type(raw.get("parkingPhotoSupported")) is bool:
        vehicle_info["parkingPhotoSupported"] = raw["parkingPhotoSupported"]
    if (layout := integer(raw.get("seatLayout"), 0, 5)) is not None:
        vehicle_info["seatLayout"] = layout
    coord = binding.coordinator
    preference = getattr(coord, "energy_pref", lambda: "auto")()
    if callable(getattr(coord, "set_powertrain", None)) and not binding.history_only:
        vehicle_info["powertrainPreference"] = preference
        vehicle_info["powertrainWritable"] = bool(mileage and "control" in scopes and (not shared or rights))
    if preference in ("bev", "reev"):
        vehicle_info["declaredPowertrain"] = preference
    elif re.search(r"纯电|BEV|\bEV\b", kind + " " + vehicle_info["model"], re.I):
        vehicle_info["declaredPowertrain"] = "bev"
    elif getattr(coord, "reev", False) or re.search(r"增程|REEV|EREV|HYBRID", kind + " " + vehicle_info["model"], re.I):
        vehicle_info["declaredPowertrain"] = "reev"
    return vehicle_info


def ranges(raw: dict) -> dict:
    def cycle(start):
        return tuple(num(raw.get(str(i)), 0) for i in range(start, start + 3))
    cltc, wltc = cycle(3256), cycle(3259)
    primary, secondary, mode, alt = ((cltc, wltc, "CLTC", "WLTC") if num(raw.get("3262")) == 0
                                     else (wltc, cltc, "WLTC", "CLTC"))
    fuel, ev, total = (pick(a, b) for a, b in zip(primary, secondary))
    live = num(raw.get("2188"), 0)
    from .api import range_evidence
    evidence = range_evidence(primary, secondary)
    combined = combined_mode = None
    for (a, b, _), name in ((primary, mode), (secondary, alt)):
        if a is not None and b is not None:
            combined, combined_mode = num(a + b), name
            break
    if combined is None and ev is None and live is not None and fuel is not None:
        combined = num(live + fuel)
    return {"live": live, "ev": ev, "total": total, "fuel": fuel, "combined": combined,
            "evidence": evidence, "mode": mode,
            "evCycle": mode if primary[1] is not None else alt if ev is not None else None,
            "cycles": {"total": mode if primary[2] is not None else alt if total is not None else None,
                       "combined": combined_mode}}


def cabin(raw: dict, state) -> dict:
    seats, folded, fridges = {}, {}, {}
    for name, (_, _, _, heat, vent) in SEATS.items():
        for feature, pair in (("heat", heat), ("vent", vent)):
            if pair and (level := integer(raw.get(pair[1]), 0, 3)) is not None:
                seats.setdefault(name, {})[feature] = level
    for side, key in (("rearLeft", "isLeftRearSeatFold"), ("rearRight", "isRightRearSeatFold")):
        flag = raw.get(key, getattr(state, "seat_folds", {}).get(key))
        value = as_flag(flag) if flag not in ("true", "false") else flag == "true"
        if value is not None:
            folded[side] = value
    for position, start in (("front", 10709), ("rear", 11184)):
        row = {"power": integer(raw.get(str(start)), 0, 1), "mode": integer(raw.get(str(start - 1)), 0, 1),
               "target": integer(raw.get(str(start - 2)), -6, 50)}
        if any(x is not None for x in row.values()):
            fridges[position] = row
    return {"foldedSeats": folded, "seatLevels": seats, "fridges": fridges,
            "seatHeat": seats.get("driver", {}).get("heat"), "seatVent": seats.get("driver", {}).get("vent")}


def stamp(value, now):
    n = num(value, 0)
    if n is None:
        n = local_time_ms(value)
    if n < 10_000_000_000:
        n *= 1000
    return int(n) if 1_000_000_000_000 <= n <= now + 60_000 else None


def state_times(state, now):
    """Return the original report time, validated cloud collection time and legacy fallback flag."""
    raw = state.raw
    source = state.source_timestamps
    legacy = any(k.startswith(("data.", "source.")) for k in source)
    # T03 normalization can synthesize raw.sts from collectTime. Never count it as a report.
    timestamps = ([source.get(k) for k in ("source.sts", "data.sts")] if legacy else
                  [raw.get("sts"), source.get("signalMap.sts"), source.get("sts")])
    reported = pick(*(stamp(t, now) for t in timestamps))
    updated = pick(*(stamp(source.get(k), now) for k in
                   ("collectTimeMs", "collectTime", "data.collectTimeMs", "data.collectTime",
                    "source.collectTimeMs", "source.collectTime")), stamp(state.collect_time, now), reported, 0)
    return reported, updated, legacy and not any(t is not None for t in timestamps)


@dataclass(slots=True)
class ArchiveSampleClock:
    """HA has no persistent sampling watermark. Observe successful writes only."""
    vehicle_at: int | None = None
    last_sample_at: int | None = None

    def observe(self, state, received):
        reported, collected, fallback = state_times(state, received)
        if not reported and not fallback and any(
            state.source_timestamps.get(k) is not None
            for k in ("sts", "signalMap.sts", "source.sts", "data.sts")
        ):
            return
        at = reported or collected
        if not at or not -5_000 <= received - at <= 1_800_000:
            return
        # An initial response after HA starts may already exist in the
        # archive. A repeated poll can also reuse the same observation ID.
        if self.vehicle_at is None:
            self.vehicle_at = at
        elif at > self.vehicle_at:
            self.vehicle_at = at
            self.last_sample_at = received


def recording_pause_reason(options) -> str | None:
    """Only an automatic switch-off, never transient sampling pauses or log text."""
    if isinstance(options, dict) and options.get("record") is False:
        reason = options.get("pause_reason")
        if reason in ("forbidden", "vehicle_unavailable", "logout"):
            return reason
    return None


def recording_status(coord) -> dict:
    """Only the paired vehicle's sampling facts. No exception, log or account text."""
    options = getattr(coord, "options", None)
    enabled = (options.get("record") if isinstance(options, dict) and "record" in options
               else getattr(coord, "app_recording_enabled", None))
    collecting = getattr(coord, "app_collecting", None)
    archive = getattr(getattr(coord, "sync_archive", None), "ready", None)
    if archive is True and not getattr(coord, "sync_vehicle_id", True):
        archive = False
    sampling = getattr(coord, "sampling", None)
    if isinstance(sampling, dict):
        last = sampling.get("last_at")
        gaps = sampling.get("gaps", 0)
        if sampling.get("paused") is True:
            collecting = False
    else:
        last = getattr(getattr(coord, "app_sample_clock", None), "last_sample_at", None)
        gaps = None
    problems = [getattr(coord, key, None) for key in ("session_problem", "car_state_problem", "record_problem")]
    cooling_down = any(type(deadline) in (int, float) and deadline > time.time()
                       for deadline in (getattr(coord, "_rate_limited_until", None),
                                        getattr(coord, "_waf_blocked_until", None)))
    if "upstream_auth" in problems:
        problem = "upstream_auth"
    elif "waf_blocked" in problems or "rate_limited" in problems or cooling_down:
        problem = "rate_limited"
    elif archive is False or "archive_unavailable" in problems:
        problem = "archive_unavailable"
    elif any(problems):
        problem = "unavailable"
    else:
        problem = None
    if problem or enabled is False:
        collecting = False
    return {
        "enabled": enabled if type(enabled) is bool else None,
        **({"pauseReason": reason} if (reason := recording_pause_reason(options)) else {}),
        "collecting": collecting if type(collecting) is bool else None,
        "archiveReady": archive if type(archive) is bool else None,
        "lastSampleAt": last if type(last) is int and 1_000_000_000_000 <= last <= now_ms() + 60_000 else None,
        "gapCount": gaps if type(gaps) is int and 0 <= gaps < 2**53 else None,
        "problem": problem,
    }


def project_state(binding: Binding, vehicle: dict) -> dict:
    """Map the observed vehicle frame. No HA optimistic overrides or inferred timestamps."""
    coord = binding.coordinator
    state = coord.state
    require(state is not None and state.raw and state.resp_code in (0, 200, None), "unavailable")
    raw = state.raw
    for vin in (state.vin, state.source_vin, raw.get("vin")):
        require(not vin or str(vin).strip().upper() == vehicle["vin"].upper(), "vehicle_unavailable")
    now = now_ms()
    reported, updated, recording_fallback = state_times(state, now)
    offline = bool(getattr(coord, "car_state_problem", None)) or not getattr(coord, "last_update_success", True)
    # A poll can collect the exact same parked-car frame for hours.
    freshness = ("unknown" if not updated else "offline" if offline else
                 "stale" if now - min(reported or updated, updated) > 30 * 60_000 else "fresh")
    def n(key):
        return num(raw.get(key))
    def flag(key, heater=False):
        return as_flag(raw.get(key), heater=heater)
    def valid(key, lo, hi):
        return num(raw.get(key), lo, hi)
    window_percent, window_flags = [], []
    for i, key in enumerate(("644", "865", "645", "866")):
        switch = raw.get(str(1693 + i))
        value = num(switch, 0)
        opened = switch if isinstance(switch, bool) else value > 0 if value is not None else None
        percent = valid(key, 0, 100)
        if percent is not None and opened is not None and (percent > 0) != opened:
            percent = None
        window_percent.append(percent)
        window_flags.append(opened if opened is not None or percent is None else percent > 0)
    shade = valid("1724", 0, 100)
    left, right = flag("49", True), flag("50", True)
    gear, speed = n("1010"), num(raw.get("1319"), 0)
    driving = gear in (1, 3) or (speed is not None and speed > 0)
    stationary = gear in (0, 2)
    parked = not driving and (stationary or speed == 0)
    plug, dc, locked, status = flag("47"), flag("1197"), flag("94"), n("1149")
    connected = plug or dc or locked or status in (1, 2, 3, 4, 6)
    voltage, current = n("1177"), n("1178")
    power = (num(abs(voltage * current) / 1000, 0, 400) or None
             if voltage is not None and voltage > 0 and current is not None else None)
    if all(x is None for x in (plug, dc, locked, status)):
        charging = "unknown"
    elif not driving and (status == 1 or parked and status is None and connected and power):
        charging = "charging"
    elif not driving and connected:
        charging = "done" if status == 2 else "plugged"
    else:
        charging = "unplugged"
    reads = ranges(raw)
    # Match the phone's raw range selection. Display-level powertrain preferences are applied later.
    declared = vehicle.get("powertrainPreference")
    reev = declared == "reev" if declared in ("bev", "reev") else bool(reads["evidence"])
    order = ("total", "combined", "ev", "live") if reev else ("live", "ev", "total")
    from .api import coordinate_pair, is_c10
    electric_c10 = not reev and is_c10(vehicle.get("carType"), vehicle.get("model"))
    km = next((reads[key] for key in order if reads[key] is not None and
               (not electric_c10 or reads[key] < 1000)), None)
    location = vehicle["grants"]["location"]
    lat, lon = coordinate_pair(raw) if location else (None, None)
    return {
        "vehicleId": binding.vehicle_ref, "updatedAt": updated, "reportedAt": reported,
        "receivedAt": getattr(coord, "app_received_at", None), "freshness": freshness,
        "locationAllowed": location, "mileageAllowed": vehicle["grants"]["mileage"],
        "controlAllowed": vehicle["grants"]["control"],
        **({"recordingFallbackAt": updated} if recording_fallback and updated else {}),
        "soc": pick(valid("100003", 0, 100), valid("1204", 0, 100)),
        "rangeKm": km, "rangeReadings": reads,
        "fuelPercent": n("3235"), "fuelRangeKm": reads["fuel"],
        "locked": flag("1298"), "sentry": flag("3636"), "trunkOpen": flag("1281"),
        "doorOpen": [flag(key) for key in ("1277", "1278", "1279", "1280")],
        "windshieldDefrost": flag("1945"),
        "windowOpen": True if True in window_flags else False if None not in window_flags else None,
        "windowPercent": window_percent, "sunshadeOpen": shade > 0 if shade is not None else None,
        "sunshadePercent": shade, "insideTempC": n("1349"), "outsideTempC": None,
        "tirePressureKpa": [n(k) for k in ("2646", "2653", "2660", "2667")],
        "charging": charging, "chargingPowerKw": power if charging == "charging" else None,
        "chargeType": "dc" if dc else "ac" if plug else None, "chargeStatusCode": status,
        "chargeConnectorLocked": locked, "remainingChargeMinutes": n("1200"), "healthCharging": flag("48"),
        "batteryMinTempC": n("1182"), "batteryHeating": flag("1186"), "climateOn": flag("1938"),
        "climateTempC": pick(valid("2183", 16, 32), valid("2184", 16, 32)), "climateFan": n("1941"),
        "climateMode": {1: "cool", 3: "heat", 4: "vent"}.get(n("3713")), **cabin(raw, state),
        "steeringHeat": flag("1816", True),
        "mirrorHeat": True if left or right else False if left is False and right is False else None,
        "stationaryGear": stationary, "gear": gear, "ready": flag("1258"),
        "isDriving": driving if driving or parked else None, "parked": parked, "speedKmh": speed,
        "odometer": n("1318") if vehicle["grants"]["mileage"] else None,
        "latitude": lat, "longitude": lon,
        "coordinateSystem": state.coordinate_system if location else None,
    }


def require_vin(obj, vin):
    if isinstance(obj, dict):
        for key in ("vin", "carVin", "carvin", "carVIN", "car_vin"):
            require(not obj.get(key) or str(obj[key]).strip().upper() == vin.upper(), "vehicle_unavailable")


def check_vehicle_list_transport(response):
    """Identify transport failures on the grants lookup, without returning cloud details."""
    from .api import is_auth_error, is_rate_limited

    if not isinstance(response, dict):
        return
    status = response.get("_status")
    code = response.get("code", response.get("result"))
    # Preserve auth failure, revocation and cooldown handling in cloud_data().
    if status in (401, 403, 429) or code in (40, 403) or is_auth_error(response) or is_rate_limited(response):
        return
    if (type(status) is int and (status == 408 or 500 <= status < 600)
            or type(code) is int and code == -1 and status is None):
        raise AppError("upstream_unavailable")


def cloud_data(response, vin, *, allow_empty=False, control=False, verify=False):
    """Accept only an explicit business success, never a malformed HTTP success."""
    from .api import is_auth_error, is_rate_limited, is_signature_error

    failure = "delivery_unknown" if control else "unavailable"
    require(isinstance(response, dict), failure)
    code = response.get("code", response.get("result"))
    if (control or verify) and type(code) is int and code in (4, 49, 70):
        raise AppError({4: "pin_rejected", 49: "pin_unset", 70: "pin_locked"}[code])
    if is_auth_error(response) or response.get("_status") == 401 or (verify and code == 3):
        raise AppError("upstream_auth")
    if is_rate_limited(response) or response.get("_status") == 429:
        raise AppError("rate_limited")
    if type(code) is int and code in (40, 403) or response.get("_status") == 403:
        raise AppError("forbidden")
    status = response.get("_status", 200)
    require("_raw" not in response and type(status) is int and 200 <= status <= 299, failure)
    if is_signature_error(response):
        raise AppError("unavailable")
    require_vin(response, vin)
    require_vin(response.get("data"), vin)
    if allow_empty and type(code) is int and code == 100:
        return {}
    if control or verify:
        # A successful HTTP status or explicit negative payload is not
        # sufficient PIN verification or control acceptance.
        require(code != 200 and response.get("result") is not False, "unavailable")
        if response.get("data") is False:
            raise AppError("pin_rejected" if verify else "unavailable")
    values = [response[key] for key in ("code", "result") if key in response]
    require(values and all(type(x) is int and x in (0, 200) for x in values),
            failure if type(code) is not int or code < 0 or code >= 500 or code in (0, 200) else "unavailable")
    data = response.get("data")
    if verify:
        require(not (isinstance(data, dict) and
                any(data.get(k) is False for k in ("verified", "success", "result"))), "pin_rejected")
    return data
