"""Number 平台：盐氯机的输出与投药数值设置。

本平台本身很薄，真正的实体定义都在 chlorinator.py 的 chlor_numbers() 里，
这里只负责把工厂函数生成的实体注册进 Home Assistant。
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .chlorinator import chlor_numbers
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    # 从 hass.data 取出该配置条目对应的协调器，交给工厂函数生成实体列表
    async_add_entities(chlor_numbers(hass.data[DOMAIN][entry.entry_id]))
