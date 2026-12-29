"""BinarySensor 平台：开/关型的二值传感器（如盐氯机水泵是否运行）。"""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PoolIQCoordinator
from .entity import PoolIQEntity, device_info


@dataclass(frozen=True, kw_only=True)
class PoolIQBinaryDescription(BinarySensorEntityDescription):
    """二值传感器描述：on_value 表示「开」时设备上报的值。"""

    on_value: str = "ON"


BINARY_SENSORS: tuple[PoolIQBinaryDescription, ...] = (
    PoolIQBinaryDescription(
        key="PumpStatus",
        name="Chlorinator pump",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:pump",
    ),
    PoolIQBinaryDescription(
        key="pHStatus",
        name="pH dosing pump",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:pump",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PoolIQCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [PoolIQOnlineSensor(coordinator)]
    entities.extend(PoolIQBinarySensor(coordinator, desc) for desc in BINARY_SENSORS)
    async_add_entities(entities)


class PoolIQOnlineSensor(CoordinatorEntity[PoolIQCoordinator], BinarySensorEntity):
    """设备在线状态（来自云端设备列表 status："01"=在线）。"""

    _attr_has_entity_name = True
    _attr_name = "Online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:lan-connect"

    def __init__(self, coordinator: PoolIQCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.client.device_id}_online"
        self._attr_device_info = device_info(coordinator)

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.device_online

    @property
    def available(self) -> bool:
        # 云端状态未知时仍显示 unknown，而不是整块不可用
        return True


class PoolIQBinarySensor(PoolIQEntity, BinarySensorEntity):
    """由某个二值属性驱动的传感器：上报值等于 on_value 即为 on。"""

    entity_description: PoolIQBinaryDescription

    def __init__(
        self, coordinator: PoolIQCoordinator, description: PoolIQBinaryDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        value = self._prop_value(self.entity_description.key)
        if value is None:
            return None
        return str(value).upper() == self.entity_description.on_value.upper()
