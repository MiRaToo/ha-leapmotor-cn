"""Scoped record and archive operations for paired phones."""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time

from .app_models import AppError, Binding, fields, num, require
from .charging import archived_charge_position, charge_position

HISTORY_READ_OPERATIONS = (
    "v1/info", "v1/vehicles", "v1/bootstrap", "v1/pull", "v2/membership", "v2/memberships",
    "trips/list", "trips/track", "charging/history", "charging/records/v1",
    "energy/daily", "energy/lastweek", "temperature",
)
HISTORY_OPERATIONS = (*HISTORY_READ_OPERATIONS, "trips/end")

ARCHIVE_PAGE_LIMIT = 1000
MEMBERSHIP_BATCH_SIZE = 32
_PAGE_BYTES = 960 * 1024
_SAFE_SIGNALS = frozenset({
    "minSingleTemp", "minBatteryTemp", "1182", "100003", "1204", "1318", "1319", "1010", "1944", "1258", "1149", "1197", "47",
    "1177", "1178", "bcmKeyPositionOn3", "sts", "collectTime", "collectTimeMs", "signalMap.sts",
    "soc", "totalMileage", "speed", "gearStatus", "batteryVoltage", "batteryCurrent",
    "chargeState", "vehicleState", "plugStatus", "dcInputFastCharge", "acInputSlowCharge", "socPrecise",
    "legacy_speed_kmh", "legacy_soc_percent",
})
_LOCATION_SIGNALS = frozenset({
    "2", "3", "3724", "3725", "2190", "2191", "longitude", "latitude",
    "legacy_latitude_wgs84", "legacy_longitude_wgs84",
})
_TIME_KEYS = {prefix + key for prefix in ("", "signalMap.", "source.", "data.")
              for key in ("collectTime", "collectTimeMs", "sts")} | {"legacy_ha_sample_time_seconds"}
_SAFE_OBSERVATION = {"vehicle_id", "observation_id", "origin", "fidelity", "field_schema", "layout",
                     "received_at_ms"}
_SAFE_RECORD = {"vehicle_id", "record_id", "kind", "phase", "revision", "membership_revision",
                "membership_coverage", "observation_count", "legacy_source"}
_SAFE_EVENT = {"vehicle_id", "event_id", "event", "observation_id", "occurred_at_ms",
               "origin", "sampling_interval_seconds"}
_SAFE_TRIP = {
    "id", "started_at", "ended_at", "duration_min", "start_soc", "end_soc", "start_odo", "end_odo",
    "distance_km", "distance_source", "energy_kwh", "efficiency", "avg_speed_kmh", "reconstructed",
    "frozen", "approx_time", "gap_seconds", "point_count", "manually_ended", "track_dropped",
    "start_range_km", "end_range_km", "start_range_basis", "end_range_basis",
}
_PUBLIC_ERRORS = {"vehicle_unavailable", "invalid_cursor", "reset_required", "snapshot_expired",
                  "invalid_format", "not_found"}
_CHARGE_KEYS = frozenset({
    "id", "started_at", "ended_at", "last_at", "soc_start", "soc_end", "partial", "kwh",
    "grid_kwh", "cost", "active", "charge_type", "energy_basis", "official_energy_kwh",
    "peak_kw", "average_kw",
})
_INDEX_KEYS = {"record_id", "row_revision", "change_seq", "phase", "time_basis", "started_at_ms",
               "ended_at_ms", "charge_type", "peak_kw", "average_kw", "soc_start", "soc_end", "observed_at_ms"}
_DAY_KEYS = {"day", "start_ts", "end_ts", "km", "km_src", "km_status", "kwh", "kwh_src", "kwh_status",
             "eff", "drv", "ac", "oth"}


def _int(value, maximum, minimum=1):
    require(type(value) is int and minimum <= value <= maximum)
    return value


def _text(value, maximum=128):
    require(isinstance(value, str) and 0 < len(value) <= maximum)
    return value


def _page(p):
    return _text(p["page_token"], 8192) if "page_token" in p else None


def _scalar(value):
    """Preserve telemetry types without exporting arbitrary nested legacy data."""
    return (value is None or type(value) is bool or
            type(value) in (int, float) and num(value) is not None or
            isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:+ /-]{1,192}", value))


