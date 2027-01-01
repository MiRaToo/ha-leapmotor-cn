"""车辆位置采用 WGS-84 以匹配 HA 区域，属性保留车端原始 GCJ-02 坐标。"""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LeapmotorCoordinator
from .entity import LeapmotorEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            add: AddEntitiesCallback) -> None:
    add([LeapmotorTracker(hass.data[DOMAIN][entry.entry_id])])


class LeapmotorTracker(LeapmotorEntity, TrackerEntity):
    _attr_name = "车辆位置"
    _attr_source_type = SourceType.GPS
    _attr_icon = "mdi:car-connected"

    def __init__(self, coordinator: LeapmotorCoordinator) -> None:
        super().__init__(coordinator, "tracker")

    @property
    def latitude(self) -> float | None:
        st = self.coordinator.car_state
        return st.latitude_wgs if st else None

    @property
    def longitude(self) -> float | None:
        st = self.coordinator.car_state
        return st.longitude_wgs if st else None

    @property
    def available(self) -> bool:
        return self.coordinator.car_state is not None and self.latitude is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self.coordinator.car_state
        if st is None:
            return {}
        return {
            "odometer": st.get("odometer"),
            "speed": st.get("speed"),
            "vehicle_state": st.vehicle_state,
            "coordinate_system": "WGS-84",
            "latitude_gcj": st.latitude,
            "longitude_gcj": st.longitude,
            # ha_gaode 读取 gcj02_* 后会跳过坐标转换。
            "gcj02_latitude": st.latitude,
            "gcj02_longitude": st.longitude,
            "raw_latitude": st.raw.get("3"),
            "raw_longitude": st.raw.get("2"),
            "alt_latitude": st.raw.get("3725"),
            "alt_longitude": st.raw.get("3724"),
        }
