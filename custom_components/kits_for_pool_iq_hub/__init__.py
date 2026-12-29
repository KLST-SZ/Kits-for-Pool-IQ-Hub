"""Pool IQ 集成的入口。

Home Assistant 加载本集成时的生命周期：
1. 首次添加/配置变更时调用 async_migrate_entry 迁移旧配置；
2. 每个配置条目（一个设备）加载时调用 async_setup_entry：
   创建 API 客户端 → 创建数据协调器(coordinator) → 建立实时推送(push) →
   转发给各平台(sensor/switch/...)生成实体 → 注册侧边栏面板；
3. 卸载/删除配置条目时调用 async_unload_entry 做清理。
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import SOURCE_DISCOVERY, ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PoolIQClient, PoolIQError
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_HOST,
    CONF_SCAN_INTERVAL,
    CONF_SHOW_PANEL,
    CONF_THIRD_SESSION,
    DEFAULT_HOST,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OLD_DEFAULT_SCAN_INTERVAL,
    PLATFORMS,
)

_LOGGER = logging.getLogger(__name__)
SERVICE_SYNC_DEVICES = "sync_devices"
from .coordinator import PoolIQCoordinator
from .push import PoolIQPush
from .panel import async_maybe_remove_panel, async_setup_panel
from .share import async_register_share_view


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """集成首次加载时注册分享凭证端点与服务，HA 启动后同步一次设备列表。"""
    async_register_share_view(hass)

    async def _sync(_call: ServiceCall) -> None:
        await async_discover_new_devices(hass)

    hass.services.async_register(DOMAIN, SERVICE_SYNC_DEVICES, _sync)

    async def _on_started(_event: object) -> None:
        await async_discover_new_devices(hass)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """配置迁移：旧默认轮询间隔升级为 30 秒；移除旧邮箱/密码，等待重新分享凭证。

    旧条目（minor_version < 3）仅含邮箱/密码，无法再自动登录，需用户从配套 App
    重新分享一次链接；share 端点会按设备 MAC 原地更新这些条目的 third_session。
    """
    if entry.version == 1 and entry.minor_version < 3:
        data = dict(entry.data)
        had_password = "password" in data
        data.pop("username", None)
        data.pop("password", None)
        options = dict(entry.options)
        if options.get(CONF_SCAN_INTERVAL, OLD_DEFAULT_SCAN_INTERVAL) == OLD_DEFAULT_SCAN_INTERVAL:
            options[CONF_SCAN_INTERVAL] = DEFAULT_SCAN_INTERVAL
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=3
        )
        if had_password and not data.get(CONF_THIRD_SESSION):
            _LOGGER.warning(
                "Pool IQ entry %s needs a fresh credential: open the share link from the app",
                entry.entry_id,
            )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """按一个配置条目（即一台设备）完成集成的初始化。"""
    data = entry.data
    token = data.get(CONF_THIRD_SESSION)
    if not token:
        # 旧版迁移后尚未重新分享凭证：安静跳过，share 端点更新后会触发 reload
        _LOGGER.warning(
            "Pool IQ entry %s has no credential; open the share link from the app",
            entry.entry_id,
        )
        return False

    # 复用 Home Assistant 统一的 aiohttp 会话，不要自己新建
    session = async_get_clientsession(hass)

    # 1) 创建该设备的云端 API 客户端（纯 thirdSession 模式）
    client = PoolIQClient(
        session=session,
        host=data.get(CONF_HOST, DEFAULT_HOST),
        device_id=data[CONF_DEVICE_ID],
        token=token,
    )

    # 旧条目可能没保存 device_name：按 MAC 从设备列表补一次，写入后不再重复请求
    if CONF_DEVICE_NAME not in data:
        try:
            devices = await client.async_device_list()
            mac = data[CONF_DEVICE_ID]
            dev = next(
                (
                    d for d in devices
                    if isinstance(d, dict)
                    and str(d.get("mac") or d.get("deviceId") or "").strip() == mac
                ),
                None,
            )
            if dev and dev.get("deviceName"):
                hass.config_entries.async_update_entry(
                    entry,
                    data={**data, CONF_DEVICE_NAME: str(dev["deviceName"]).strip()},
                )
                data = entry.data
        except PoolIQError as err:
            _LOGGER.debug("Could not resolve device name for %s: %s", data[CONF_DEVICE_ID], err)

    # 轮询间隔优先取 options（用户在「配置」里改的），其次取 data，最后用默认值
    scan_interval = entry.options.get(
        CONF_SCAN_INTERVAL, data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    )

    # 2) 清理旧版本遗留下来的、已被新实体替代的实体（见文件末尾 _REPLACED）
    _remove_replaced_entities(hass, entry, client.device_id)

    # 3) 启动 WebSocket 实时推送：把消息交给 coordinator.handle_push 处理，
    #    连接状态变化交给 coordinator.push_state 处理。必须先连上通道，
    #    因为新后端的属性读数全部来自实时上报，首次刷新要等首帧到齐。
    coordinator = PoolIQCoordinator(hass, entry, client, scan_interval)
    push = PoolIQPush(session, client, coordinator.handle_push, coordinator.push_state)
    push.start(lambda coro, name: entry.async_create_background_task(hass, coro, name))
    entry.async_on_unload(push.stop)  # 卸载时自动停止推送后台任务

    # 4) 加载缓存/状态并做首次刷新（等待实时通道送达首批属性）
    await coordinator.async_load_cache()
    await coordinator.async_load_state()
    await coordinator.async_config_entry_first_refresh()

    # 把协调器按 entry_id 存起来，供各平台通过 hass.data[DOMAIN][entry.entry_id] 取用
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # 5) 转发到各平台，创建 sensor / switch / select 等实体
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # 配置选项变化时（如轮询间隔）重新加载本条目
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    # 6) 若用户开启了侧边栏面板，则注册“Kits for Pool IQ Hub”页面
    if entry.options.get(CONF_SHOW_PANEL, True):
        await async_setup_panel(hass)
    return True


async def async_discover_new_devices(hass: HomeAssistant) -> None:
    """调云端接口同步设备列表：新增云端出现的设备、移除云端已删除的设备。"""
    entries = list(hass.config_entries.async_entries(DOMAIN))
    # 复用任一已加载条目的凭据登录
    source = next(
        (e for e in entries if e.state is ConfigEntryState.LOADED), None
    )
    if source is None:
        return
    token = source.data.get(CONF_THIRD_SESSION)
    if not token:
        return
    client = PoolIQClient(
        session=async_get_clientsession(hass),
        host=source.data.get(CONF_HOST, DEFAULT_HOST),
        device_id="",
        token=token,
    )
    try:
        devices = await client.async_device_list()
    except PoolIQError as err:
        _LOGGER.debug("Device list refresh failed: %s", err)
        return

    # 云端现有设备（MAC -> 设备信息）
    cloud: dict[str, dict] = {}
    for dev in devices:
        mac = str(dev.get("mac") or dev.get("deviceId") or "").strip()
        if mac:
            cloud[mac] = dev
    if not cloud:
        # 云端返回空列表可能是临时故障，不删除任何本地条目以免误删
        return

    # 本地已配置条目（MAC -> 条目）
    local: dict[str, ConfigEntry] = {}
    for entry in entries:
        mac = str(entry.unique_id or entry.data.get(CONF_DEVICE_ID) or "").strip()
        if mac:
            local[mac] = entry

    # 1) 云端有、本地没有：自动创建条目并等待其加载完成（刷新页面立即生效）
    for mac, dev in cloud.items():
        if mac in local:
            continue
        _LOGGER.info("Pool IQ discovered new device %s", mac)
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DISCOVERY},
            data={
                CONF_DEVICE_ID: mac,
                CONF_DEVICE_NAME: dev.get("deviceName"),
                CONF_HOST: source.data.get(CONF_HOST, DEFAULT_HOST),
                CONF_THIRD_SESSION: token,
            },
        )

    # 2) 本地有、云端已删除：移除对应配置条目
    for mac, entry in local.items():
        if mac in cloud:
            continue
        _LOGGER.info("Pool IQ device %s removed on cloud, deleting config entry", mac)
        await hass.config_entries.async_remove(entry.entry_id)

    # 通知侧边栏面板重新拉取设备列表（新增/删除已生效）
    hass.bus.async_fire(f"{DOMAIN}_devices_changed")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载一个配置条目：卸载所有平台、移除协调器、必要时移除侧边栏面板。"""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        async_maybe_remove_panel(hass, entry.entry_id)
    return unload_ok


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """选项变更时重载配置条目，使新的轮询间隔等设置生效。"""
    await hass.config_entries.async_reload(entry.entry_id)


# 旧版本实体（已替换为新实体）：
# winter/spa 开关 -> Work mode 选择器；internal_temperature -> power_pack_temp；
# pH dose 设置 -> pH2 prime amount + Start pH dose 按钮。
# 这些 unique_id 后缀在新版本中不再使用，需要主动从实体注册表删除，避免残留僵尸实体。
_REPLACED = ("WinterMode_ctl", "SpaMode_ctl", "internal_temperature", "pHRunAtDose_ctl")


def _remove_replaced_entities(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> None:
    """从实体注册表删除本设备已被替代的旧实体。"""
    registry = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
        if ent.unique_id in {f"{device_id}_{key}" for key in _REPLACED}:
            registry.async_remove(ent.entity_id)
