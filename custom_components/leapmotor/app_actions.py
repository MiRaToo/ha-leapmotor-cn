"""Allowlisted LeapMore actions. Wire command ids and vehicle states are server-owned."""
from __future__ import annotations

import math

from .app_models import COMMANDS, SEATS, fields, integer, now_ms, num, require


def can(vehicle, code):
    if str(code) not in vehicle["commandRights"]:
        return False
    kind = vehicle["carType"]
    bits = vehicle["abilities"]
    hardware = vehicle["abilitySource"] == "abilities"
    if code == 400:
        return not vehicle["shared"] and kind not in ("T03", "S01") and (not hardware or "50" in bits)
    if code == 230:
        return kind == "S01" or not hardware or ("36" if kind == "T03" else "12") in bits
    if code == 180:
        return vehicle["grants"]["location"] and (not hardware or "30" in bits)
    if code == 320:
        return not hardware or "32" in bits
    if code == 193:
        return not hardware or "88" in bits
    return True


def _seat_allowed(vehicle, position, heat, state):
    _, _, row, heating, vent = SEATS[position]
    target = heating if heat else vent
    if not target or not can(vehicle, 301 if heat else 370):
        return False
    layout, kind = vehicle.get("seatLayout"), vehicle["carType"]
    if row > 1 and (kind == "S01" or layout == 2) or row > 2 and (kind == "T03" or layout in (0, 5)):
        return False
    if vehicle["abilitySource"] == "abilities":
        return target[0] in vehicle["abilities"]
    return row == 1 and state["seatLevels"].get(position, {}).get("heat" if heat else "vent") is not None


def _seat(vehicle, state, position, heat, *, scheduled=False):
    require(isinstance(position, str) and position in SEATS)
    require(_seat_allowed(vehicle, position, heat, state), "forbidden")
    if not scheduled:
        require(not state["foldedSeats"].get(position) and
                ("heat" if heat else "vent") in state["seatLevels"].get(position, {}), "stale_state")


def _climate(vehicle, temp, fan, preset=None):
    hvac = vehicle["hvac"]
    t = hvac.get("temperature", {"min": 16, "max": 32})
    f = hvac.get("fan", {"min": 1, "max": 7})
    require(type(temp) in (int, float) and t["min"] <= temp <= t["max"]
            and float(temp * 2).is_integer() and type(fan) is int and f["min"] <= fan <= f["max"])
    legacy = vehicle["abilitySource"] == "legacy"
    bits, kind = vehicle["abilities"], vehicle["carType"]
    auto = kind == "S01" or ("12" in bits if legacy else kind != "T03" and "6" in bits)
    if preset:
        require((temp, fan) == {"cool": (18, 7), "heat": (32, 7), "vent": (24, 4), "def": (24, 7)}.get(preset))
        defrost = "28" in bits if legacy else kind not in ("T03", "S01") and "60" in bits
        require(defrost if preset == "def" else auto, "forbidden")
    return auto


def _text(value, length):
    require(isinstance(value, str) and len(value) <= length and all(ord(c) >= 32 for c in value))
    return value


def _destination(name, address, poi_id, lat, lon):
    require(_text(name, 128).strip())
    require(type(lat) in (int, float) and type(lon) in (int, float)
            and abs(lat) <= 90 and abs(lon) <= 180 and math.isfinite(lat) and math.isfinite(lon))
    return {"addresskey": _text(poi_id, 128), "address": _text(address, 512), "addressname": name,
            "latitude": str(lat), "longitude": str(lon), "linenum": "0"}


