"""实体基类与插座状态解析工具。

所有实体都继承自这里的 PoolIQEntity / PoolIQSocketEntity，共享：
- 设备信息（HA 设备页上显示的名称、型号、固件版本）；
- unique_id 的命名规则（"<device_id>_<key>"）；
- 从协调器读取属性值的辅助方法。

下半部分是插座状态解析：把插座上报的 "SW=...&T1_On=..." 参数串翻译成
「当前是否通电」「定时窗口」等可直接被实体使用的信息。
"""
from __future__ import annotations

from datetime import datetime, time
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_DEVICE_NAME, DOMAIN
from .coordinator import PoolIQCoordinator


def device_info(coordinator: PoolIQCoordinator) -> DeviceInfo:
    """设备名称优先取云端设备列表中的 deviceName，缺失时按上报属性推断型号。

    判断依据（仅用于型号）：
    - 有 OutputSetPoint（输出设定值）→ 盐氯机；
    - 否则有插座上报 → 控制器主机；
    - 都没有 → 通用 Pool IQ 设备。
    """
    props = (coordinator.data or {}).get("properties") or {}
    sw = (props.get("software_ver") or {}).get("value")
    if "OutputSetPoint" in props:  # 有盐池（盐氯机）
        name, model = "Pool IQ Chlorinator", "Salt chlorinator"
    elif coordinator.sockets:  # 上报了可切换插座
        name, model = "Pool IQ Controller", "Controller hub"
    else:
        name, model = "Pool IQ Device", "Pool IQ Hub device"
    # 云端设备列表里的 deviceName 作为设备名（如 c312、13f2）
    cloud_name = coordinator.entry.data.get(CONF_DEVICE_NAME)
    if cloud_name:
        name = str(cloud_name).strip() or name
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.client.device_id)},  # 设备唯一标识
        name=name,
        manufacturer="Pool IQ Hub",
        model=model,
        sw_version=sw,
    )


class PoolIQEntity(CoordinatorEntity[PoolIQCoordinator]):
    """由一个设备属性（property）驱动的实体基类。"""

    _attr_has_entity_name = True  # 实体名自动带上设备名前缀

    def __init__(self, coordinator: PoolIQCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{coordinator.client.device_id}_{key}"
        self._attr_device_info = device_info(coordinator)

    def _prop(self, key: str) -> dict[str, Any] | None:
        """取某个属性的完整数据项（含 value / numberValue / timestamp）。"""
        props = (self.coordinator.data or {}).get("properties") or {}
        return props.get(key)

    def _prop_value(self, key: str) -> Any | None:
        """只取某个属性的 value 字段。"""
        item = self._prop(key)
        return None if item is None else item.get("value")


# ---------------------------------------------------------------- 插座相关

# 定时循环模式对应一个周期内包含的定时段数量
_CYCLE_COUNT = {"SINGLE_CYCLE": 1, "DOUBLE_CYCLE": 2}


def pretty_socket_name(raw: str | None, socket: str) -> str:
    """把上报的插座名（如 "Pool_Light"）美化成 "Pool Light"；无名字则用插座编号。"""
    if not raw or raw.lower() in ("none", "null"):
        return f"Socket {socket[6:]}"
    return raw.replace("_", " ").strip().title()


def socket_display_name(coordinator: PoolIQCoordinator, socket: str) -> str:
    """插座显示名；若两个插座重名，则附加 "(socket N)" 加以区分。"""
    sockets = coordinator.sockets
    name = pretty_socket_name(sockets.get(socket, {}).get("fields", {}).get("name"), socket)
    same = [
        s for s, v in sockets.items()
        if pretty_socket_name(v.get("fields", {}).get("name"), s) == name
    ]
    return f"{name} (socket {socket[6:]})" if len(same) > 1 else name


def _parse_hhmm(value: str | None) -> time | None:
    """把 "HH:MM" 字符串解析成 time 对象；无效返回 None。"""
    try:
        hh, mm = str(value).split(":")
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


def active_timers(fields: dict[str, str]) -> list[tuple[time, time]]:
    """根据插座上报的 T1_On/T1_Off ... 字段算出所有定时的 (开启, 关闭) 时间段。"""
    count = _CYCLE_COUNT.get(str(fields.get("TimerMode", "")).upper(), 4)
    windows = []
    for i in range(1, count + 1):
        on, off = _parse_hhmm(fields.get(f"T{i}_On")), _parse_hhmm(fields.get(f"T{i}_Off"))
        if on is not None and off is not None and on != off:
            windows.append((on, off))
    return windows


def timer_says_on(fields: dict[str, str], now: datetime | None = None) -> bool:
    """按当前时刻判断定时器是否应使插座通电（含跨午夜的时间窗）。"""
    current = (now or dt_util.now()).time()
    for on, off in active_timers(fields):
        if on < off and on <= current < off:
            return True
        if on > off and (current >= on or current < off):  # 时间窗跨越午夜
            return True
    return False


def socket_is_on(fields: dict[str, str]) -> bool | None:
    """综合 SW 模式与定时器，估计插座此刻是否通电；无法确定返回 None。"""
    sw = str(fields.get("SW", "")).upper()
    if sw == "ON":
        return True
    if sw == "OFF":
        return False
    if sw == "AUTO":
        # AUTO 下先看一次性开关 onceSw，再看定时器窗口
        if str(fields.get("oncesw", "")).upper() == "ON":
            return True
        return timer_says_on(fields)
    return None


class PoolIQSocketEntity(CoordinatorEntity[PoolIQCoordinator]):
    """由某个 SOCKETn 驱动的实体基类（开关、模式选择、灯共用）。"""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PoolIQCoordinator, socket: str, suffix: str) -> None:
        super().__init__(coordinator)
        self._socket = socket
        self._attr_unique_id = f"{coordinator.client.device_id}_{socket.lower()}_{suffix}"
        self._attr_device_info = device_info(coordinator)

    @property
    def _fields(self) -> dict[str, str]:
        """当前插座上报的字段字典（SW、name、定时等）。"""
        return (self.coordinator.sockets.get(self._socket) or {}).get("fields") or {}

    @property
    def available(self) -> bool:
        # 只有收到过 SW 字段才算可用，否则实体显示 unavailable
        return super().available and bool(self._fields.get("SW"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加状态属性：插座号、当前模式、定时模式、定时窗口、上报的原始名称。"""
        f = self._fields
        return {
            "socket": self._socket,
            "mode": f.get("SW"),
            "timer_mode": f.get("TimerMode"),
            "timers": [f"{a:%H:%M}-{b:%H:%M}" for a, b in active_timers(f)],
            "reported_name": f.get("name"),
        }