def _select(obj, allowed):
    return {k: v for k, v in obj.items() if k in allowed and _scalar(v)} if isinstance(obj, dict) else {}


def _telemetry(obj, allowed):
    """A nominally numeric raw field may contain arbitrary strings or nested objects."""
    return {key: value for key, value in _select(obj, allowed).items()
            if not isinstance(value, str) or num(value) is not None
            or (key in _TIME_KEYS and re.fullmatch(r"[0-9TtZz:.+ /-]{1,40}", value))
            or value.lower() in ("true", "false")
            or (key == "gearStatus" and value in ("P", "R", "N", "D"))}


def _energy_source(sources):
    """Classify the original interval evidence before stripping unknown values."""
    if not isinstance(sources, list) or not sources or any(
            source not in ("soc", "power", "mixed") for source in sources):
        return None
    return sources[0] if all(source == sources[0] for source in sources) else "mixed"


def _mixed_parts(row, session):
    """Keep the integral and disjoint SOC gains only when the original bounds survive."""
    if (not session or row.get("partial") is not False or row.get("active") is not False
            or session.get("official") or session.get("id") != row.get("id")
            or session.get("started_at") != row.get("started_at")
            or session.get("ended_at") != row.get("ended_at") or row.get("ended_at") is None):
        return {}
    intervals = session.get("intervals")
    if not isinstance(intervals, list) or not intervals:
        return {}
    # Power and SOC samples share the time column. Older or thinned samples may
    # lack a boundary; never interpolate it or infer a percentage from rated kWh.
    by_time = {point[0]: soc for point, soc in zip(row["power_samples"], row["soc_samples"])}
    if len(by_time) != len(row["power_samples"]):
        return {}
    previous = num(row.get("started_at"))
    power, gain, total = 0.0, 0.0, 0.0
    has_soc = False
    for interval in intervals:
        if not isinstance(interval, (list, tuple)) or len(interval) != 4:
            return {}
        begin, end, kwh, source = interval
        begin, end, kwh = num(begin), num(end), num(kwh, 0)
        if (begin is None or end is None or kwh is None or begin != previous
                or end <= begin or kwh > 400 * ((end - begin) / 3600)):
            return {}
        if source == "power":
            power += kwh
        elif source == "soc":
            start, stop = by_time.get(begin), by_time.get(end)
            if start is None or stop is None or stop < start or (stop == start) != (kwh == 0):
                return {}
            gain += stop - start
            has_soc = True
        else:
            return {}  # Compacted intervals labelled "mixed" are inseparable.
        previous = end
        total += kwh
    if (previous != row.get("ended_at") or power <= 0 or not has_soc or gain > 100
            or round(total, 3) != row.get("kwh")):
        return {}
    return {"power_kwh": power, "soc_delta_pct": gain}


def _charge(row, originals=None):
    result = _select(row, _CHARGE_KEYS)
    basis = row.get("energy_basis")
    if basis not in ("official", "estimated"):
        result.pop("energy_basis", None)
    for key in ("soc_start", "soc_end", "kwh", "official_energy_kwh"):
        if key in result:
            result[key] = num(result[key], 0, 100 if key.startswith("soc_") else math.inf)
    soc = row.get("soc_samples") or []
    result["power_samples"], result["soc_samples"] = [], []
    for i, p in enumerate(row.get("power_samples") or []):
        if not isinstance(p, (tuple, list)) or len(p) < 2 or num(p[0]) is None:
            continue
        result["power_samples"].append([num(p[0]), num(p[1])])
        result["soc_samples"].append(num(soc[i], 0, 100) if isinstance(soc, list) and i < len(soc) else None)
    # An official total may have been distributed over underlying SOC/power
    # intervals. Their original source must never supersede that reported value.
    if result.get("official_energy_kwh") is not None or (basis == "official" and result.get("kwh") is not None):
        result["energy_source"] = "official"
    elif basis in (None, "estimated") and result.get("kwh") is not None:
        source = _energy_source(row.get("sources"))
        if source:
            result["energy_source"] = source
            if source == "mixed" and originals:
                result.update(_mixed_parts(result, originals.get(result.get("id"))))
    return result