def preparation(vehicle, state, content, *, scheduled=False):
    """Validate every nested module. A prep grant alone never enables destination or HVAC."""
    fields(content, optional=("air_condition", "syn_path", "seat_setting", "steeringWheelHeatCtrl", "rearMirrorHeating"))
    require(content)
    for key, value in content.items():
        require(isinstance(value, dict) and value.get("enable") is True)
        if key == "syn_path":
            require(can(vehicle, 180), "forbidden")
            fields(value, ("enable", "addressname", "address", "addresskey", "latitude", "longitude", "linenum"))
            require(value["linenum"] == "0")
            for name in ("latitude", "longitude"):
                require(type(value[name]) in (int, float, str) and len(str(value[name])) <= 32)
            _destination(value["addressname"], value["address"], value["addresskey"],
                         num(value["latitude"]), num(value["longitude"]))
        elif key == "air_condition":
            require(can(vehicle, 171 if scheduled else 170), "forbidden")
            fields(value, ("enable", "temperature", "windlevel", "circle", "operate", "mode"), ("position", "wshld"))
            require(value["circle"] in ("in", "out") and value["operate"] in ("manual", "auto") and
                    value["mode"] in ("", "cold", "hot", "nohotcold") and
                    value.get("position", "all") == "all" and value.get("wshld", "0") in ("0", "1", "2"))
            preset = None
            if value.get("wshld") == "2":
                preset = "def"
            elif value.get("wshld") == "1":
                preset = {"cold": "cool", "hot": "heat", "nohotcold": "vent"}.get(value["mode"])
                require(preset)
            _climate(vehicle, num(value["temperature"]), integer(value["windlevel"], 1, 9), preset)
        elif key == "seat_setting":
            fields(value, ("enable", "isHeat"), tuple(s[1] for s in SEATS.values()))
            active = []
            for position, (_, preset, row, _, _) in SEATS.items():
                level = value.get(preset, "0")
                require(type(level) in (str, int) and str(level) in ("0", "1", "2", "3", "11", "12", "13"))
                if int(level):
                    heat = int(level) < 10
                    _seat(vehicle, state, position, heat, scheduled=scheduled)
                    active.append((row, heat))
            require(active)
            primary = active[0][0]
            summary = active[0][1] if primary == 1 else any(heat for row, heat in active if row == primary)
            require(value["isHeat"] is summary)
        else:
            fields(value, ("enable", "value"))
            require(value["value"] == "2")
            steering = key == "steeringWheelHeatCtrl"
            require(can(vehicle, 320 if steering else 440), "forbidden")
            require(state["steeringHeat" if steering else "mirrorHeat"] is not None, "stale_state")
    return content


def action_code(command):
    require(isinstance(command, dict) and isinstance(command.get("kind"), str))
    kind = command["kind"]
    require(kind in COMMANDS, "unsupported")
    if kind == "seat" and command.get("feature") == "vent":
        return 370
    if kind == "cabinHeat" and command.get("feature") == "mirrorHeat":
        return 440
    if kind == "charge" and "health" in command:
        return 480
    return COMMANDS[kind]


def check_parked(state, command, *, polled_at=None):
    """Accept a delayed parked report only from this command's successful cloud read."""
    at = state.get("reportedAt") or state.get("recordingFallbackAt")
    now = now_ms()
    require(at and at <= now + 5_000 and state["isDriving"] is False
            and state["stationaryGear"] is True, "stale_state")
    if state["freshness"] == "fresh":
        require(now - at <= 1_800_000, "stale_state")
        return
    # A sleeping car can repeat its last report for hours. Never relabel the
    # report as fresh or use a cached/offline response as the command check.
    # These operations rely on the *current* state of a particular subsystem.
    require(command["kind"] not in ("stopCharge", "unlockChargeConnector", "sentry")
            and not (command["kind"] == "climate" and command.get("temperatureOnly")), "stale_state")
    require(state["freshness"] == "stale" and state.get("reportedAt")
            and type(polled_at) is int and state.get("receivedAt") == polled_at
            and 0 <= now - polled_at <= 90_000
            and state.get("gear") == 0 and state.get("speedKmh") == 0
            and state.get("parked") is True and state.get("ready") is not True, "stale_state")


