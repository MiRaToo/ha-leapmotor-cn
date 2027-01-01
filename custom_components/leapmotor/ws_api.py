"""供卡片按需查询车辆数据的 WebSocket 接口。

完整轨迹经此接口读取，避免大数组随实体状态反复写入 HA recorder。
"""

from __future__ import annotations

import logging
import time
import functools
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import car3d
from .const import DOMAIN
from .vehicle_selector import VehicleSelectionError, coordinators, registered_device, resolve_coordinator

log = logging.getLogger(__name__)

_registered = False
VEHICLE_SELECTOR_SCHEMA = {
    vol.Optional("entry_id"): str,
    vol.Optional("vin"): str,
    vol.Optional("device_id"): str,
    vol.Optional("entity_id"): str,
}


@callback
def async_register(hass: HomeAssistant) -> None:
    """注册命令(重复调用无副作用)。"""
    global _registered
    if _registered:
        return
    _registered = True
    for command in (
        ws_vehicles, ws_list, ws_track, ws_tracks, ws_delete, ws_end_trip,
        ws_energy_daily, ws_energy_lastweek, ws_car3d_info, ws_car3d_market_catalog,
        ws_car3d_market_variants, ws_car3d_market_pictures, ws_car3d_ensure,
        ws_charging_history, ws_charging_records_v1, ws_charging_tariff, ws_charging_price,
        ws_charging_official, ws_charging_official_refresh, ws_sync_info, ws_sync_vehicles,
        ws_sync_bootstrap, ws_sync_pull, ws_sync_observations, ws_sync_records, ws_sync_membership,
    ):
        websocket_api.async_register_command(hass, command)
    from .vehicle_tools import register
    register(hass)
    log.debug("行程 WebSocket 命令已注册")


def _sync_archive(hass):
    return hass.data.get(DOMAIN, {}).get("_sync_archive_v1")


def _configured_sync_vehicles(hass: HomeAssistant) -> list[dict[str, Any]]:
    configured = {}
    devices = dr.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        vin = str(entry.data.get("vin") or entry.data.get("car_vin") or "").strip().upper()
        if not vin:
            continue
        if vin in configured:
            # The archive is keyed by VIN, not by config entry. Do not bind a
            # duplicate VIN to whichever entry happened to be enumerated first.
            configured[vin] = None
            continue
        coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        device = registered_device(devices, entry)
        configured[vin] = {
            "vin": vin,
            "name": str(entry.data.get("car_nickname") or ""),
            "entry_id": entry.entry_id,
            "device_id": device.id if device else None,
            "loaded": coordinator is not None,
        }
    return [row for row in configured.values() if row is not None]


def _daily_energy_capability(hass: HomeAssistant) -> dict[str, Any] | None:
    """Advertise v1 only when every configured coordinator can serve it."""
    time_zone = hass.config.time_zone
    loaded = list(coordinators(hass).values())
    if not time_zone or not loaded:
        return None
    for coordinator in loaded:
        probe = getattr(coordinator, "daily_energy_v1_available", None)
        if not callable(probe) or not probe():
            return None
    return {"contract_version": 1, "command": "leapmotor/energy/daily",
            "time_zone": time_zone}


def _charging_history_capability(hass: HomeAssistant) -> dict[str, Any] | None:
    """Advertise the full retained charge index only when every vehicle is ready."""
    loaded = list(coordinators(hass).values())
    if not loaded:
        return None
    for coordinator in loaded:
        probe = getattr(coordinator, "charge_history_v1_available", None)
        if not callable(probe) or not probe():
            return None
    return {"contract_version": 1, "command": "leapmotor/charging/records/v1"}


