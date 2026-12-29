"""Select 平台：每个插座的 On / Off / Auto 模式选择，以及盐氯机的选择项。

Auto 模式把插座交还给设备内置定时器（等同于 App 里的「关」）；
On/Off 是强制通电/断电。插座实体同样是动态补建的。
"""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .chlorinator import chlor_selects
from .coordinator import PoolIQCoordinator
from .entity import PoolIQSocketEntity, socket_display_name

# HA 显示名 → 写入设备的 SW 值；REVERSE 是反向映射
OPTIONS = {"On": "ON", "Off": "OFF", "Auto": "AUTO"}
REVERSE = {v: k for k, v in OPTIONS.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PoolIQCoordinator = hass.data[DOMAIN][entry.entry_id]
    # 盐氯机的选择器（电源模式、定时周期、工作模式等）
    async_add_entities(chlor_selects(coordinator))
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        new = [s for s in sorted(coordinator.sockets) if s not in known]
        if new:
            known.update(new)
            async_add_entities(PoolIQSocketMode(coordinator, s) for s in new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class PoolIQSocketMode(PoolIQSocketEntity, SelectEntity):
    """插座模式选择；Auto 把插座交还给内置定时器。"""

    _attr_options = list(OPTIONS)
    _attr_icon = "mdi:timer-cog-outline"
    _attr_entity_category = EntityCategory.CONFIG  # 归入「配置」类，不占主状态区

    def __init__(self, coordinator: PoolIQCoordinator, socket: str) -> None:
        super().__init__(coordinator, socket, "mode")
        self._attr_name = f"{socket_display_name(coordinator, socket)} mode"

    @property
    def current_option(self) -> str | None:
        return REVERSE.get(str(self._fields.get("SW", "")).upper())

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_socket(self._socket, OPTIONS[option])