def encode(command, vehicle, state, *, polled_at=None):
    code = action_code(command)
    require(can(vehicle, code), "forbidden")
    check_parked(state, command, polled_at=polled_at)
    kind = command["kind"]
    if kind in ("lock", "trunk", "shade", "sentry"):
        key = "locked" if kind == "lock" else "on" if kind == "sentry" else "open"
        fields(command, ("kind", key), ("onlyWhenParkedOff",) if kind == "sentry" else ())
        value = command[key]
        require(type(value) is bool)
        if kind == "sentry":
            require(state["sentry"] is not None, "stale_state")
            if "onlyWhenParkedOff" in command:
                require(command["onlyWhenParkedOff"] is True and value)
                require(state["gear"] == 0 and state["sentry"] is False, "stale_state")
        pair = {"lock": ("lock", "unlock"), "sentry": ("on", "off"),
                "shade": ("10", "0"), "trunk": ("true", "false")}[kind]
        return {"value": pair[0] if value else pair[1]}
    if kind == "find":
        fields(command, ("kind",))
        return {"value": "true"}
    if kind == "window":
        fields(command, ("kind", "position"))
        position = command["position"]
        model = vehicle["carType"]
        require(position in ("closed", "vent", "half", "full"))
        require(position != "full" and (position != "half" or
                model not in ("T03", "S01") and "89" in vehicle["abilities"]), "unsupported")
        if model == "S01":
            return {"value": "10" if position == "closed" else "8"}
        return {"value": {"closed": "0", "vent": "20" if model == "T03" else "2", "half": "5"}[position]}
    if kind == "climate":
        fields(command, ("kind", "on", "temp", "fan", "mode"), ("preset", "checkMode", "temperatureOnly"))
        on, mode, temp, fan = (command[k] for k in ("on", "mode", "temp", "fan"))
        preset = command.get("preset", False)
        require(all(type(command[k]) is bool for k in ("on", "preset", "checkMode", "temperatureOnly") if k in command))
        require(mode in ("auto", "cool", "heat", "vent", "def"))
        require(mode != "def" or preset)
        auto = _climate(vehicle, temp, fan, mode if preset else None)
        if command.get("temperatureOnly"):
            require(on and not preset and not command.get("checkMode") and state["climateOn"] is True and
                    (mode == "auto" if auto else mode == state["climateMode"] and fan == state["climateFan"]), "stale_state")
        return {"operate": "off" if not on else "auto" if mode in ("def", "auto") else "manual",
                "mode": {"cool": "cold", "heat": "hot"}.get(mode, "nohotcold") if on else "nohotcold",
                "circle": "in" if on and (mode == "def" or preset and mode in ("cool", "heat")) else "out",
                "position": "all", "temperature": f"{temp:g}", "windlevel": fan,
                "wshld": "2" if on and mode == "def" else "1" if not on or preset else "0"}
    if kind == "seat":
        fields(command, ("kind", "feature", "level"), ("position",))
        position, level = command.get("position", "driver"), command["level"]
        require(command["feature"] in ("seat", "vent") and type(level) is int and 0 <= level <= 3)
        _seat(vehicle, state, position, command["feature"] == "seat")
        return {"position": SEATS[position][0], "level": str(level)}
    if kind == "cabinHeat":
        fields(command, ("kind", "feature", "on"))
        require(command["feature"] in ("steeringHeat", "mirrorHeat") and type(command["on"]) is bool)
        require(state[command["feature"]] is not None, "stale_state")
        return {"level" if code == 320 else "value": "2" if command["on"] else "1"}
    if kind == "navigation":
        fields(command, ("kind", "destination"))
        dest = command["destination"]
        fields(dest, ("name", "address", "lat", "lon"), ("poiId",))
        return _destination(dest["name"], dest["address"], dest.get("poiId", ""), dest["lat"], dest["lon"])
    if kind == "stopCharge":
        fields(command, ("kind",))
        require(state["charging"] == "charging" and state["chargeStatusCode"] == 1, "stale_state")
        return {"value": "finish"}
    if kind == "unlockChargeConnector":
        fields(command, ("kind",))
        require(state["charging"] in ("plugged", "done") and state["chargeStatusCode"] != 3 and
                state["chargeType"] == "ac" and state["chargeConnectorLocked"] is not False, "stale_state")
        return {"operation": "unlock"}
    if kind == "prepare":
        fields(command, ("kind", "content"))
        return preparation(vehicle, state, command["content"])
    if code == 480:
        fields(command, ("kind", "health"))
        require(type(command["health"]) is bool)
        return command["health"]
    if code == 190:
        fields(command, ("kind", "plan"))
        require(isinstance(command["plan"], dict))
        require("limit" not in command["plan"] or state["healthCharging"] is False, "conflict")
    else:
        fields(command, ("kind", "edit"))
    return None