async def _add_charge_positions(c, rows):
    """Called only after the request and current vehicle grant both allow location."""
    recorder = getattr(c, "charges", None)
    sessions = {}
    if recorder and recorder.vin == c.vin:
        for session in (*getattr(recorder, "sessions", ()), getattr(recorder, "active", None)):
            if isinstance(session, dict) and isinstance(session.get("id"), str):
                sessions[session["id"]] = session
    missing = {}
    targets = {}
    for row in rows:
        rid = row.get("id", row.get("record_id"))
        if not isinstance(rid, str) or not rid:
            continue
        if "record_id" in row:
            start, end = row.get("started_at_ms"), row.get("ended_at_ms")
        else:
            start = num(row.get("started_at"), 0, 2**43)
            end = num(row.get("ended_at") or row.get("last_at"), 0, 2**43)
            if start is None or end is None:
                continue
            start, end = round(start * 1000), round(end * 1000)
        if type(start) is not int or type(end) is not int or end < start:
            continue
        saved = sessions.get(rid, {}).get("position")
        if isinstance(saved, dict):
            point = charge_position(saved.get("lat"), saved.get("lon"), saved.get("at_ms"),
                                    saved.get("coordinate_system"))
            if point and start <= point["at_ms"] <= end:
                row["position"] = point
                continue
        missing[rid] = (start, end)
        targets[rid] = row
    archive = getattr(c, "sync_archive", None)
    vid = getattr(c, "sync_vehicle_id", "")
    if missing and archive and archive.ready and vid:
        try:
            positions = await asyncio.to_thread(archive.run, "charge_positions", vid, c.vin,
                                                missing, archived_charge_position)
        except (sqlite3.Error, RuntimeError, OSError, ValueError):
            # Optional archive data must not take down the independent charging ledger.
            return
        for rid, point in positions.items():
            targets[rid]["position"] = point


def _index_row(row):
    result = _select(row, _INDEX_KEYS)
    for key in ("soc_start", "soc_end"):
        if key in result:
            result[key] = num(result[key], 0, 100)
    stored = row.get("energy") if isinstance(row.get("energy"), dict) else {}
    energy = result["energy"] = {"kwh": num(stored.get("kwh"), 0)}
    for key, allowed in (("basis", ("official_charge_record", "battery_vehicle_estimate")),
                         ("evidence", ("reported", "estimated", "unknown")),
                         ("coverage", ("complete", "partial", "unavailable"))):
        if stored.get(key) in allowed:
            energy[key] = stored[key]
    sources = stored.get("sources")
    source = _energy_source(sources)
    energy["sources"] = ([v for v in sources if v in ("soc", "power", "mixed", "official")]
                         if isinstance(sources, list) else [])
    if (energy.get("basis") == "official_charge_record" and energy.get("evidence") == "reported"
            and energy["kwh"] is not None):
        result["energy_source"] = "official"
    elif (source and energy.get("basis") == "battery_vehicle_estimate"
          and energy.get("evidence") == "estimated" and energy.get("coverage") in ("partial", "complete")
          and energy["kwh"] is not None):
        result["energy_source"] = source
    elif energy["sources"] and all(s == "soc" for s in energy["sources"]):
        # Filtering out an unknown contributor must not turn this into pure SOC.
        energy["sources"] = []
    result["grid_energy"] = _select(row.get("grid_energy"), {"kwh", "basis", "evidence"})
    result["money"] = _select(row.get("money"), {"amount", "currency", "basis", "evidence"})
    return result


def _project_page(result, location):
    """Only export named telemetry even when a phone is allowed to read coordinates."""
    signals = _SAFE_SIGNALS | _LOCATION_SIGNALS if location else _SAFE_SIGNALS
    for item in result.get("items", result.get("changes", [])):
        row = item.get("data")
        require(isinstance(row, dict), "archive_unavailable")
        kind = item.get("entity_type") or item.get("op", "").partition(".")[0]
        if kind == "observation":
            clean = _select(row, _SAFE_OBSERVATION)
            if "signals_raw" in row:
                system = row.get("coordinate_system")
                clean.update(coordinate_system=system if location and system in ("gcj02", "wgs84") else "unknown",
                             signals_raw=_telemetry(row["signals_raw"], signals),
                             source_timestamps=_telemetry(row.get("source_timestamps"), _TIME_KEYS))
                if location and row.get("legacy_record"):
                    clean["legacy_record"] = _select(row["legacy_record"], {
                        "record_id", "point_index", "coordinate_version", "stored_coordinate_system"})
        elif kind == "record":
            clean = _select(row, _SAFE_RECORD)
            boundary = _telemetry(row.get("boundary_hint"), {"started_at_ms", "ended_at_ms"})
            if boundary:
                clean["boundary_hint"] = boundary
        else:
            require(kind == "capture_event", "archive_unavailable")
            clean = _select(row, _SAFE_EVENT)
        item["data"] = clean


