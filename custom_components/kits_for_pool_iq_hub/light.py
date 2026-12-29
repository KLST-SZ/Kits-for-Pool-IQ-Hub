"""Light 平台：控制器插座上设置为「灯」的设备，支持颜色与灯光秀。

判断一个插座是不是灯：设备上报的 manufacturer 字段是灯类型（在 Pool IQ Hub
App 里选的 "light type"）。有已知颜色表的灯类型把颜色/灯光秀作为 effect 暴露；
其他灯类型暂只支持开关。

与 switch.py 一样，灯实体也是根据协调器数据动态补建的。
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_EFFECT,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LIGHT_PROFILES, LIGHT_TYPE_NAMES
from .coordinator import PoolIQCoordinator
from .entity import PoolIQSocketEntity, socket_display_name, socket_is_on


def light_type(fields: dict[str, str]) -> str | None:
    """返回插座的灯类型编码；不是灯时返回 None。"""
    kind = str(fields.get("manufacturer", "")).upper()
    if not kind or kind in ("SINGLE_COLOUR", "NONE", "NULL"):
        return None
    return kind


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PoolIQCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        # 只为「尚未建实体 且 是灯类型」的插座创建灯实体
        new = [
            s for s in sorted(coordinator.sockets)
            if s not in known and light_type(coordinator.sockets[s].get("fields") or {})
        ]
        if new:
            known.update(new)
            async_add_entities(PoolIQLight(coordinator, s) for s in new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class PoolIQLight(PoolIQSocketEntity, LightEntity):
    """开关控制，以及该灯类型自带的颜色/灯光秀（作为 effect）。"""

    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_icon = "mdi:lightbulb"

    def __init__(self, coordinator: PoolIQCoordinator, socket: str) -> None:
        super().__init__(coordinator, socket, "light")
        self._attr_name = socket_display_name(coordinator, socket)

    @property
    def _profile(self) -> dict[str, str]:
        """当前灯类型的颜色/灯光秀编码表；未知类型返回空字典。"""
        return LIGHT_PROFILES.get(light_type(self._fields) or "", {})

    @property
    def supported_features(self) -> LightEntityFeature:
        # 有颜色表才支持 EFFECT 特性
        return LightEntityFeature.EFFECT if self._profile else LightEntityFeature(0)

    @property
    def effect_list(self) -> list[str] | None:
        return list(self._profile.values()) or None

    @property
    def effect(self) -> str | None:
        # 插座上报的 color 编码 → 对应的效果名
        return self._profile.get(str(self._fields.get("color", "")).upper())

    @property
    def is_on(self) -> bool | None:
        return socket_is_on(self._fields)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = super().extra_state_attributes
        kind = light_type(self._fields)
        attrs["light_type"] = LIGHT_TYPE_NAMES.get(kind or "", kind)
        attrs["colour_control"] = bool(self._profile)
        return attrs

    async def async_turn_on(self, **kwargs: Any) -> None:
        effect = kwargs.get(ATTR_EFFECT)
        if effect is not None and self._profile:
            # 反向查找效果名对应的设备编码
            code = next((c for c, name in self._profile.items() if name == effect), None)
            if code is None:
                raise ValueError(f"Unknown colour or show: {effect}")
            await self.coordinator.async_set_light_color(self._socket, code)
            return
        await self.coordinator.async_set_socket(self._socket, "ON")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_socket(self._socket, "OFF")
