"""实体基类。"""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import LeapmotorCoordinator


class LeapmotorEntity(CoordinatorEntity[LeapmotorCoordinator]):
    """同一辆车的所有实体共用一个 HA 设备。"""

    _attr_has_entity_name = True

    def __init__(self, coordinator: LeapmotorCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.vin}_{key}"
        # 卡片按设备和 translation_key 识别实体，避免依赖可变的本地化名称。
        self._attr_translation_key = key

    @property
    def device_info(self) -> DeviceInfo:
        v = self.coordinator.vehicle
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.vin)},
            manufacturer="Leapmotor",
            name=f"零跑 {v.car_type if v else ''} {self.coordinator.vin[-6:]}".strip(),
            model=(v.car_type if v else None),
            serial_number=self.coordinator.vin,
            configuration_url="https://github.com/MiRaToo/ha-leapmotor-cn",
        )