async def _pages(call, method, args, token, limit):
    """Pack multiple stable archive pages into one authorized, size-bounded response."""
    key, next_key = {
        "bootstrap": ("items", "next_page_token"),
        "pull": ("changes", "next_cursor"),
        "membership_page": ("observation_ids", "next_page_token"),
    }[method]
    rows, size, result = [], 0, None
    while len(rows) < limit:
        page = await call(method, *args, token, min(limit - len(rows), 200))
        amount = len(json.dumps(page, separators=(",", ":"), ensure_ascii=False).encode())
        if size + amount > _PAGE_BYTES:
            require(result is not None, "archive_unavailable")
            break
        result = page
        rows.extend(page[key])
        size += amount
        if not page["has_more"]:
            break
        require(page[key] and page[next_key] and page[next_key] != token, "invalid_cursor")
        token = page[next_key]
    return {**result, key: rows}


async def _archive(method, c, p, location):
    archive = getattr(c, "sync_archive", None)
    vid = getattr(c, "sync_vehicle_id", "")
    require(archive and archive.ready and vid, "archive_unavailable")

    async def call(name, *args):
        return await asyncio.to_thread(archive.run, name, *args)

    info = await call("app_scope", vid, c.vin)
    identity = {k: info[k] for k in ("source_id", "dataset_id", "protocol_version")}
    if method == "v1/info":
        fields(p)
        return {**identity, "ready": info["ready"],
                "membership_contract_version": info.get("membership_contract_version"),
                "supports_omit_location": True,
                "archive_page_limit": ARCHIVE_PAGE_LIMIT, "membership_batch_size": MEMBERSHIP_BATCH_SIZE}
    if method == "v1/vehicles":
        fields(p)
        return {**identity, "vehicles": [info["vehicle"]]}
    identity["vehicle_id"] = vid
    bulk = method in ("v1/bootstrap", "v1/pull", "v2/membership")
    limit = _int(p.get("limit", 150 if method == "v2/memberships" else 100),
                 ARCHIVE_PAGE_LIMIT if bulk else 200)
    if method == "temperature":
        fields(p, ("from_ms", "to_ms"))
        begin = _int(p["from_ms"], 2**53-1, 0)
        end = _int(p["to_ms"], min(2**53-1, begin + 7 * 86400_000), begin)
        return {"vin": c.vin, "points": await call("temperature_samples", vid, begin, end)}
    if method == "charging/records/v1":
        fields(p, ("from_ms", "to_ms"), ("page_token", "limit"))
        index = getattr(c, "charge_history_index", None)
        require(index is not None and index.vin == c.vin, "not_found")
        begin = _int(p["from_ms"], 2**53-1, 0)
        end = _int(p["to_ms"], 2**53-1, begin)
        key = "\0".join((info["source_id"], info["dataset_id"], vid))
        page = index.query(key, begin, end, limit=limit, page_token=_page(p))
        require(page["requested_range"] == {"from_ms": begin, "to_ms": end}, "invalid_cursor")
        rows = [_index_row(row) for row in page["rows"]]
        if location:
            await _add_charge_positions(c, rows)
        return {**identity, **page, "vin": c.vin, "rows": rows}
    require(p.get("vehicle_id") == vid, "vehicle_unavailable")
    if method == "v1/bootstrap":
        fields(p, ("vehicle_id",), ("page_token", "limit"))
        page = await _pages(call, "bootstrap", (vid,), _page(p), limit)
    elif method == "v1/pull":
        fields(p, ("vehicle_id", "cursor"), ("limit",))
        page = await _pages(call, "pull", (vid,), _text(p["cursor"], 4096), limit)
    elif method == "v2/memberships":
        fields(p, ("vehicle_id", "records"), ("limit",))
        records = p["records"]
        require(isinstance(records, list) and 1 <= len(records) <= MEMBERSHIP_BATCH_SIZE)
        keys = []
        for rec in records:
            fields(rec, ("kind", "record_id", "membership_revision"))
            require(rec["kind"] in ("charge", "trip"))
            keys.append((rec["kind"], _text(rec["record_id"]), _int(rec["membership_revision"], 2**53-1)))
        require(len({key[:2] for key in keys}) == len(keys))
        identity["protocol_version"] = 2
        pages = await call("membership_pages", vid, keys, limit)
        result = {**identity, "pages": [{**row, **identity} for row in pages]}
        require(len(json.dumps(result, ensure_ascii=False).encode()) <= _PAGE_BYTES, "archive_unavailable")
        return result
    else:
        fields(p, ("vehicle_id", "kind", "record_id"),
               ("membership_revision", "page_token", "limit"))
        require(p["kind"] in ("charge", "trip"))
        revision = _int(p["membership_revision"], 2**53-1) if "membership_revision" in p else None
        identity["protocol_version"] = 2
        page = await _pages(call, "membership_page", (vid, p["kind"], _text(p["record_id"]), revision),
                            _page(p), limit)
    if method in ("v1/bootstrap", "v1/pull"):
        await asyncio.to_thread(_project_page, page, location)
    return {**page, **identity}


