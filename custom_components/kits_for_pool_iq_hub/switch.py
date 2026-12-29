"""Switch 平台：每个控制器插座一个开关，另外包含盐氯机的 pH 投药开关。

插座开关是「强制开/关」：on 发送 SW=ON，off 发送 SW=OFF；
想让插座回到内置定时（Auto），请使用 select 平台的模式选择器。

插座实体不是一次性创建的：设备只有在上报插座状态后，我们才知道有哪些插座，
因此这里注册了一个监听器，协调器每发现新插座就动态补建实体。
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .chlorinator import chlor_switches
from .coordinator import PoolIQCoordinator
from .entity import PoolIQSocketEntity, socket_display_name, socket_is_on

# 按插座名称关键字推断图标
ICONS = {
    "light": "mdi:lightbulb",
    "blower": "mdi:weather-windy",
    "pump": "mdi:pump",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PoolIQCoordinator = hass.data[DOMAIN][entry.entry_id]
    # 先加盐氯机的 pH 投药开关（若设备支持）
    async_add_entities(chlor_switches(coordinator))
    known: set[str] = set()  # 已创建实体的插座集合，避免重复创建

    @callback
    def _add_new() -> None:
        """协调器数据变化时，为尚未建实体的插座补建开关。"""
        new = [s for s in sorted(coordinator.sockets) if s not in known]
        if new:
            known.update(new)
            async_add_entities(PoolIQSocketSwitch(coordinator, s) for s in new)

    _add_new()
    # 注册监听器，并在条目卸载时自动取消
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class PoolIQSocketSwitch(PoolIQSocketEntity, SwitchEntity):
    """强制开（SW=ON）/ 强制关（SW=OFF）；Auto 请改用模式选择器。"""

    def __init__(self, coordinator: PoolIQCoordinator, socket: str) -> None:
        super().__init__(coordinator, socket, "switch")
        self._attr_name = socket_display_name(coordinator, socket)
        lowered = self._attr_name.lower()
        self._attr_icon = next(
            (icon for word, icon in ICONS.items() if word in lowered), "mdi:power-socket-au"
        )

    @property
    def is_on(self) -> bool | None:
        # 用 entity.py 的解析函数综合 SW 与定时判断「此刻是否通电」
        return socket_is_on(self._fields)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_socket(self._socket, "ON")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_socket(self._socket, "OFF")
