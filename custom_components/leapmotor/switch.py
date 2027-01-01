"""车辆设备与充电开关。"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.switch import SwitchEntity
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
        # 子账号无法获得哨兵模式权限，故不注册该开关。
        LeapmotorSimpleSwitch(c, "trunk", "后备箱", method="trunk",
                              signals=("trunk_open",), icon="mdi:car-door"),
        LeapmotorSimpleSwitch(c, "sunshade", "遮阳帘", method="sunshade",
                              signals=("sunshade_percent",), icon="mdi:window-shutter"),
        LeapmotorSimpleSwitch(c, "steering_heat", "方向盘加热", method="steering_heat",
                              # 1816 是开关位，剩余时间 1624 在关闭时也可能为 15。
                              signals=("steering_wheel_heating",), icon="mdi:steering"),
        LeapmotorSimpleSwitch(c, "mirror_heat", "后视镜加热", method="mirror_heat",
                              signals=("mirror_heat_left", "mirror_heat_right"),
                              icon="mdi:car-side"),
        LeapmotorSimpleSwitch(c, "healthy_charge", "健康充电", method="healthy_charging",
                              signals=("healthy_charging",), icon="mdi:battery-heart-variant"),
        LeapmotorChargeScheduleSwitch(c),
    ])


class LeapmotorSimpleSwitch(LeapmotorEntity, SwitchEntity):
    """车端信号缺失时回退到假定状态，任一侧后视镜加热即视为开启。"""

    def __init__(self, coordinator: LeapmotorCoordinator, key: str, name: str,
                 method: str, signals: tuple[str, ...] = (), icon: str = "",
                 enabled_default: bool = True) -> None:
        super().__init__(coordinator, key)
        self._attr_name = name
        self._method = method
        self._signals = signals
        if icon:
            self._attr_icon = icon
        self._attr_entity_registry_enabled_default = enabled_default

    @property
    def _real(self) -> bool | None:
        remembered = self.coordinator.recall(self._method)
        if remembered is not None:
            return bool(remembered)
        st = self.coordinator.car_state
        if st is None or not self._signals:
            return None
        from .capabilities import control_values
        return control_values(st).get(self._method)

    @property
    def is_on(self) -> bool | None:
        real = self._real
        return real if real is not None else self._attr_is_on

    @property
    def assumed_state(self) -> bool:
        return self._real is None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self.coordinator.car_state
        actual = None
        if st is not None and self._signals:
            from .capabilities import control_values
            actual = control_values(st).get(self._method)
        pending = self.coordinator.confirmation_pending(
            self._method, actual, st.collect_time if st else 0)
        return {"pending_confirmation": pending,
                "confirmation_status": "pending" if pending else
                self.coordinator.overrides.confirmation_result(self._method) or "idle"}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_call(self._method, on=True)
        self._attr_is_on = True
        self.coordinator.remember(self._method, True)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_call(self._method, on=False)
        self._attr_is_on = False
        self.coordinator.remember(self._method, False)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()


class LeapmotorChargeScheduleSwitch(LeapmotorEntity, SwitchEntity):
    """预约充电开关(cmdId 190 的 chargeEnable, 其它字段沿用当前计划)。"""

    _attr_name = "预约充电"

    def __init__(self, coordinator: LeapmotorCoordinator) -> None:
        super().__init__(coordinator, "charge_book")

    @property
    def is_on(self) -> bool | None:
        plan = (self.coordinator.data or {}).get("charge_plan") or {}
        if not plan:
            return None
        return str(plan.get("isEnable", "0")) == "1"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pending = getattr(self.coordinator, "_charge_plan_hold", {}).get("isEnable")
        return {"pending_confirmation": bool(pending and time.time() < pending[1])}

    async def async_turn_on(self, **kwargs: Any) -> None:
        resp = await self.coordinator.async_call("set_charge_plan", enable=1)
        if isinstance(resp, dict) and resp.get("code") == 0:
            self.coordinator.set_charge_plan_cache("isEnable", 1)
            await self.coordinator.async_request_refresh()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        resp = await self.coordinator.async_call("set_charge_plan", enable=0)
        if isinstance(resp, dict) and resp.get("code") == 0:
            self.coordinator.set_charge_plan_cache("isEnable", 0)
            await self.coordinator.async_request_refresh()
        self.async_write_ha_state()
