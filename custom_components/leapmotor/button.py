"""车辆控制与手动刷新按钮。"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BUTTONS, DOMAIN
from .coordinator import LeapmotorCoordinator
from .entity import LeapmotorEntity

WINDOW_EXPECT = {
    "windows_open": True, "windows_vent": True, "windows_half": True, "windows_close": False,
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            add: AddEntitiesCallback) -> None:
    c = hass.data[DOMAIN][entry.entry_id]
    add([LeapmotorButton(c, k, n, method) for k, n, method in BUTTONS])
    add([LeapmotorRefreshButton(c)])


class LeapmotorButton(LeapmotorEntity, ButtonEntity):
    def __init__(self, coordinator: LeapmotorCoordinator, key: str, name: str,
                 method: str) -> None:
        super().__init__(coordinator, key)
        self._attr_name = name
        self._method = method

    async def async_press(self) -> None:
        await self.coordinator.async_call(self._method)
        # 车窗状态要等下次轮询才回报，期间先显示命令预期值。
        expect = WINDOW_EXPECT.get(self._method)
        if expect is not None:
            self.coordinator.remember("windows", expect)
            self.coordinator.async_update_listeners()


class LeapmotorRefreshButton(LeapmotorEntity, ButtonEntity):
    """手动刷新时绕过驻车照片和里程能耗的节流。"""

    _attr_name = "刷新车况"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: LeapmotorCoordinator) -> None:
        super().__init__(coordinator, "refresh_state")

    async def async_press(self) -> None:
        self.coordinator.force_photo_refresh()
        await self.coordinator.async_request_refresh()