def _resolve_daily_archive_identity(info: Any, vehicles: Any, requested_vin: str,
                                    expected_vehicle_id: str,
                                    expected_entry_id: str) -> dict[str, str]:
    """Resolve one normalized VIN through the complete archive vehicle list."""
    vin = str(requested_vin or "").strip().upper()
    if (not isinstance(info, dict) or info.get("ready") is not True
            or not str(info.get("source_id") or "").strip()
            or not str(info.get("dataset_id") or "").strip()
            or not vin or not str(expected_vehicle_id or "").strip()
            or not isinstance(vehicles, list)):
        raise ValueError("vehicle_unavailable")
    by_vin: dict[str, tuple[str, str]] = {}
    for row in vehicles:
        if not isinstance(row, dict):
            raise ValueError("vehicle_conflict")
        row_vin = str(row.get("vin") or "").strip().upper()
        vehicle_id = str(row.get("vehicle_id") or "").strip()
        entry_id = str(row.get("entry_id") or "").strip()
        if not row_vin or not vehicle_id or row_vin in by_vin:
            raise ValueError("vehicle_conflict")
        by_vin[row_vin] = (vehicle_id, entry_id)
    if vin not in by_vin:
        raise ValueError("vehicle_conflict")
    vehicle_id, entry_id = by_vin[vin]
    if vehicle_id != str(expected_vehicle_id).strip():
        raise ValueError("vehicle_conflict")
    if entry_id and entry_id != str(expected_entry_id or "").strip():
        raise ValueError("vehicle_conflict")
    return {"source_id": str(info["source_id"]), "dataset_id": str(info["dataset_id"]),
            "vehicle_id": vehicle_id, "vin": vin}


async def _daily_archive_identity(hass: HomeAssistant, coordinator: Any,
                                  requested_vin: str) -> dict[str, str]:
    return await _archive_identity(hass, coordinator, requested_vin, "daily_energy_v1_available")


async def _charging_archive_identity(hass: HomeAssistant, coordinator: Any,
                                     requested_vin: str) -> dict[str, str]:
    return await _archive_identity(hass, coordinator, requested_vin, "charge_history_v1_available")


async def _archive_identity(hass: HomeAssistant, coordinator: Any,
                            requested_vin: str, capability: str) -> dict[str, str]:
    archive = getattr(coordinator, "sync_archive", None)
    available = getattr(coordinator, capability, None)
    actual_vin = str(getattr(coordinator, "vin", "") or "").strip().upper()
    if (not callable(available) or not available() or archive is None
            or str(requested_vin or "").strip().upper() != actual_vin):
        raise ValueError("vehicle_conflict")
    try:
        info = await hass.async_add_executor_job(archive.run, "info")
        vehicles = await hass.async_add_executor_job(
            archive.run, "vehicles", _configured_sync_vehicles(hass))
    except Exception as err:
        raise RuntimeError("archive_unavailable") from err
    return _resolve_daily_archive_identity(
        info, vehicles, requested_vin,
        str(getattr(coordinator, "sync_vehicle_id", "") or ""),
        str(coordinator.entry.entry_id),
    )


async def _sync_call(hass, connection, msg, method, *args):
    archive = _sync_archive(hass)
    if archive is None or not archive.ready:
        connection.send_error(msg["id"], "archive_unavailable", "同步档案未就绪")
        return
    try:
        result = await hass.async_add_executor_job(archive.run, method, *args)
        info = result if method == "info" else await hass.async_add_executor_job(archive.run, "info")
        response={"protocol_version": 2 if method=="membership_page" else 1,
                  "source_id": info["source_id"],"dataset_id": info["dataset_id"], **result}
        if method == "info":
            capabilities=dict(info.get("capabilities") or {})
            daily = _daily_energy_capability(hass)
            if daily is not None:
                capabilities["daily_energy"] = daily
            charging = _charging_history_capability(hass)
            if charging is not None:
                capabilities["charging_history"] = charging
            response["capabilities"]=capabilities
        if method in ("bootstrap","pull","observations","records_page","membership_page") and args:
            response["vehicle_id"]=args[0]
        connection.send_result(msg["id"], response)
    except ValueError as err:
        code = str(err) if str(err) in ("vehicle_required", "vehicle_unavailable", "vehicle_conflict",
                                         "invalid_cursor", "reset_required", "snapshot_expired",
                                         "invalid_format", "not_found") else "invalid_format"
        connection.send_error(msg["id"], code, code)
    except Exception as err:  # noqa: BLE001
        log.warning("同步档案读取失败: %s", type(err).__name__)
        connection.send_error(msg["id"], "archive_unavailable", "同步档案暂不可用")


