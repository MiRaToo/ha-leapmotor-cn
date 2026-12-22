"""Read, merge and compare LeapMore charge, preparation and preheat schedules."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re

from .app_models import CST, fields, integer, local_time_ms, now_ms, require

TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d", re.ASCII)
PLAN_FIELDS = ("isEnable", "percent", "beginTime", "endTime", "cycles", "circulation", "recharge")


def valid_time(value) -> str:
    require(isinstance(value, str) and TIME.fullmatch(value))
    return value


def weekdays(value) -> list[int]:
    require(isinstance(value, list) and len(value) <= 7 and
            all(type(x) is int and 0 <= x <= 6 for x in value) and len(set(value)) == len(value))
    return sorted(value)


def charge_days(circulation, cycles):
    if circulation == 0:
        return []
    if circulation != 1 or not isinstance(cycles, str):
        return None
    items = [item.strip() for item in cycles.split(",")]
    if len(items) == 7 and set(items) <= {"0", "1"}:
        return [d for d in range(7) if items[d] == "1"]
    if len(set(items)) == len(items) and all(re.fullmatch("[1-7]", item) for item in items):
        return [d for d in range(7) if str(d or 7) in items]
    return None


def charge_config(plan):
    require(isinstance(plan, dict) and plan, "unavailable")
    def clock(value):
        return value[:5] if isinstance(value, str) and TIME.fullmatch(value[:5]) else ""
    enabled = integer(plan.get("isEnable"), 0, 1)
    return {"percent": integer(plan.get("percent"), 50, 100),
            "beginTime": clock(plan.get("beginTime")), "endTime": clock(plan.get("endTime")),
            "enabled": bool(enabled) if enabled is not None else None,
            "days": charge_days(integer(plan.get("circulation"), 0, 1), plan.get("cycles"))}


def charge_values(plan):
    view = charge_config(plan)
    recharge = integer(plan.get("recharge"), 0, 1)
    cycles = plan.get("cycles")
    require(view["percent"] is not None and view["enabled"] is not None and
            view["beginTime"] and view["endTime"] and view["days"] is not None
            and recharge is not None and isinstance(cycles, str) and
            re.fullmatch(r"[0-7](?:,\s*[0-7]){0,6}", cycles), "unavailable")
    return {"percent": view["percent"], "beginTime": view["beginTime"], "endTime": view["endTime"],
            "isEnable": int(view["enabled"]), "cycles": cycles, "recharge": recharge,
            "circulation": int(plan["circulation"])}


def charge_edit(current, patch):
    fields(patch, optional=("limit", "enabled", "start", "end", "days"))
    require(patch)
    values = charge_values(current)
    if "limit" in patch:
        limit = patch["limit"]
        require(type(limit) is int and 50 <= limit <= 100)
        values["percent"] = limit
    if "enabled" in patch:
        require(type(patch["enabled"]) is bool)
        values["isEnable"] = int(patch["enabled"])
    for key, name in (("start", "beginTime"), ("end", "endTime")):
        if key in patch:
            values[name] = valid_time(patch[key])
    if "days" in patch:
        days = weekdays(patch["days"])
        values.update(circulation=int(bool(days)), cycles=",".join(str(int(d in days)) for d in range(7)))
    return values


def charge_payload(values):
    return {"chargeEnable": values["isEnable"], "chargesoc": values["percent"],
            "circulation": values["circulation"], "cycles": values["cycles"],
            "recharge": values["recharge"], "starttime": values["beginTime"], "endtime": values["endTime"]}


def confirms_charge(before, patch, actual):
    def compare(values):
        normalized = charge_values(values)
        normalized["cycles"] = charge_days(normalized["circulation"], normalized["cycles"])
        return normalized
    fields(before, PLAN_FIELDS)
    target = compare(charge_edit(before, patch))
    return compare(before) != target and compare(actual) == target


def _clock(text):
    require(isinstance(text, str) and len(text) == 19 and local_time_ms(text) > 0, "unavailable")
    return valid_time(text[11:16])


def _start(clock, days, now):
    local = datetime.fromtimestamp(now / 1000, CST)
    hour, minute = map(int, valid_time(clock).split(":"))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start <= local:
        start += timedelta(days=1)
    while days and (start.weekday() + 1) % 7 not in days:
        start += timedelta(days=1)
    return start.strftime("%Y-%m-%d %H:%M:%S")


def appointments(data, *, preheat: bool, location: bool):
    """Unknown rows cause a failure instead of overwriting unrecognized appointments."""
    if data in (None, ""):
        return []
    if isinstance(data, str):
        require(len(data) <= 64_000, "unavailable")
        data = json.loads(data)
    require(isinstance(data, dict) and isinstance(data.get("controls"), list), "unavailable")
    rows = data["controls"]
    require(len(rows) <= 50, "unavailable")
    ids = set()
    for row in rows:
        require(isinstance(row, dict), "unavailable")
        ident = row.get("set_id")
        require(isinstance(ident, str) and 0 < len(ident) <= 128 and ident not in ids, "unavailable")
        ids.add(ident)
        _clock(row.get("start_time"))
        if preheat:
            preheat_view(row)
        else:
            require(type(row.get("enable")) is bool and isinstance(row.get("datacontent"), dict), "unavailable")
            require(location or "syn_path" not in row["datacontent"], "forbidden")
            if row.get("days") is not None:
                weekdays(row["days"])
    return rows


def preparation_view(row):
    """Return editable data only. Keep upstream-only metadata on the server."""
    result = {key: row[key] for key in ("set_id", "start_time", "enable")}
    result["days"] = row.get("days")
    if isinstance(row.get("name"), str):
        result["name"] = row["name"][:80]
    if re.fullmatch("[0-9]{1,15}", str(row.get("update_time"))):
        result["update_time"] = str(row["update_time"])
    content = row["datacontent"]
    allowed = {
        "air_condition": {"enable", "mode", "temperature", "windlevel", "circle", "position", "operate", "wshld"},
        "seat_setting": {"enable", "isHeat", "left_front", "right_front", "left_rear", "right_rear",
                         "left_third", "right_third"},
        "steeringWheelHeatCtrl": {"enable", "value"}, "rearMirrorHeating": {"enable", "value"},
        "syn_path": {"enable", "addresskey", "address", "addressname", "latitude", "longitude", "linenum"},
    }
    require(content.keys() <= allowed.keys(), "unsupported")
    for name, values in content.items():
        require(isinstance(values, dict) and values.keys() <= allowed[name]
                and all(type(v) in (int, float, str, bool) for v in values.values()), "unsupported")
    result["datacontent"] = content
    return result


def preheat_view(row):
    require(isinstance(row.get("days"), list) and type(row.get("on")) in (int, str)
            and str(row["on"]) in ("0", "1"), "unavailable")
    days = weekdays([integer(day, 0, 6) for day in row["days"]])
    return {"id": row["set_id"], "enabled": str(row["on"]) == "1",
            "start": _clock(row["start_time"]), "days": days}


def _same(first, second):
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def edit_preheat(rows, edit, vin):
    fields(edit, ("enabled", "start", "days"), ("previous",))
    days = weekdays(edit["days"])
    require(type(edit["enabled"]) is bool)
    previous = edit.get("previous")
    if "previous" in edit:
        require(isinstance(previous, dict))
    existing = next((r for r in rows if _same(preheat_view(r), previous)), None)
    require(existing if previous is not None else not rows, "conflict")
    now = now_ms()
    target = {**(existing or {}), "set_id": existing["set_id"] if existing else f"Android_{vin}_{now}",
              "on": "1" if edit["enabled"] else "0", "start_time": _start(edit["start"], days, now),
              "update_time": str(now), "days": days}
    controls = [target if r is existing else r for r in rows] if existing else [target]
    return {"controls": controls}, preheat_view(target)


def edit_preparation(rows, edit, vin, validate):
    require(isinstance(edit, dict) and edit.get("action") in ("save", "toggle", "delete"))
    save = edit["action"] == "save"
    if save:
        fields(edit, ("action", "time", "days"), ("previous", "preset"))
    else:
        fields(edit, ("action", "previous"))
    previous = edit.get("previous")
    if "previous" in edit:
        require(isinstance(previous, dict))
    existing = next((r for r in rows if _same(preparation_view(r), previous)), None)
    require(existing if previous is not None else len(rows) < 5, "conflict")
    now = now_ms()
    ident = existing["set_id"] if existing else f"{vin}_{now}"
    target = None
    if save:
        days = weekdays(edit["days"])
        start = _start(edit["time"], days, now)
        if existing and not existing.get("days") and not days:
            candidate = existing["start_time"][:11] + edit["time"] + ":00"
            if local_time_ms(candidate) > now:
                start = candidate
        preset = edit.get("preset")
        if "preset" in edit:
            fields(preset, ("name", "content"))
            require(isinstance(preset["name"], str) and 0 < len(preset["name"]) <= 80)
        require(preset or existing)
        content = preset["content"] if preset else existing["datacontent"]
        target = {**(existing or {}), "set_id": ident, "start_time": start, "enable": True,
                  "days": days, "update_time": str(now), "datacontent": content,
                  "name": preset["name"] if preset else existing.get("name")}
    elif edit["action"] == "toggle":
        expired = not existing.get("days") and local_time_ms(existing["start_time"]) <= now
        start = _start(_clock(existing["start_time"]), [], now) if expired else existing["start_time"]
        target = {**existing, "enable": expired or not existing["enable"],
                  "start_time": start, "update_time": str(now)}
    if target and target["enable"]:
        validate(target["datacontent"])
    controls = [target if r is existing else r for r in rows if r is not existing or target is not None]
    if not existing and target:
        controls.append(target)
    return {"controls": controls}, {"id": ident, "target": preparation_view(target) if target else None}