def _summary(row, location, *, soc_recorder=False):
    result = _select(row, _SAFE_TRIP | ({"start_lat", "start_lon", "end_lat", "end_lon"} if location else set()))
    for key in ("start_soc", "end_soc", "energy_kwh", "efficiency"):
        if key in result:
            result[key] = num(result[key], 0, 100 if key.endswith("_soc") else math.inf)
    for side in ("start", "end"):
        for kind in ("bev", "reev"):
            prefix = f"{side}_{kind}_"
            km = num(row.get(prefix + "km"), 0)
            basis = row.get(prefix + "basis")
            if km is not None and basis in ("live", "t03:expected", "CLTC:ev", "WLTC:ev", "CLTC:total",
                                              "WLTC:total", "CLTC:combined", "WLTC:combined", "live:combined"):
                result[prefix + "km"] = km
                result[prefix + "basis"] = basis
    start, end = result.get("start_soc"), result.get("end_soc")
    if (soc_recorder and start is not None and end is not None and start > end
            and (result.get("energy_kwh") or 0) > 0):
        result["energy_source"] = "soc"
    if not location:
        result["point_count"] = 0
    return result


def _samples(points, location):
    return [[num(value) if location or i >= 2 else None for i, value in enumerate(point[:6])]
            for point in points if isinstance(point, (list, tuple)) and len(point) >= 2]


async def _trips(method, c, p, location, history_only):
    require(method != "trips/track" or location, "forbidden")
    rec = getattr(c, "trips", None)
    require(rec and rec.vin == c.vin, "not_found")
    if method == "trips/list":
        from .trips import TripRecorder

        fields(p, optional=("days", "end", "limit"))
        days = _int(p["days"], 3650) if "days" in p else None
        end = p.get("end")
        if end is not None:
            require(type(end) in (float, int) and 0 < end < 2**35 and math.isfinite(end))
        rows = rec.list_trips(_int(p.get("limit", 200), 2000), days=days, end=end)
        active = _summary(rec.active.summary(), location) if rec.active else None
        if active:
            active["points"] = _samples(rec.active_samples(), location)
            active["point_count"] = sum(p[0] is not None and p[1] is not None for p in active["points"])
        # The built-in recorder (including the standalone subclass) has always
        # used SOC loss for both normal and reconstructed trip summaries. Do not
        # infer provenance from coincidental endpoint values on other ledgers.
        soc_recorder = getattr(rec.list_trips, "__func__", None) is TripRecorder.list_trips
        return {"vin": c.vin, "trips": [_summary(row, location, soc_recorder=soc_recorder) for row in rows],
                "active": active, "can_end_trip": not history_only and rec.can_finish_current(c.state)}
    if method == "trips/track":
        fields(p, ("trip_id",), ("max_points",))
        tid = _text(p["trip_id"])
        limit = _int(p.get("max_points", 20000), 20000)
        if rec.active and rec.active.id == tid:
            from .trips import downsample
            points = downsample(rec.active_samples(), limit)
        else:
            require(rec.get(tid), "not_found")
            points = await rec.track(tid, limit)
        if limit == 1:
            points = points[-1:]
        elif limit == 2 and len(points) > 2:
            points = [points[0], points[-1]]
        return {"vin": c.vin, "points": _samples(points, location)}
    fields(p, ("trip_id",))
    tid = _text(p["trip_id"])
    # No await between the identity comparison and state transition.
    previous = (tid, rec.trips[-1].id if rec.trips else None)
    now = time.time()
    require(rec.finish_current(tid, c.state, now), "conflict")
    if hasattr(c, "async_commit_trip_end"):
        await c.async_commit_trip_end(tid, now, previous)
    else:
        # Legacy host adapters manage their own flush order.
        if hasattr(c, "_sync_associate_live_record"):
            await c._sync_associate_live_record("trip", now, previous)
        if hasattr(c, "flush_records"):
            await c.flush_records()
        else:
            await rec.async_persist_finished(tid)
    return {"vin": c.vin, "ended": True}


