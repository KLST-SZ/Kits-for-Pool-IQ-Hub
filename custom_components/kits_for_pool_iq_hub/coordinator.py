"""数据协调器（DataUpdateCoordinator）：整个集成的中枢。

职责：
1. 定期轮询设备最新属性与插座状态（_async_update_data）；
2. 接收 WebSocket 实时推送并立即应用到状态（handle_push）；
3. 实现「乐观更新 + 防回弹」：从 HA 下发命令后先立刻显示新值，
   直到设备上报确认或超时才放弃，避免云端旧消息把界面值弹回去；
4. 自适应轮询频率：平时按用户设定间隔，命令下发后短暂加速，
   实时通道通畅时降低为兜底频率，设备自行过渡（如冲洗、盐测）时适当加密；
5. 维护增压倒计时、盐度测试结果、插座缓存等需要在重启后保留的状态。

对上层（各平台实体）来说，只需读取 coordinator.data：
  data = {"properties": {属性名: 属性项}, "sockets": {"SOCKET2": {"ts", "fields"}}}
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from urllib.parse import parse_qsl

from .api import SOCKET_KEYS, PoolIQAuthError, PoolIQClient, PoolIQConnectionError, PoolIQError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
CONFIRM_DELAY = 4  # 下发命令后第一次复查前的等待秒数
# 命令下发后快速轮询，因为设备需要时间执行：盐氯机先冲洗约 16 秒，再花约 15 秒爬升输出
FAST_INTERVAL = timedelta(seconds=5)
FAST_WINDOW = 90  # 每次命令后保持快速轮询的秒数
# 设备处于自行过渡状态（冲洗、盐测）时每 10 秒查一次，但不超过这个总时长
SETTLING_INTERVAL = timedelta(seconds=10)
SETTLING_MAX = 600
# 实时推送正常时，轮询仅作为安全网
PUSH_FALLBACK_INTERVAL = timedelta(seconds=300)
DEFAULT_BOOST_HOURS = 8
DEFAULT_PH_AMOUNT = 100  # 单位 mL，点「开始投药」时下发的 pH 投药量
PENDING_HOLD = 20  # 对设备尚未确认的改动，最长保持显示多少秒
ONLINE_CHECK_INTERVAL = 60  # 云端在线状态刷新间隔（秒）
TRIGGER_REPORT_MIN_INTERVAL = 10  # 两次 triggerReport 之间的最小间隔（秒）
# 盐氯机不会（可靠地）回传这些设置；取值改为参考云端最新的写入记录
WRITTEN_SETTINGS = (
    "WinterMode", "SpaMode", "pHSwitch", "WinterModeSet", "SpaModeSet",
    "pHRunForPerDay", "pHRunAtDose", "ReriodSet",
)


class PoolIQCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """轮询读数与插座状态，并提供命令下发、状态暂存与实时推送处理。"""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: PoolIQClient,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {client.device_id}",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = client
        self.entry = entry
        self._normal_interval = timedelta(seconds=scan_interval)
        self._fast_until = 0.0            # 快速轮询截止时刻（monotonic 时钟）
        self._settling_since: float | None = None  # 设备开始自行过渡的时刻

        # 乐观更新核心：从 HA 发起的改动先显示，直到设备上报一致的值（确认）
        # 或 PENDING_HOLD 到期才放弃。比较「值」而非「时钟」，这样：
        #   - 迟到的旧上报不会把新改动弹回去；
        #   - 设备没执行的改动也不会一直停在界面上。
        # 结构：属性名 -> (新值, 放弃时刻 monotonic)
        self._pending: dict[str, tuple[Any, float]] = {}
        # 结构：SOCKETn -> ({字段: 值}, 放弃时刻 monotonic)，如 {"SW": "ON", "color": ...}
        self._socket_hold: dict[str, tuple[dict[str, str], float]] = {}
        # 设备原始上报的属性（未叠加暂存的改动）
        self._raw: dict[str, dict[str, Any]] = {}
        self.ph_amount: int = DEFAULT_PH_AMOUNT
        self._salt_test: dict[str, Any] | None = None
        self.push_connected = False
        # 设备在线状态（来自云端 /yt/devices/info 的 status："01"=在线，其余=离线）
        self.device_online: bool | None = None
        self.device_status: str | None = None
        self._last_status_check = 0.0
        self._last_trigger_report = 0.0

        # 增压结束时刻（Unix 秒），从设备的增压屏幕 ("Hour=8&Minute=0&Second=0")
        # 学得，并持久化以跨重启保留
        self.boost_ends: float | None = None
        self._boost_asked = 0.0
        self._state_store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state"
        )
        self._salt_checked = 0.0
        self._was_testing = False

        # 插座只在设备上报变化时才可见，因此把最后一次已知状态缓存在这里并跨重启保存
        self._sockets: dict[str, dict[str, Any]] = {}
        # 从 HA 启动增压时使用的时长（小时），由 number 实体设置
        self.boost_hours: int = DEFAULT_BOOST_HOURS
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.sockets"
        )

    @property
    def sockets(self) -> dict[str, dict[str, Any]]:
        """对外展示的插座状态：设备上报值 + 尚未确认的乐观改动。"""
        if self.data is not None and "sockets" in self.data:
            return self.data["sockets"]
        return self._sockets

    # ------------------------------------------------------ 本地持久化状态

    async def async_load_cache(self) -> None:
        """从本地存储恢复插座的上次已知状态。"""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            for sock, fields in stored.items():
                if isinstance(fields, dict):
                    self._sockets[sock] = {"ts": 0, "fields": fields}

    async def async_load_state(self) -> None:
        """从本地存储恢复增压结束时刻。"""
        stored = await self._state_store.async_load()
        if isinstance(stored, dict) and isinstance(stored.get("boost_ends"), (int, float)):
            self.boost_ends = float(stored["boost_ends"])

    @callback
    def _save_state(self) -> None:
        self._state_store.async_delay_save(lambda: {"boost_ends": self.boost_ends}, 2)

    @callback
    def set_boost(self, ends: float | None) -> None:
        """更新增压结束时刻并持久化；None 表示增压已结束或未运行。"""
        if ends != self.boost_ends:
            self.boost_ends = ends
            self._save_state()

    @callback
    def boost_from_param(self, param: Any) -> bool:
        """从增压屏幕参数 "Hour=..&Minute=..&Second=.." 解析并设置剩余时长。"""
        if not isinstance(param, str) or "Hour=" not in param:
            return False
        fields = dict(parse_qsl(param))
        try:
            secs = int(fields.get("Hour", 0)) * 3600 + int(fields.get("Minute", 0)) * 60 + int(
                fields.get("Second", 0))
        except ValueError:
            return False
        self.set_boost(time.time() + secs if secs > 0 else None)
        return True

    def _inject_boost(self, props: dict[str, Any]) -> dict[str, Any]:
        """把增压结束时刻注入成虚拟属性 BoostEndsAt，并在增压结束时清掉。

        SpecMode 不再是 2（Boost）或倒计时已过 → 认为增压结束。
        """
        spec = str((props.get("SpecMode") or {}).get("value", ""))
        if spec and spec != "2" and self.boost_ends is not None:
            self.set_boost(None)  # 增压结束或被停止
        if self.boost_ends is not None and self.boost_ends < time.time():
            self.set_boost(None)
        props = dict(props)
        if self.boost_ends is not None:
            props["BoostEndsAt"] = {"property": "BoostEndsAt", "value": self.boost_ends}
        else:
            props.pop("BoostEndsAt", None)
        return props

    async def _ask_boost_remaining(self, props: dict[str, Any]) -> None:
        """增压运行中但结束时刻未知（如刚重启）：查询增压屏幕 M4 获取剩余时间。"""
        if str((props.get("SpecMode") or {}).get("value", "")) != "2" or self.boost_ends:
            return
        if time.monotonic() - self._boost_asked < 600:  # 10 分钟内不重复查
            return
        self._boost_asked = time.monotonic()
        try:
            reply = await self.client.async_invoke(
                "optionRequest", {"menu": "M4", "button": "NULL", "param": "NULL"})
        except PoolIQError as err:
            _LOGGER.debug("Boost screen read failed: %s", err)
            return
        for item in reply if isinstance(reply, list) else [reply]:
            if isinstance(item, dict) and self.boost_from_param(item.get("param")):
                return

    @callback
    def _save_cache(self) -> None:
        """延迟把插座状态写入本地存储，避免频繁写盘。"""
        self._store.async_delay_save(
            lambda: {s: v["fields"] for s, v in self._sockets.items()}, 10
        )

    # ------------------------------------------------------ 主轮询

    async def _async_update_data(self) -> dict[str, Any]:
        """HA 定期调用的主刷新函数：拉取属性、插座上报，并做盐氯机补充处理。"""
        if self.data is None:
            # 首次启动：实时通道刚连上，等 subscribe + triggerReport 的全量上报到齐
            for _ in range(20):
                if await self.client.async_get_properties():
                    break
                await asyncio.sleep(0.5)
        try:
            props = await self.client.async_get_properties()
        except PoolIQAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err  # 凭据失效 → HA 触发重新认证
        except PoolIQConnectionError as err:
            raise UpdateFailed(str(err)) from err

        # 定期刷新云端设备在线状态（"01"=在线），供实体与面板显示
        if time.monotonic() - self._last_status_check >= ONLINE_CHECK_INTERVAL:
            await self.async_refresh_online_status()

        chlorinator = "OutputSetPoint" in props
        try:
            if chlorinator and not self._sockets:
                reports = {}  # 盐氯机没有可切换插座
            else:
                # 首次启动且本地无缓存时，往日志更深处翻，找较早的插座上报
                deep = self.data is None and not self._sockets
                reports = await self.client.async_get_socket_reports(deep=deep)
        except PoolIQError as err:
            _LOGGER.debug("Socket report read failed, keeping cached state: %s", err)
            reports = {}

        # 用时间戳更新的上报覆盖缓存中的插座状态
        changed = False
        for sock, rep in reports.items():
            cur = self._sockets.get(sock)
            if cur is None or rep["ts"] > cur["ts"]:
                self._sockets[sock] = rep
                changed = True
        if changed:
            self._save_cache()

        if chlorinator:
            # 用云端写入记录补全设备不回传的设置，并读取最新盐测结果
            props = await self._apply_recent_writes(props)
            await self._update_salt_test(props)
            if self._salt_test:
                props = {**props, "SaltTestResult": {
                    "property": "SaltTestResult",
                    "value": self._salt_test["value"],
                    "numberValue": self._salt_test["value"],
                    "timestamp": self._salt_test["ts"],
                }}

        self._raw = props
        if chlorinator:
            # 增压运行中且不知道结束时刻时，顺带查询增压屏幕
            await self._ask_boost_remaining(self._apply_pending(props))
        return self._build()

    # ------------------------------------------------------- 暂存的改动（乐观更新）

    @staticmethod
    def _norm(value: Any) -> Any:
        """把值规范化以便比较：去空格、转大写，能转数字则转 float。"""
        text = str(value).strip().upper()
        try:
            return float(text)
        except ValueError:
            return text

    @classmethod
    def _same(cls, a: Any, b: Any) -> bool:
        """判断两个上报值是否等价（含 1/0 与 ON/OFF 的等价关系）。"""
        na, nb = cls._norm(a), cls._norm(b)
        if na == nb:
            return True
        # 有些开关上报 1/0，而 App 写入的是 ON/OFF
        return {na, nb} in ({1.0, "ON"}, {0.0, "OFF"})

    def _apply_pending(self, props: dict[str, Any]) -> dict[str, Any]:
        """把尚未被设备确认的 HA 改动叠加到上报属性之上。"""
        if not self._pending:
            return props
        now = time.monotonic()
        props = dict(props)
        for key, (value, give_up) in list(self._pending.items()):
            reported = (props.get(key) or {}).get("value")
            if now > give_up or (reported is not None and self._same(reported, value)):
                del self._pending[key]  # 已确认，或超时改回设备实际上报值
                continue
            item = {**(props.get(key) or {}), "property": key, "value": value}
            if isinstance(value, (int, float)):
                item["numberValue"] = value
            else:
                item.pop("numberValue", None)
            props[key] = item
        return props

    def _apply_socket_holds(self) -> dict[str, dict[str, Any]]:
        """把尚未被设备确认的插座改动叠加到上报插座状态之上。"""
        shown = dict(self._sockets)
        now = time.monotonic()
        for sock, (held, give_up) in list(self._socket_hold.items()):
            fields = (self._sockets.get(sock) or {}).get("fields") or {}
            if now > give_up:
                del self._socket_hold[sock]
                continue
            # 只保留那些设备还没确认的字段
            pending = {k: v for k, v in held.items() if str(fields.get(k, "")).upper() != v.upper()}
            if not pending:
                del self._socket_hold[sock]  # 设备已确认所有暂存字段
                continue
            self._socket_hold[sock] = (pending, give_up)
            cur = self._sockets.get(sock) or {"ts": 0, "fields": {}}
            shown[sock] = {"ts": cur["ts"], "fields": {**cur["fields"], **pending}}
        return shown

    def _build(self) -> dict[str, Any]:
        """组合出对外暴露的 data：叠加暂存改动、注入增压属性、选定轮询间隔。"""
        props = self._apply_pending(self._raw)
        if "OutputSetPoint" in props:
            props = self._inject_boost(props)
        self._pick_interval(props)
        return {
            "properties": props,
            "sockets": self._apply_socket_holds(),
            "online": self.device_online,
        }

    @callback
    def _publish(self) -> None:
        """立即发布当前状态并通知实体刷新，不推迟安全网轮询。"""
        if self.data is None:
            return
        self.data = self._build()
        self.async_update_listeners()

    @callback
    def _expire_later(self) -> None:
        """安排一个定时器：暂存改动超时未确认时，显示设备实际上报的值。"""

        @callback
        def _expired(_now) -> None:
            self._publish()

        async_call_later(self.hass, PENDING_HOLD + 0.5, _expired)

    @callback
    def hold(self, key: str, value: Any) -> None:
        """立即显示某个值，直到设备确认或暂存超时。"""
        self._pending[key] = (value, time.monotonic() + PENDING_HOLD)
        self._publish()
        self._expire_later()

    def forget_pending(self, *keys: str) -> None:
        """新的改动使旧暂存失效时，清除这些属性的暂存值。"""
        for key in keys:
            self._pending.pop(key, None)

    async def _apply_recent_writes(self, props: dict[str, Any]) -> dict[str, Any]:
        """对设备不回传的设置，用云端较新的写入记录覆盖上报值。"""
        try:
            writes = await self.client.async_get_recent_writes()
        except PoolIQError as err:
            _LOGGER.debug("Write log read failed: %s", err)
            return props
        props = dict(props)
        done: set[str] = set()
        for ts, values in writes:  # 最新在前
            for key, value in values.items():
                if key not in WRITTEN_SETTINGS or key in done:
                    continue
                done.add(key)
                cur = props.get(key) or {}
                if ts > int(cur.get("timestamp") or 0):  # 写入记录比上报值更新
                    item = {**cur, "property": key, "value": value, "timestamp": ts}
                    if isinstance(value, (int, float)):
                        item["numberValue"] = value
                    props[key] = item
        return props

    async def _update_salt_test(self, props: dict[str, Any]) -> None:
        """当可能刚跑过盐测（或每 5 分钟）时，拉取最新盐测结果。"""
        testing = str((props.get("SpecMode") or {}).get("value", "")) == "3"
        now = time.monotonic()
        # 每次检查都做一次小范围日志查询，这样从 App 发起的盐测也能同步到
        self._was_testing = testing
        try:
            result = await self.client.async_get_salt_test(deep=self._salt_checked == 0.0)
        except PoolIQError as err:
            _LOGGER.debug("Salt test read failed: %s", err)
            return
        self._salt_checked = now
        if result and (self._salt_test is None or result["ts"] >= self._salt_test["ts"]):
            self._salt_test = result

    @staticmethod
    def _is_settling(props: dict[str, Any]) -> bool:
        """设备是否处于会自行变化的短暂状态（冲洗、盐测、故障等）。"""
        def val(key: str) -> str:
            return str((props.get(key) or {}).get("value", "")).upper()

        if val("CellStatus") == "PURGE" or val("SpecMode") == "3":  # 3 = 盐测
            return True
        # 故障（如低水流）在原因排除后会自行消失
        return val("Fault") not in ("", "0", "NONE", "NULL")

    @callback
    def _pick_interval(self, props: dict[str, Any]) -> None:
        """根据实时连接、命令后加速窗口和设备过渡状态，动态选择轮询间隔。"""
        now = time.monotonic()
        if self._is_settling(props):
            self._settling_since = self._settling_since or now
        else:
            self._settling_since = None
        if self.push_connected:
            # 实时推送已连通，轮询仅作安全网
            self.update_interval = max(self._normal_interval, PUSH_FALLBACK_INTERVAL)
        elif now < self._fast_until:
            self.update_interval = FAST_INTERVAL
        elif self._settling_since is not None and now - self._settling_since < SETTLING_MAX:
            self.update_interval = SETTLING_INTERVAL
        else:
            self.update_interval = self._normal_interval

    # ------------------------------------------------------ 命令下发

    async def async_set_socket(self, socket: str, mode: str) -> None:
        """立即显示插座新模式 → 下发命令 → 保持显示直到设备确认。"""
        socket, mode = socket.upper(), mode.upper()
        self._hold_socket(socket, "SW", mode)
        try:
            await self.client.async_set_socket(socket, mode)
        except (PoolIQConnectionError, PoolIQAuthError, ValueError) as err:
            self._release_socket(socket, "SW")  # 下发失败：撤销乐观显示
            raise HomeAssistantError(f"Pool IQ: could not set {socket} to {mode}: {err}") from err
        self._expire_later()
        self._schedule_confirm()

    @callback
    def _hold_socket(self, socket: str, field: str, value: str) -> None:
        """暂存某个插座字段的新值并立即发布。"""
        held, _ = self._socket_hold.get(socket, ({}, 0.0))
        self._socket_hold[socket] = ({**held, field: value}, time.monotonic() + PENDING_HOLD)
        self._publish()

    @callback
    def _release_socket(self, socket: str, field: str) -> None:
        """撤销某个插座字段的暂存值（如命令失败）。"""
        held, give_up = self._socket_hold.get(socket, ({}, 0.0))
        held = {k: v for k, v in held.items() if k != field}
        if held:
            self._socket_hold[socket] = (held, give_up)
        else:
            self._socket_hold.pop(socket, None)
        self._publish()

    def _reported_on(self, socket: str) -> bool:
        """按设备上报判断插座此刻是否通电（强制开，或 Auto + 定时命中）。"""
        from .entity import socket_is_on  # entity 模块会 import 本模块，故延迟导入

        fields = (self._sockets.get(socket) or {}).get("fields") or {}
        return bool(socket_is_on(fields))

    async def async_set_light_color(self, socket: str, code: str) -> None:
        """设置灯的颜色/灯光秀。

        设备只在灯亮着时才换色，所以若灯是关的（或由定时器控制），先把它打开并等待确认。
        """
        socket = socket.upper()
        if not self._reported_on(socket):
            await self.async_set_socket(socket, "ON")
            # 等待设备确认已点亮（通常约 1 秒）
            for i in range(40):
                if self._reported_on(socket):
                    break
                await asyncio.sleep(0.25)
                if not self.push_connected and i % 6 == 5:
                    await self.async_refresh()  # 没有实时推送时每 1.5 秒主动刷新
        self._hold_socket(socket, "color", code)
        try:
            await self.client.async_write_properties({socket: f"color={code}"})
        except (PoolIQConnectionError, PoolIQAuthError) as err:
            self._release_socket(socket, "color")
            raise HomeAssistantError(f"Pool IQ: could not set the colour: {err}") from err
        self._expire_later()
        self._schedule_confirm()

    @callback
    def _schedule_confirm(self) -> None:
        """命令下发后安排快速复查：实时通道连通时靠推送，否则主动刷新。"""
        self._fast_until = time.monotonic() + FAST_WINDOW
        if self.push_connected:
            return  # 设备的应答会通过实时通道到达
        self.update_interval = FAST_INTERVAL

        async def _confirm(_now) -> None:
            await self.async_refresh()

        async_call_later(self.hass, CONFIRM_DELAY, _confirm)

    async def async_write(
        self, values: dict[str, Any], show: dict[str, Any] | None = None
    ) -> None:
        """写入设备设置，立即显示，稍后确认。

        `show` 可放额外的立即显示值（例如某次写入将引起的工作模式变化），
        直到设备自己的上报将其替代。
        """
        held = {**values, **(show or {})}
        give_up = time.monotonic() + PENDING_HOLD
        for key, value in held.items():
            self._pending[key] = (value, give_up)
        self._publish()  # 在云端应答前先显示出来
        try:
            await self.client.async_write_properties(values)
        except (PoolIQConnectionError, PoolIQAuthError) as err:
            for key in held:
                self._pending.pop(key, None)
            self._publish()
            raise HomeAssistantError(f"Pool IQ: could not set {values}: {err}") from err
        self._expire_later()
        self._schedule_confirm()

    async def async_invoke(
        self, function: str, inputs: dict[str, Any] | None = None, *, wait: bool = True
    ) -> None:
        """调用设备功能（增压、盐测等），随后安排复查。"""
        try:
            await self.client.async_invoke(function, inputs, wait=wait)
        except (PoolIQConnectionError, PoolIQAuthError) as err:
            raise HomeAssistantError(f"Pool IQ: {function} failed: {err}") from err
        self._schedule_confirm()

    def has(self, key: str) -> bool:
        """设备是否上报了该属性（各平台据此决定是否创建对应实体）。"""
        return key in ((self.data or {}).get("properties") or {})

    # ------------------------------------------------------------ 在线状态与立即上报

    async def async_refresh_online_status(self) -> bool | None:
        """从云端设备列表刷新本设备的在线状态（"01"=在线），并发布变化。"""
        try:
            online, status = await self.client.async_refresh_device_status()
        except PoolIQError as err:
            _LOGGER.debug("Device status refresh failed for %s: %s", self.client.device_id, err)
            return self.device_online
        self._last_status_check = time.monotonic()
        self.device_status = status
        if online != self.device_online:
            self.device_online = online
            self._publish()
            if online is True:
                # 刚恢复在线：立即触发一次全量上报，把属性/插座补齐
                self.hass.async_create_task(self.async_trigger_report_if_online(force=True))
        return online

    async def async_trigger_report_if_online(self, *, force: bool = False) -> bool:
        """设备在线时调用 triggerReport 请求设备立即上报；返回是否实际下发。"""
        if self.device_online is not True:
            return False
        now = time.monotonic()
        if not force and now - self._last_trigger_report < TRIGGER_REPORT_MIN_INTERVAL:
            return False
        try:
            await self.client.async_trigger_report()
        except PoolIQError as err:
            _LOGGER.debug("triggerReport failed for %s: %s", self.client.device_id, err)
            return False
        self._last_trigger_report = now
        return True

    # ------------------------------------------------------------ 实时推送

    @callback
    def push_state(self, connected: bool) -> None:
        """实时通道打开或断开时调用。"""
        self.push_connected = connected
        props = (self.data or {}).get("properties") or {}
        self._pick_interval(props)
        if connected:
            # 实时通道连上后确认在线状态，在线则请求一次立即上报
            self.hass.async_create_task(self._on_push_connected())
        else:
            # 断开期间可能错过消息，立即补刷一次
            self.hass.async_create_task(self.async_request_refresh())

    async def _on_push_connected(self) -> None:
        await self.async_refresh_online_status()
        if self.device_online is True:
            await self.async_trigger_report_if_online()

    @callback
    def handle_push(self, payload: dict[str, Any]) -> None:
        """立即处理来自实时通道的一条消息，更新状态并发布。

        支持三类消息：
        - REPORT_PROPERTY：设备上报属性/插座状态；
        - WRITE_PROPERTY：App 或 HA 写入的设置（部分不会回传）；
        - EVENT (menuStatus)：屏幕事件，如增压倒计时 M4、盐测结果 M10。
        """
        if self.data is None:
            return
        kind = payload.get("messageType")
        now_ms = int(time.time() * 1000)
        ts = payload.get("timestamp")
        # 有些应答携带设备自身时钟，可能差好几年；偏离超过 1 天就改用本地时钟
        ts = ts if isinstance(ts, int) and abs(ts - now_ms) < 86_400_000 else now_ms

        updates: dict[str, Any] = {}
        sockets_changed = False
        if kind == "REPORT_PROPERTY":
            for key, value in (payload.get("properties") or {}).items():
                if str(key).upper() in SOCKET_KEYS and isinstance(value, str):
                    # 只记录设备实际上报的状态；HA 发起的改动由 _socket_hold 单独暂存
                    sock_key = str(key).upper()
                    cur = self._sockets.get(sock_key)
                    if cur is None or ts >= cur["ts"]:
                        self._sockets[sock_key] = {"ts": ts, "fields": dict(parse_qsl(value))}
                        sockets_changed = True
                else:
                    updates[key] = value
        elif kind == "WRITE_PROPERTY":
            # App 或 HA 改动的设置；有些永远不会有上报
            for key, value in (payload.get("properties") or {}).items():
                if key in WRITTEN_SETTINGS:
                    updates[key] = value
        elif kind == "EVENT" and payload.get("event") == "menuStatus":
            data = payload.get("data") or {}
            if data.get("menu") == "M4":
                # 增压屏幕：step 1 携带剩余时间，step 0 表示已停止
                if data.get("step") == 1:
                    self.boost_from_param(data.get("param"))
                elif data.get("step") == 0:
                    self.set_boost(None)
                updates["SpecMode"] = 2 if self.boost_ends else 0
            elif data.get("menu") == "M10" and isinstance(data.get("param"), str):
                fields = dict(parse_qsl(data["param"]))
                try:
                    value = int(fields.get("TDS", "0"))
                except ValueError:
                    value = 0
                if value > 0 and fields.get("condition", "").strip() == "OK":
                    self._salt_test = {"value": value, "ts": now_ms}
                    updates["SaltTestResult"] = value
        if not updates and not sockets_changed:
            return

        # 把新值合并进原始属性字典（保持属性项结构一致）
        raw = dict(self._raw)
        for key, value in updates.items():
            item = {**(raw.get(key) or {}), "property": key, "value": value, "timestamp": ts}
            if isinstance(value, (int, float)):
                item["numberValue"] = value
            else:
                item.pop("numberValue", None)
            raw[key] = item
        self._raw = raw
        if sockets_changed:
            self._save_cache()
        self._publish()
