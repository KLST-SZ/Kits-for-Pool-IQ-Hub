"""侧边栏面板（Kits for Pool IQ Hub）及其 WebSocket 接口。

负责三件事：
1. 注册静态前端文件（frontend/kits_for_pool_iq_hub-panel.js）和侧边栏入口；
2. 提供 "kits_for_pool_iq_hub/devices" WebSocket 命令，把「已配置的设备 + 各设备对应的实体 ID」
   打包返回给前端；
3. 当最后一个设备条目被卸载时，移除侧边栏入口。

前端页面本身不直接调云端 API，而是通过 HA 的实体服务（switch.toggle 等）来控制设备。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import CONF_SHOW_PANEL, DOMAIN, VERSION
from .coordinator import PoolIQCoordinator

PANEL_URL_PATH = "kits_for_pool_iq_hub"          # 侧边栏页面路径 /kits_for_pool_iq_hub
PANEL_COMPONENT = "kits-for-pool-iq-hub-panel"   # 前端 Web Component 标签名
STATIC_URL = "/kits_for_pool_iq_hub_static"      # 静态资源 URL 前缀
_DATA = f"{DOMAIN}_panel"          # 存在 hass.data 中记录面板注册状态

# 实体 unique_id 后缀 → 面板中使用的角色名（readings 字典的键）
# 每个实体创建时 unique_id = "<device_id>_<后缀>"，这里把后缀映射成面板认识的语义名
READING_KEYS = {
    "online": "online",
    "WaterTemp": "temp_a",
    "WaterTempB": "temp_b",
    "SaltLevel": "salt",
    "ActualOutput": "output",
    "OutputSetPoint": "setpoint",
    "ChlorineProduction": "chlorine",
    "CellStatus": "cell",
    "WorkMode": "work_mode",
    "PowerMode": "power_mode",
    "Fault": "fault",
    "PumpStatus": "pump",
    # 盐氯机专用
    "SpecMode": "special",
    "power_pack_temp": "power_pack",
    "boost_ends": "boost_ends",
    "boost_hours": "boost_hours",
    "fault_status": "fault_text",
    "SaltTestResult": "salt_test_result",
    "PowerMode_ctl": "mode",
    "OutputSetPoint_ctl": "setpoint",
    "WorkMode_ctl": "work_mode_ctl",
    "pHStatus": "ph_status",
    "pHRunLeft": "ph_left",
    "pHRunForPerDay_ctl": "ph_runtime",
    "ph_amount": "ph_amount",
    "ph_start": "ph_start",
    "ph_stop": "ph_stop",
    "pHSwitch_ctl": "ph",
    "boost_start": "boost_start",
    "boost_stop": "boost_stop",
    "salt_test": "salt_test",
}


async def async_setup_panel(hass: HomeAssistant) -> None:
    """注册静态文件、WebSocket 命令和侧边栏面板（全局只做一次）。"""
    state = hass.data.setdefault(_DATA, {"static": False, "panel": False})

    if not state["static"]:
        # 静态目录不缓存，方便开发时改前端 JS 后强刷即可生效
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    STATIC_URL, str(Path(__file__).parent / "frontend"), cache_headers=False
                )
            ]
        )
        websocket_api.async_register_command(hass, ws_list_devices)
        websocket_api.async_register_command(hass, ws_trigger_report)
        state["static"] = True

    if not state["panel"]:
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_URL_PATH,
            webcomponent_name=PANEL_COMPONENT,
            module_url=f"{STATIC_URL}/kits_for_pool_iq_hub-panel.js?v={VERSION}",  # 版本号用于破浏览器缓存
            sidebar_title="Kits for Pool IQ Hub",
            sidebar_icon="mdi:pool",
            require_admin=False,
            config={},
        )
        state["panel"] = True


@callback
def async_maybe_remove_panel(hass: HomeAssistant, unloading_entry_id: str) -> None:
    """卸载某个条目时，若已无其他仍加载且想显示面板的条目，则移除侧边栏入口。"""
    state = hass.data.get(_DATA)
    if not state or not state["panel"]:
        return
    still_wanted = any(
        e.entry_id != unloading_entry_id
        and e.state is ConfigEntryState.LOADED
        and e.options.get(CONF_SHOW_PANEL, True)
        for e in hass.config_entries.async_entries(DOMAIN)
    )
    if not still_wanted:
        frontend.async_remove_panel(hass, PANEL_URL_PATH)
        state["panel"] = False


@websocket_api.websocket_command(
    {
        vol.Required("type"): "kits_for_pool_iq_hub/devices",
        vol.Optional("discover", default=False): bool,
    }
)
@callback
def ws_list_devices(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """前端调用 "kits_for_pool_iq_hub/devices" 时返回所有已配置设备及其对应实体 ID。

    遍历每个配置条目，从实体注册表按 unique_id 前缀匹配出读数实体和插座实体，
    组装成 {"version": ..., "devices": [...]} 返回。
    """
    # 仅打开面板时（discover=True）：后台同步云端设备列表（新增/移除）。
    # 同步可能触发条目 setup/删除，不能在此命令内 await，否则命令会被阻塞、前端卡在 Loading。
    # 同步引起的实体变化会经 entity_registry_updated 事件让前端自动重新拉取。
    if msg.get("discover"):
        from . import async_discover_new_devices

        hass.async_create_task(async_discover_new_devices(hass))

    registry = er.async_get(hass)
    devices = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if coordinator is None:
            continue
        pooliq_id = coordinator.client.device_id
        prefix = f"{pooliq_id}_"  # 该设备所有实体 unique_id 的公共前缀
        readings: dict[str, str] = {}
        sockets: dict[str, dict[str, Any]] = {}
        ha_device_id = None

        for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
            if ent.disabled_by is not None or not ent.unique_id.startswith(prefix):
                continue
            ha_device_id = ha_device_id or ent.device_id
            key = ent.unique_id[len(prefix):]  # 去掉前缀，得到实体后缀
            if key in READING_KEYS:
                readings[READING_KEYS[key]] = ent.entity_id
                continue
            # 插座实体的 unique_id 形如 "<id>_socket2_switch/mode/light"
            if key.startswith("socket") and "_" in key:
                sock, kind = key.split("_", 1)
                if kind in ("switch", "mode", "light"):
                    item = sockets.setdefault(sock.upper(), {"socket": sock.upper()})
                    item[kind] = ent.entity_id

        props = (coordinator.data or {}).get("properties") or {}
        devices.append(
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "device_id": ha_device_id,
                "sw_version": (props.get("software_ver") or {}).get("value"),
                "last_update_success": coordinator.last_update_success,
                "online": coordinator.device_online,
                "status": coordinator.device_status,
                "readings": readings,
                "sockets": sorted(
                    sockets.values(), key=lambda s: int(s["socket"][6:] or 0)
                ),  # 按插座编号排序
            }
        )
    connection.send_result(msg["id"], {"version": VERSION, "devices": devices})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "kits_for_pool_iq_hub/trigger_report",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_trigger_report(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """请求在线设备立即上报一次（在线才下发 triggerReport）。"""
    entry_id = msg.get("entry_id")
    coordinators: list[PoolIQCoordinator] = []
    if entry_id:
        coord = hass.data.get(DOMAIN, {}).get(entry_id)
        if coord is not None:
            coordinators.append(coord)
    else:
        coordinators = list(hass.data.get(DOMAIN, {}).values())

    triggered = []
    for coord in coordinators:
        if await coord.async_refresh_online_status() is True:
            await coord.async_trigger_report_if_online(force=True)
            triggered.append(coord.client.device_id)
    connection.send_result(msg["id"], {"triggered": triggered})