@websocket_api.websocket_command({vol.Required("type"): "leapmotor/sync/v1/info"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_info(hass, connection, msg):
    await _sync_call(hass, connection, msg, "info")


@websocket_api.websocket_command({vol.Required("type"): "leapmotor/sync/v1/vehicles"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_vehicles(hass, connection, msg):
    archive=_sync_archive(hass)
    if archive is None or not archive.ready:
        connection.send_error(msg["id"],"archive_unavailable","同步档案未就绪"); return
    try:
        info=await hass.async_add_executor_job(archive.run,"info")
        vehicles=await hass.async_add_executor_job(
            archive.run,"vehicles",_configured_sync_vehicles(hass))
        connection.send_result(msg["id"],{"protocol_version":1,"source_id":info["source_id"],"dataset_id":info["dataset_id"],"vehicles":vehicles})
    except Exception:
        connection.send_error(msg["id"],"archive_unavailable","同步档案暂不可用")


_SYNC_VID = {vol.Required("vehicle_id"): vol.All(str, vol.Length(min=36,max=36))}
_SYNC_LIMIT = {vol.Optional("limit", default=100): vol.All(int, vol.Range(min=1,max=200))}
_SYNC_AFTER = {vol.Optional("after"): vol.All(str, vol.Length(min=1,max=4096))}

@websocket_api.websocket_command({vol.Required("type"):"leapmotor/sync/v1/bootstrap",**_SYNC_VID,**_SYNC_LIMIT,vol.Optional("page_token"):vol.All(str,vol.Length(min=1,max=4096))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_bootstrap(hass,connection,msg):
    await _sync_call(hass,connection,msg,"bootstrap",msg["vehicle_id"],msg.get("page_token"),msg["limit"])

@websocket_api.websocket_command({vol.Required("type"):"leapmotor/sync/v1/pull",**_SYNC_VID,vol.Required("cursor"):vol.All(str,vol.Length(min=1,max=4096)),vol.Optional("limit",default=100):vol.All(int,vol.Range(min=1,max=200))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_pull(hass,connection,msg):
    await _sync_call(hass,connection,msg,"pull",msg["vehicle_id"],msg["cursor"],msg["limit"])

@websocket_api.websocket_command({vol.Required("type"):"leapmotor/sync/v1/observations",**_SYNC_VID,**_SYNC_LIMIT,**_SYNC_AFTER,vol.Optional("record_id"):vol.All(str,vol.Length(min=1,max=128)),vol.Optional("kind"):vol.In(["trip","charge"])})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_observations(hass,connection,msg):
    await _sync_call(hass,connection,msg,"observations",msg["vehicle_id"],msg.get("after"),msg["limit"],msg.get("record_id"),msg.get("kind"))

@websocket_api.websocket_command({vol.Required("type"):"leapmotor/sync/v1/records",**_SYNC_VID,**_SYNC_LIMIT,**_SYNC_AFTER,vol.Optional("kind"):vol.In(["trip","charge"])})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_records(hass,connection,msg):
    await _sync_call(hass,connection,msg,"records_page",msg["vehicle_id"],msg.get("after"),msg["limit"],msg.get("kind"))


@websocket_api.websocket_command({vol.Required("type"):"leapmotor/sync/v2/membership",
                                  **_SYNC_VID,
                                  vol.Required("kind"):vol.In(["trip","charge"]),
                                  vol.Required("record_id"):vol.All(str,vol.Length(min=1,max=128)),
                                  vol.Optional("membership_revision"):vol.All(int,vol.Range(min=1)),
                                  vol.Optional("page_token"):vol.All(str,vol.Length(min=1,max=4096)),
                                  **_SYNC_LIMIT})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sync_membership(hass,connection,msg):
    await _sync_call(hass,connection,msg,"membership_page",msg["vehicle_id"],msg["kind"],
                     msg["record_id"],msg.get("membership_revision"),msg.get("page_token"),msg["limit"])


def _coordinator(hass: HomeAssistant, connection, msg: dict):
    try:
        return resolve_coordinator(hass, msg)
    except VehicleSelectionError as err:
        _send_vehicle_error(connection, msg, err)
        return None


def _recorder(hass: HomeAssistant, connection, msg: dict, name: str):
    coord = _coordinator(hass, connection, msg)
    rec = getattr(coord, name, None)
    if coord is not None and rec is None:
        labels = {"trips": "行程记录", "charges": "充电记录", "official_charges": "官方充电记录"}
        connection.send_error(msg["id"], "not_found", f"{labels[name]}尚未就绪")
    return coord, rec


@websocket_api.websocket_command({vol.Required("type"): "leapmotor/vehicles/list"})
@websocket_api.async_response
async def ws_vehicles(hass: HomeAssistant, connection, msg: dict) -> None:
    loaded = coordinators(hass)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    result = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = entry.data
        vin = str(data.get("vin") or data.get("car_vin") or "")
        coordinator = loaded.get(entry.entry_id)
        device = registered_device(devices, entry)
        tracker = ""
        if device is not None:
            tracker = next((entity.entity_id for entity in er.async_entries_for_config_entry(entities, entry.entry_id)
                            if entity.device_id == device.id and entity.config_entry_id == entry.entry_id
                            and entity.platform == DOMAIN and entity.entity_id.startswith("device_tracker.")), "")
        result.append({
            "entry_id": entry.entry_id,
            "vin": vin,
            "name": str(data.get("car_nickname") or
                         (f"零跑 {data.get('car_type') or ''} {vin[-6:]}".strip())),
            "car_type": str(data.get("car_type") or ""),
            "ownership": str(data.get("vehicle_source") or "unknown"),
            "device_id": device.id if device is not None else "",
            "tracker_entity_id": tracker,
            "available": coordinator is not None,
        })
    connection.send_result(msg["id"], {"vehicles": result})


def _send_vehicle_error(connection, msg: dict, err: VehicleSelectionError) -> None:
    messages = {
        "vehicle_required": "配置了多辆车，请先为卡片选择车辆",
        "vehicle_conflict": "请求中的车辆标识不一致",
        "vehicle_unavailable": "所选车辆尚未加载或不可用",
    }
    key = str(err) if str(err) in messages else "vehicle_unavailable"
    connection.send_error(msg["id"], key, messages[key])


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/history",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("days", default=30): vol.All(int, vol.Range(min=1, max=31)),
})
@websocket_api.async_response
async def ws_charging_history(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "charges")
    if rec is None:
        return
    rec.expire(time.time())
    body = rec.view(int(msg["days"]))
    consumption = coord.energy_days_view(int(msg["days"]))
    used = {d["day"]: d.get("kwh") for d in consumption.get("days", [])}
    for day in body["days"]:
        day["consumed_kwh"] = used.get(day["day"])
    store = getattr(coord, "official_charges", None)
    official = store.view() if store is not None else None
    year_view = store.year_view() if store is not None else None
    official_year_stats = None
    visible = bool(store is not None and store.available)
    if visible and year_view is not None and (year_view.get("total_energy_kwh") or 0) > 0:
        official_year_stats = {
            "year": year_view.get("year"),
            "kwh": year_view.get("total_energy_kwh"),
            "sessions": year_view.get("total_count"),
            "fast_charge_percent": year_view.get("fast_charge_percent"),
            "updated_at": store.fetched_at,
        }
    connection.send_result(msg["id"], {**body, "vin": coord.vin, "entry_id": coord.entry.entry_id,
                                       "official": official,
                                       "official_year": year_view,
                                       "official_year_stats": official_year_stats})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/records/v1",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Required("vin"): vol.All(str, vol.Length(min=1, max=64)),
    vol.Required("from_ms"): vol.All(int, vol.Range(min=0, max=9_007_199_254_740_991)),
    vol.Required("to_ms"): vol.All(int, vol.Range(min=0, max=9_007_199_254_740_991)),
    vol.Optional("limit", default=100): vol.All(int, vol.Range(min=1, max=200)),
    vol.Optional("page_token"): vol.All(str, vol.Length(min=1, max=8192)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_charging_records_v1(hass: HomeAssistant, connection, msg: dict) -> None:
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    index = getattr(coord, "charge_history_index", None)
    recorder = getattr(coord, "charges", None)
    if index is None or recorder is None:
        connection.send_error(msg["id"], "not_found", "充电历史索引尚未就绪")
        return
    try:
        identity = await _charging_archive_identity(hass, coord, msg["vin"])
        scope_key = "\0".join((
            identity["source_id"], identity["dataset_id"], identity["vehicle_id"],
        ))
        body = index.query(
            scope_key,
            int(msg["from_ms"]),
            int(msg["to_ms"]),
            limit=int(msg["limit"]),
            page_token=msg.get("page_token"),
        )
    except ValueError as err:
        code = str(err) if str(err) in (
            "vehicle_conflict", "vehicle_unavailable", "invalid_cursor",
            "snapshot_expired", "invalid_format",
        ) else "invalid_format"
        connection.send_error(msg["id"], code, code)
        return
    except RuntimeError:
        connection.send_error(msg["id"], "archive_unavailable", "同步档案暂不可用")
        return
    except Exception as err:  # noqa: BLE001
        log.warning("充电历史索引读取失败: %s", type(err).__name__)
        connection.send_error(msg["id"], "history_unavailable", "充电历史暂不可用")
        return
    connection.send_result(msg["id"], {
        "protocol_version": 1,
        "source_id": identity["source_id"],
        "dataset_id": identity["dataset_id"],
        "vehicle_id": identity["vehicle_id"],
        "vin": identity["vin"],
        "entry_id": coord.entry.entry_id,
        "timezone": str(recorder.timezone),
        **body,
    })


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/tariff",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Required("tariff"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_charging_tariff(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "charges")
    if rec is None:
        return
    try:
        tariff = await rec.set_tariff(msg["tariff"])
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_tariff", str(err))
        return
    except Exception:
        connection.send_error(msg["id"], "save_failed", "电价保存失败，请重试")
        return
    connection.send_result(msg["id"], {"tariff": tariff, "vin": coord.vin,
                                         "entry_id": coord.entry.entry_id})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/price",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Required("session_id"): str, vol.Required("mode"): vol.In(["auto","unit","total"]),
    vol.Optional("value"): vol.Any(None,vol.Coerce(float)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_charging_price(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "charges")
    if rec is None:
        return
    try:await rec.set_session_price(msg["session_id"],msg["mode"],msg.get("value"))
    except ValueError as err:connection.send_error(msg["id"],"invalid_price",str(err));return
    except Exception:connection.send_error(msg["id"],"save_failed","价格保存失败，请重试");return
    connection.send_result(msg["id"],{"saved":True,"vin":coord.vin,
                                        "entry_id":coord.entry.entry_id})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/official",
    **VEHICLE_SELECTOR_SCHEMA,
})
@websocket_api.async_response
async def ws_charging_official(hass: HomeAssistant, connection, msg: dict) -> None:
    """官方充电记录缓存(逐笔明细 + 年度统计)只读视图。"""
    coord, store = _recorder(hass, connection, msg, "official_charges")
    if store is None:
        return
    connection.send_result(msg["id"], {**store.view(), "vin": coord.vin,
                                        "entry_id": coord.entry.entry_id})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/charging/official/refresh",
    **VEHICLE_SELECTOR_SCHEMA,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_charging_official_refresh(hass: HomeAssistant, connection, msg: dict) -> None:
    """强制同步一次官方充电记录(调试/首次接入用)。"""
    coord, store = _recorder(hass, connection, msg, "official_charges")
    if store is None:
        return
    try:
        result = await coord.async_sync_official_charges(force=True)
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "sync_failed", type(err).__name__)
        return
    connection.send_result(msg["id"], {**store.view(), "vin": coord.vin,
                                        "entry_id": coord.entry.entry_id,
                                        "sync": result})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/trips/list",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("limit", default=200): vol.All(int, vol.Range(min=1, max=2000)),
    # 按月或按天数和截止时间筛选，旧版卡片省略窗口时使用全部记录。
    vol.Optional("month"): vol.Match(r"^\d{4}-\d{2}$"),
    vol.Optional("days"): vol.All(int, vol.Range(min=1, max=3650)),
    vol.Optional("end"): vol.Coerce(float),
})
@websocket_api.async_response
async def ws_list(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "trips")
    if rec is None:
        return
    connection.send_result(msg["id"], {
        "vin": rec.vin,
        "entry_id": coord.entry.entry_id,
        "trips": rec.list_trips(int(msg["limit"]), month=msg.get("month"),
                                days=msg.get("days"), end=msg.get("end")),
        "months": rec.months_index(),
        "store": await rec.async_store_usage(),
        "stats": rec.stats(),
        "active": rec.active.summary() if rec.active is not None else None,
        "can_end_trip": bool(getattr(getattr(connection, "user", None), "is_admin", False)
                             and rec.vin == coord.vin and rec.can_finish_current(coord.state)),
        "pending_deletes": len(rec.pending_deletes),
        "gaps": list(rec.gaps[-20:]),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/trips/track",
    vol.Required("trip_id"): str,
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("max_points", default=0): vol.All(int, vol.Range(min=0, max=20000)),
})
@websocket_api.async_response
async def ws_track(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "trips")
    if rec is None:
        return
    trip = rec.get(msg["trip_id"])
    if trip is None:
        connection.send_error(msg["id"], "not_found", "没有这段行程")
        return
    connection.send_result(msg["id"], {
        "vin": rec.vin,
        "entry_id": coord.entry.entry_id,
        "trip": trip.summary(),
        "points": await rec.track(msg["trip_id"], int(msg["max_points"])),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/trips/tracks",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("before"): vol.Coerce(float),
    vol.Optional("limit", default=20): vol.All(int, vol.Range(min=1, max=50)),
    vol.Optional("max_points", default=400): vol.All(int, vol.Range(min=3, max=4000)),
})
@websocket_api.async_response
async def ws_tracks(hass: HomeAssistant, connection, msg: dict) -> None:
    """按截止时间取最近有轨迹的行程并抽稀，不受列表月份限制。"""
    coord, rec = _recorder(hass, connection, msg, "trips")
    if rec is None:
        return
    tracks = await rec.tracks_for(before=msg.get("before"), limit=int(msg["limit"]),
                                  max_points=int(msg["max_points"]))
    connection.send_result(msg["id"], {"vin": rec.vin, "entry_id": coord.entry.entry_id, "tracks": tracks})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/trips/delete",
    vol.Required("trip_id"): str,
    **VEHICLE_SELECTOR_SCHEMA,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_delete(hass: HomeAssistant, connection, msg: dict) -> None:
    coord, rec = _recorder(hass, connection, msg, "trips")
    if rec is None:
        return
    if rec.vin != coord.vin:
        _send_vehicle_error(connection, msg, VehicleSelectionError("vehicle_unavailable"))
        return
    try:
        deleted = await rec.delete(msg["trip_id"], archive=getattr(coord, "sync_archive", None),
                                   vehicle_id=getattr(coord, "sync_vehicle_id", ""), hass=hass)
    except Exception as err:
        log.warning("删除行程未能写入账本: %s", type(err).__name__)
        connection.send_error(msg["id"], "storage_unavailable", "行程账本暂时无法写入")
        return
    connection.send_result(msg["id"], {"deleted": deleted,
                                         "sync_pending": msg["trip_id"] in rec.pending_deletes,
                                         "vin": rec.vin,
                                         "entry_id": coord.entry.entry_id})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/trips/end",
    vol.Required("trip_id"): str,
    **VEHICLE_SELECTOR_SCHEMA,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_end_trip(hass: HomeAssistant, connection, msg: dict) -> None:
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    try:
        ended = await coord.async_end_trip(msg["trip_id"])
    except OSError:
        connection.send_error(msg["id"], "storage_unavailable", "行程账本暂时无法写入，后台会自动重试")
        return
    connection.send_result(msg["id"], {"ended": ended, "vin": coord.vin, "entry_id": coord.entry.entry_id})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/energy/lastweek",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("refresh", default=False): bool,
})
@websocket_api.async_response
async def ws_energy_lastweek(hass: HomeAssistant, connection, msg: dict) -> None:
    """上周能耗跨周自动失效，refresh 可强制更新。未获取到时 breakdown 为 None。"""
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    if getattr(coord, "trips", None) is None:
        connection.send_error(msg["id"], "not_found", "没有可用的车辆会话")
        return
    cache = await coord.ensure_lastweek_ec(force=bool(msg.get("refresh")))
    out: dict[str, Any] = {"vin": getattr(coord, "vin", "") or "", "entry_id": coord.entry.entry_id}
    if cache:
        vals = [cache.get("driver"), cache.get("ac"), cache.get("other")]
        total = sum(v for v in vals if v is not None)
        out.update({
            "week": {"begin": cache.get("begin"), "end": cache.get("end")},
            "breakdown": {"driver": cache.get("driver"), "ac": cache.get("ac"),
                          "other": cache.get("other"), "total": round(total, 1)},
            "fetched_at": cache.get("fetched_at"),
        })
    else:
        out["breakdown"] = None
    connection.send_result(msg["id"], out)


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/energy/daily",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("days", default=7): vol.All(int, vol.Range(min=1, max=31)),
})
@websocket_api.async_response
async def ws_energy_daily(hass: HomeAssistant, connection, msg: dict) -> None:
    """逐日里程与能耗。pending 表示仍需分批补取的官方数据天数。"""
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    if getattr(coord, "trips", None) is None:
        connection.send_error(msg["id"], "not_found", "没有可用的车辆会话")
        return
    days = int(msg["days"])
    v1_available = getattr(coord, "daily_energy_v1_available", None)
    use_v1 = callable(v1_available) and v1_available()
    identity = None
    if use_v1:
        requested_vin=str(msg.get("vin") or getattr(coord,"vin","") or "").strip().upper()
        try:
            identity=await _daily_archive_identity(hass, coord, requested_vin)
        except ValueError as err:
            connection.send_error(msg["id"],str(err),"daily_energy_identity_unknown")
            return
        except RuntimeError:
            connection.send_error(msg["id"],"archive_unavailable","同步档案暂不可用")
            return
        try:
            body=await coord.ensure_energy_days_v1(days)
        except ValueError as err:
            connection.send_error(msg["id"],"invalid_format",str(err))
            return
        except Exception:  # noqa: BLE001
            connection.send_error(msg["id"],"daily_energy_unavailable",
                                  "daily energy v1 unavailable")
            return
        if (body.get("daily_energy_version") != 1
                or not isinstance(body.get("generated_at"), int)
                or len(body.get("days") or []) != days):
            connection.send_error(msg["id"],"daily_energy_unavailable",
                                  "daily energy v1 invalid response")
            return
    else:
        body = await coord.ensure_energy_days(days)
    reev = bool(getattr(coord,"reev",False))
    fuel_store = getattr(coord,"fuel_days",None)
    fuel = fuel_store.snapshot() if reev and fuel_store else {}
    for day in body["days"]:
        day["fuel"] = fuel.get(day["day"]) if reev else None
        day["fuel_src"] = "tank_delta" if day["fuel"] is not None else None
    km = [d["km"] for d in body["days"] if d.get("km") is not None]
    kwh = [d["kwh"] for d in body["days"] if d.get("kwh") is not None]
    response={
        "vin": getattr(coord, "vin", "") or "",
        "entry_id": coord.entry.entry_id,
        "days": days,
        "reev": reev,
        "fuel_average": (((coord.data or {}).get("plug_energy") or {}).get("hundredKmEC") or {}).get("oc100km") if reev else None,
        **body,
        "summary": {"km": round(sum(km), 1), "kwh": round(sum(kwh), 2)},
        "generated_at": time.time(),
    }
    if identity is not None:
        response.update(identity)
        response["generated_at"]=int(body["generated_at"])
    connection.send_result(msg["id"], response)


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/car3d/info",
    **VEHICLE_SELECTOR_SCHEMA,
})
@websocket_api.async_response
async def ws_car3d_info(hass: HomeAssistant, connection, msg: dict) -> None:
    """只读本地车模状态与选项，不发起网络请求。"""
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    connection.send_result(msg["id"], await car3d.async_info(hass, coord))


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/car3d/market-catalog",
})
@websocket_api.async_response
async def ws_car3d_market_catalog(hass: HomeAssistant, connection, msg: dict) -> None:
    """读取官方商城车型目录; 只返回安全目录中配置页对应的车型名称。"""
    try:
        from .market_picture import fetch_market_catalog
        result = await hass.async_add_executor_job(fetch_market_catalog)
        connection.send_result(msg["id"], result)
    except Exception as err:  # noqa: BLE001 商城目录不可用不影响控车
        log.debug("读取官方商城车型目录失败: %s", type(err).__name__)
        connection.send_result(msg["id"], {"models": [], "reason": "商城车型暂时无法读取"})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/car3d/market-variants",
    vol.Required("model"): str,
    vol.Optional("year"): str,
})
@websocket_api.async_response
async def ws_car3d_market_variants(hass: HomeAssistant, connection, msg: dict) -> None:
    """按车型读取已知版本; 按需核验某一年款的历史官网接口。"""
    try:
        from .market_picture import fetch_market_variants
        result = await hass.async_add_executor_job(
            functools.partial(fetch_market_variants, msg["model"], year=msg.get("year")))
        connection.send_result(msg["id"], result)
    except Exception as err:  # noqa: BLE001 商城配置不可用不影响控车
        log.debug("读取官方商城车型配置失败: %s", type(err).__name__)
        connection.send_result(msg["id"], {"variants": [], "reason": "车型配置暂时无法读取"})


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/car3d/market-pictures",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("model"): str,
    vol.Optional("year"): str,
    vol.Optional("energy"): str,
    vol.Optional("edition"): str,
    vol.Optional("model_id"): str,
})
@websocket_api.async_response
async def ws_car3d_market_pictures(hass: HomeAssistant, connection, msg: dict) -> None:
    """按用户选择的商城配置读取颜色渲染图; 未指定配置时尝试本车配置。"""
    if msg.get("model"):
        if not all(msg.get(key) for key in ("year", "energy", "edition", "model_id")):
            connection.send_result(msg["id"], {"pictures": [], "error": "请选择完整车型配置"})
            return
        if msg["energy"] not in ("纯电", "增程"):
            connection.send_result(msg["id"], {"pictures": [], "error": "商城能源类型不受支持"})
            return
        try:
            from .market_picture import fetch_market_pictures
            result = await hass.async_add_executor_job(functools.partial(
                fetch_market_pictures, msg["model"], msg["year"],
                reev=msg["energy"] == "增程", edition=msg["edition"], model_id=msg["model_id"]))
            connection.send_result(msg["id"], {
                **result, "model": msg["model"], "year": result.get("year", msg["year"]),
                "energy": msg["energy"], "edition": result.get("edition", msg["edition"]),
                "model_id": msg["model_id"],
            })
        except Exception as err:  # noqa: BLE001 商城图片不应影响车控卡其余功能
            log.debug("读取所选官方商城图片失败: %s", type(err).__name__)
            connection.send_result(msg["id"], {
                "pictures": [], "error": "商城颜色图片暂时无法读取",
            })
        return

    try:
        coord = resolve_coordinator(hass, msg)
    except VehicleSelectionError as err:
        try:
            _send_vehicle_error(connection, msg, err)
        except Exception:
            connection.send_result(msg["id"], {"pictures": [], "error": "没有匹配的车辆会话"})
        return
    try:
        info = await car3d.async_info(hass, coord)
        param = info.get("model_param") or {}
        # 纯 2D 车型可能缺少本地清单，只查询年款和版本，不下载 3D 素材。
        if not param:
            params = car3d.asset_params(coord.client, coord.vin)
            response = await hass.async_add_executor_job(functools.partial(
                coord.client.car_call, "v3/api/carpicture/3d/key", params, method="GET"))
            param = car3d._model_param(car3d._data(response))
        model = str(param.get("carType") or "").strip()
        year = param.get("year")
        edition = str(param.get("carTypeCode") or "").strip()
        if not model or not year or not edition:
            connection.send_result(msg["id"], {
                "pictures": [],
                "model": model,
                "year": str(year or ""),
                "energy": "增程" if bool(getattr(coord, "reev", False)) else "纯电",
                "edition": edition,
                "error": "车端未提供精确年款和版本，暂不能安全匹配商城图片",
            })
            return
        from .market_picture import fetch_market_pictures
        result = await hass.async_add_executor_job(functools.partial(
            fetch_market_pictures, model, year, reev=bool(getattr(coord, "reev", False)),
            edition=edition))
        pictures = result.get("pictures") or []
        actual_color = ""
        color_code = param.get("colorCode")
        if color_code not in (None, ""):
            actual_color = next((str(item.get("name") or "") for item in info.get("colors", [])
                                 if str(item.get("tsp")) == str(color_code)), "")
        connection.send_result(msg["id"], {
            "pictures": pictures,
            "actual_color": actual_color,
            "model": model,
            "year": result.get("year", year),
            "energy": "增程" if bool(getattr(coord, "reev", False)) else "纯电",
            "edition": result.get("edition", edition),
            "error": result.get("reason", ""),
        })
    except Exception as err:  # noqa: BLE001 商城图片不应影响车控卡其余功能
        log.debug("读取官方商城整车图片失败: %s", type(err).__name__)
        connection.send_result(msg["id"], {
            "pictures": [], "error": "商城颜色图片暂时无法读取，请稍后重试",
        })


@websocket_api.websocket_command({
    vol.Required("type"): "leapmotor/car3d/ensure",
    **VEHICLE_SELECTOR_SCHEMA,
    vol.Optional("force", default=False): bool,
})
@websocket_api.async_response
async def ws_car3d_ensure(hass: HomeAssistant, connection, msg: dict) -> None:
    """启动后台装配，卡片轮询 info 获取进度。"""
    coord = _coordinator(hass, connection, msg)
    if coord is None:
        return
    res = await car3d.async_ensure(hass, coord, force=bool(msg.get("force")))
    connection.send_result(msg["id"], {**res, "info": await car3d.async_info(hass, coord)})
