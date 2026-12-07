"""二进制传感器: 四门开闭、充电完成、原厂防盗设防。"""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LeapmotorCoordinator
from .entity import LeapmotorEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            add: AddEntitiesCallback) -> None:
    c = hass.data[DOMAIN][entry.entry_id]
    add([
        LeapmotorDoor(c, "driver", "主驾车门", "door_open_driver"),
        LeapmotorDoor(c, "passenger", "副驾车门", "door_open_passenger"),
        LeapmotorDoor(c, "left_rear", "左后车门", "door_open_left_rear"),
        LeapmotorDoor(c, "right_rear", "右后车门", "door_open_right_rear"),
        LeapmotorChargeCompleted(c),
        LeapmotorSecurity(c),
    ])


class _Base(LeapmotorEntity, BinarySensorEntity):
    key = "binary_sensor"

    def __init__(self, coordinator: LeapmotorCoordinator, name: str) -> None:
        super().__init__(coordinator, self.key)
        self._attr_name = name


class LeapmotorDoor(_Base):
    """单个车门开闭(1277~1280: 0=关, 1=开)。"""

    _attr_device_class = BinarySensorDeviceClass.OPENING

    def __init__(self, coordinator: LeapmotorCoordinator, side: str, name: str,
                 signal: str) -> None:
        self.key = f"door_open_{side}"
        self._signal = signal
        super().__init__(coordinator, name)

    @property
    def is_on(self) -> bool | None:
        st = self.coordinator.car_state
        return st.flag(self._signal) if st else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"signal": self._signal}


class LeapmotorChargeCompleted(_Base):
    """是否已充满(3736 充满自动截断标志)。"""

    key = "charge_completed"
    _attr_icon = "mdi:battery-check"

    def __init__(self, c: LeapmotorCoordinator) -> None:
        super().__init__(c, "充电已完成")

    @property
    def is_on(self) -> bool | None:
        st = self.coordinator.car_state
        return st.charge_completed if st else None


class LeapmotorSecurity(_Base):
    """原厂防盗/电子围栏是否已设防(1255)。"""

    key = "security_armed"
    _attr_icon = "mdi:shield-car"

    def __init__(self, c: LeapmotorCoordinator) -> None:
        super().__init__(c, "防盗设防")

    @property
    def is_on(self) -> bool | None:
        st = self.coordinator.car_state
        return st.security_armed if st else None