async def _energy(method, c, p):
    if method == "energy/lastweek":
        fields(p, optional=("refresh",))
        force = p.get("refresh", False)
        require(type(force) is bool)
        week = await c.ensure_lastweek_ec(force=force)
        if not week:
            return {"vin": c.vin, "breakdown": None}
        return {"vin": c.vin, "week": _select(week, {"begin", "end"}),
                "breakdown": {k: num(week.get(k)) for k in ("driver", "ac", "other")}}
    fields(p, optional=("days",))
    days = _int(p.get("days", 7), 31)
    if getattr(c, "daily_energy_v1_available", lambda: False)():
        data = await c.ensure_energy_days_v1(days)
    else:
        data = await c.ensure_energy_days(days)
    result = _select(data, {"pending", "time_zone"})
    result["days"] = [_select(day, _DAY_KEYS) for day in data.get("days", [])]
    if getattr(c, "reev", False):
        plug = (getattr(c, "data", {}) or {}).get("plug_energy") or {}
        result["fuel_average"] = num((plug.get("hundredKmEC") or {}).get("oc100km"))
    return {**result, "vin": c.vin}


async def history_request(operation: str, params: dict, bindings: list[Binding]):
    """Handle only operations consumed by the paired client. Legacy WS stays unchanged."""
    require(operation in HISTORY_OPERATIONS, "unsupported")
    binding = next((b for b in bindings if b.vehicle_ref == params.get("vehicle_ref")), None)
    require(binding, "vehicle_unavailable")
    require({"mileage", "state"} <= binding.scopes, "forbidden")
    require(not binding.history_only or operation in HISTORY_READ_OPERATIONS, "forbidden")
    c = binding.coordinator
    p = {k: v for k, v in params.items() if k != "vehicle_ref"}
    omit_location = p.pop("omit_location", False)
    require(type(omit_location) is bool)
    location = not omit_location and "location" in binding.scopes
    if not operation.startswith(("v1/", "v2/")):
        require(p.pop("vin", None) == c.vin, "vehicle_unavailable")
    try:
        if operation.startswith("trips/"):
            return await _trips(operation, c, p, location, binding.history_only)
        if operation.startswith("energy/"):
            return await _energy(operation, c, p)
        if operation == "charging/history":
            fields(p, optional=("days",))
            require(getattr(c, "charges", None) and c.charges.vin == c.vin, "not_found")
            sessions = c.charges.view(_int(p.get("days", 30), 31))["sessions"]
            originals = {s["id"]: s for s in getattr(c.charges, "sessions", ())
                         if isinstance(s, dict) and isinstance(s.get("id"), str)}
            rows = [_charge(row, originals) for row in sessions]
            if location:
                await _add_charge_positions(c, rows)
            return {"vin": c.vin, "sessions": rows}
        return await _archive(operation, c, p, location)
    except ValueError as exc:
        raise AppError(str(exc) if str(exc) in _PUBLIC_ERRORS else "invalid_format") from None
