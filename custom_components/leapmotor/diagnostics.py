"""Home Assistant 诊断导出，敏感字段由 diag_redact 统一处理。"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from . import _CARDS, CARD_VERSION, CONTROL_CARD_VERSION, ENERGY_CARD_VERSION, \
    LASTWEEK_CARD_VERSION, TRIPS_CARD_VERSION, car3d
from .api import is_reev
from .const import DOMAIN
from .diag_redact import redact_entry_data, redact_signals, vin_fingerprint

# 用于对比车型差异的字段。
INTERESTING_FIELDS = (
    "fuel_level", "fuel_ml", "range_fuel_wltc", "range_fuel_cltc",
    "range_total_wltc", "range_total_cltc", "range_ev_wltc", "range_ev_cltc",
    "range_live", "range_cltc", "range_mode_code",
    "soc", "soc_precise", "charging_state", "charge_plugged", "charge_limit",
    "seat_heat_driver", "seat_heat_copilot", "seat_heat_rear_left",
    "seat_heat_rear_right", "seat_heat_third_left", "seat_heat_third_right",
    "seat_vent_driver", "seat_vent_copilot", "window_state_1", "window_state_2",
    "window_state_3", "window_state_4", "sunshade", "trunk_open",
    "climate_on", "climate_mode", "windshield_defrost", "fast_cooling", "fast_heating",
)


def _coordinator(hass: HomeAssistant, entry: ConfigEntry) -> Any:
    return (hass.data.get(DOMAIN) or {}).get(entry.entry_id)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coord = _coordinator(hass, entry)
    state = getattr(coord, "state", None)
    raw = dict(getattr(state, "raw", None) or {})
    signals = dict(getattr(state, "signals", None) or {})

    # 缺失字段与空值含义不同。
    interesting = {k: signals.get(k) for k in INTERESTING_FIELDS if k in signals}

    # 保留车模装配失败的云端响应信息，便于离线排查。
    car3d_info: dict[str, Any] = {}
    try:
        base = await car3d.async_profile_root(hass, coord)
        car3d_info = await hass.async_add_executor_job(car3d.status, base)
        car3d_info.pop("dir", None)
        car3d_info.pop("colors", None)
        st = car3d._state(hass, coord) if coord else (hass.data.get(DOMAIN) or {}).get(car3d.STATE_KEY) or {}
        car3d_info["state"] = st.get("state")
        car3d_info["last_error"] = st.get("error") or ""
        car3d_info["last_error_detail"] = st.get("detail") or ""
    except Exception as err:  # noqa: BLE001  诊断本身绝不能因为子系统异常而失败
        car3d_info = {"status_error": str(err)[:120]}

    integration = await async_get_integration(hass, DOMAIN)
    entity_ids = _entity_ids(hass, entry)
    diag: dict[str, Any] = {
        "integration": {
            "version": str(integration.version or ""),
            "entry_version": getattr(entry, "version", None),
            "entry_data": redact_entry_data(dict(entry.data or {})),
            "vin_fingerprint": vin_fingerprint(
                (entry.data or {}).get("vin") or (entry.data or {}).get("car_vin")),
            "card_versions": {
                "map": CARD_VERSION,
                "trips": TRIPS_CARD_VERSION,
                "control": CONTROL_CARD_VERSION,
                "energy": ENERGY_CARD_VERSION,
                "lastweek": LASTWEEK_CARD_VERSION,
            },
            "frontend_files": [name for name, _v in _CARDS],
        },
        "vehicle_state": {
            "reev_latched": bool(getattr(coord, "reev", False)) if coord else None,
            "reev_pref": getattr(coord, "energy_pref", lambda: None)() if coord else None,
            "reev_now": is_reev(signals),
            "has_signals": bool(signals),
            "signal_key_count": len(raw),
            "raw_signal_keys": sorted(raw.keys(), key=lambda x: (len(str(x)), str(x))),
            "raw_signals": redact_signals(raw),
            "interesting_fields": interesting,
        },
        "car3d": car3d_info,
        "diagnostics": {
            "car_state_problem": getattr(coord, "car_state_problem", "") if coord else "",
            "car_state_request": getattr(getattr(coord, "client", None), "last_state_meta", {}),
            "entities": entity_ids,
            "entity_count": len(entity_ids),
            "poll_interval_s": (
                int(coord.update_interval.total_seconds())
                if coord is not None and getattr(coord, "update_interval", None)
                else None
            ),
        },
    }
    return diag


def _entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """按实体 ID 排序，便于比较车型差异。"""
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        return sorted(
            e.entity_id
            for e in reg.entities.values()
            if e.platform == DOMAIN and e.config_entry_id == entry.entry_id
        )
    except Exception:  # noqa: BLE001
        return []
