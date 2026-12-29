"""Pool IQ / 新云端（mallapi + /yt/devices + 9220 WebSocket）API 客户端。

本文件负责与厂商云后端（默认 http://47.107.254.12:8850）的所有交互：
- 登录换 thirdSession，并取用户信息与设备列表；
- 通过 9220 的 WebSocket 订阅设备、下发插座开关、属性写入与设备功能调用；
- 读取设备最新上报属性、插座上报日志、写入记录、盐度测试结果。

所有请求都围绕一个固定的 device_id（即设备 MAC）展开，控制命令与 Pool IQ App 发送的完全一致。
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl  # 把 "a=1&b=2" 这样的参数串解析成字典

import aiohttp

from .const import (
    APP_USER_AGENT,
    CLIENT_TYPE,
    LATITUDE,
    LOGIN_TYPE,
    LONGITUDE,
    PRODUCT_CODE,
    TENANT_ID,
)

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=20)

# 控制器插座的键名 SOCKET1 ~ SOCKET9，以及插座支持的三种模式
SOCKET_KEYS = tuple(f"SOCKET{i}" for i in range(1, 10))
SOCKET_MODES = ("ON", "OFF", "AUTO")

# WebSocket 帧类型（与 Pool IQ App 一致）
WS_SUBSCRIBE = 10        # 订阅设备
WS_UNSUBSCRIBE = 11      # 取消订阅
WS_COMMAND = 12          # 下发控制 / 功能调用


# ------------------------------------------------------------------ 异常类型
class PoolIQError(Exception):
    """所有 Pool IQ 错误的基类。"""


class PoolIQAuthError(PoolIQError):
    """登录失败或 token 被拒绝。"""


class PoolIQConnectionError(PoolIQError):
    """连不上云端，或云端返回了无法识别的数据。"""


class PoolIQClient:
    """为单台设备登录、读取状态、写入设置、调用功能。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str = "",
        password: str = "",
        device_id: str = "",
        token: str | None = None,
    ) -> None:
        self._session = session
        self._host = host.rstrip("/")
        self._username = username
        self._password = password
        self._device_id = device_id
        # 纯 thirdSession 模式：由分享链接提供凭证，无邮箱/密码，token 失效后无法重新登录
        self._external_token = bool(token)
        self._token: str | None = token  # 登录返回或外部注入的 thirdSession
        self._user_id: str | None = None
        self._device_status: str | None = None   # 云端设备在线状态（"01" 在线 / "00" 离线 / "02" 异常）
        self._device_online: bool | None = None  # 由 _device_status 推导的在线布尔值
        self._ws: Any = None  # 当前绑定的实时 WebSocket 连接
        # 新后端没有 HTTP 属性/日志接口，所有读数都来自 WS 上报并缓存在这里
        self._properties: dict[str, dict[str, Any]] = {}
        self._sockets: dict[str, dict[str, Any]] = {}
        self._writes: list[tuple[int, dict[str, Any]]] = []
        self._salt_test: dict[str, Any] | None = None

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def user_id(self) -> str | None:
        return self._user_id

    @property
    def device_status(self) -> str | None:
        """云端最近上报的设备状态字符串（"01"=在线，"00"=离线，"02"=异常）。"""
        return self._device_status

    @property
    def device_online(self) -> bool | None:
        """设备是否在线；尚未取得云端状态时返回 None。"""
        return self._device_online

    def _headers(self, *, with_session: bool = True) -> dict[str, str]:
        """mallapi / yt 接口共用的请求头（与 Pool IQ App 一致）。"""
        headers = {
            "enterprise-id": "",
            "cityCode": "",
            "latitude": LATITUDE,
            "client-type": CLIENT_TYPE,
            "Accept-Language": "en",
            "tenant-id": TENANT_ID,
            "longitude": LONGITUDE,
            "user-agent": APP_USER_AGENT,
            "Content-Type": "application/json",
            "third-session": self._token or "",
        }
        if with_session:
            headers["switch-tenant-id"] = TENANT_ID
            headers["code"] = PRODUCT_CODE
        return headers

    # ------------------------------------------------------------------ 认证

    async def async_login(self) -> str:
        """登录并缓存 thirdSession。"""
        if self._external_token:
            raise PoolIQAuthError("thirdSession expired, please re-share from the app")
        url = f"{self._host}/mallapi/login"
        payload = {
            "loginType": LOGIN_TYPE,
            "email": self._username,
            "password": self._password,
        }
        try:
            async with self._session.post(
                url, json=payload, headers=self._headers(with_session=False), timeout=_TIMEOUT
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise PoolIQConnectionError(f"Login request failed: {err}") from err

        body = data or {}
        info = body.get("data") if isinstance(body.get("data"), dict) else {}
        token = info.get("thirdSession")
        if not body.get("ok") or body.get("code") not in (0, None) or not token:
            raise PoolIQAuthError(f"Login rejected: {data}")
        self._token = token
        self._user_id = str(info.get("userId") or info.get("id") or "") or None
        return token

    async def async_user_info(self) -> dict[str, Any]:
        """读取当前登录用户的信息（/mallapi/userinfo）。"""
        status, data = await self._request("GET", "/mallapi/userinfo")
        info = (data or {}).get("data") if isinstance(data, dict) else None
        if status != 200 or not isinstance(info, dict):
            raise PoolIQConnectionError(f"Unexpected userinfo payload [{status}]: {data}")
        if info.get("id"):
            self._user_id = str(info["id"])
        return info

    async def async_device_list(self) -> list[dict[str, Any]]:
        """读取当前用户的设备列表（自有 /yt/devices/info + 分享 /yt/devices/share）。"""
        if not self._user_id:
            await self.async_user_info()
        params = {"current": 1, "size": 100, "userId": self._user_id or ""}
        status, data = await self._request("GET", "/yt/devices/info", params=params)
        body = (data or {}).get("data") if isinstance(data, dict) else None
        owned = body.get("records", []) if isinstance(body, dict) else []
        status2, data2 = await self._request(
            "GET", "/yt/devices/share", params={"userId": self._user_id or ""}
        )
        shared = (data2 or {}).get("data") if isinstance(data2, dict) else None
        if status != 200 or not isinstance(owned, list) or status2 != 200:
            raise PoolIQConnectionError(f"Unexpected device list payload: {data} / {data2}")
        devices = [d for d in owned if isinstance(d, dict)]
        for d in shared if isinstance(shared, list) else []:
            if isinstance(d, dict) and d.get("deviceId") not in {
                x.get("deviceId") for x in devices
            }:
                devices.append(d)
        self._cache_device_status(devices)
        return devices

    def _cache_device_status(self, devices: list[dict[str, Any]]) -> None:
        """从设备列表中提取本设备的云端在线状态并缓存（"01"=在线）。"""
        if not self._device_id:
            return
        target = self._device_id.strip().lower()
        for dev in devices:
            mac = str(dev.get("mac") or dev.get("deviceId") or "").strip().lower()
            if mac != target:
                continue
            status = dev.get("status")
            if status is None:
                status = dev.get("deviceStatus") or dev.get("onlineStatus")
            if status is not None:
                self._device_status = str(status).strip()
                self._device_online = self._device_status.upper() in ("01", "1", "ONLINE", "ON")
            return

    async def async_refresh_device_status(self) -> tuple[bool | None, str | None]:
        """拉取云端设备列表，刷新本设备的在线状态，返回 (is_online, status)。"""
        await self.async_device_list()
        return self._device_online, self._device_status

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: aiohttp.ClientTimeout = _TIMEOUT,
    ) -> tuple[int, Any]:
        """统一的带鉴权请求。邮箱密码模式遇 401/403 会自动重新登录并重试一次；
        纯 thirdSession 模式无法重新登录，失效时直接抛 PoolIQAuthError。"""
        for attempt in (1, 2):
            if not self._token:
                if self._external_token:
                    raise PoolIQAuthError("thirdSession expired, please re-share from the app")
                await self.async_login()
            try:
                async with self._session.request(
                    method,
                    f"{self._host}{path}",
                    params=params,
                    json=json_body,
                    headers=self._headers(),
                    timeout=timeout,
                ) as resp:
                    # token 过期被拒：纯凭证模式直接报失效，否则清掉 token 下一轮重新登录
                    if resp.status in (401, 403) and attempt == 1:
                        if self._external_token:
                            raise PoolIQAuthError(
                                "thirdSession expired, please re-share from the app"
                            )
                        self._token = None
                        continue
                    try:
                        data = await resp.json(content_type=None)
                    except ValueError:
                        data = None
                    return resp.status, data
            except (aiohttp.ClientError, TimeoutError) as err:
                raise PoolIQConnectionError(f"{method} {path} failed: {err}") from err
        raise PoolIQAuthError("Token rejected after re-login")

    def _ws_base(self) -> str:
        """由 HTTP 主机推导 WebSocket 主机：9220 端口，ws/wss 协议。"""
        base = self._host.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        if base.rsplit(":", 1)[-1].isdigit():
            base = base.rsplit(":", 1)[0] + ":9220"
        return base

    async def async_push_url(self) -> tuple[str, str]:
        """获取云端实时消息通道（WebSocket）的地址，使用 thirdSession。"""
        token = self._token
        if not token or not self._external_token:
            token = await self.async_login()
        return f"{self._ws_base()}/ws?token={token}", token

    @staticmethod
    def subscribe_frame(device_id: str) -> str:
        return json.dumps({"type": WS_SUBSCRIBE, "mac": device_id})

    @staticmethod
    def unsubscribe_frame(device_id: str) -> str:
        return json.dumps({"type": WS_UNSUBSCRIBE, "mac": device_id})

    def command_frame(self, msg_body: dict[str, Any]) -> str:
        """构造 type=12 的控制帧，msgId 用毫秒时间戳。"""
        body = dict(msg_body)
        body.setdefault("msgId", str(int(time.time() * 1000)))
        return json.dumps({"type": WS_COMMAND, "mac": self._device_id, "msgBody": body})

    # ------------------------------------------------------------ 读数（WS 上报缓存）

    def ingest_report(self, payload: dict[str, Any]) -> None:
        """把一条 WS 上报（data.payload）合并进本地缓存。

        payload 形如 {"messageType": "REPORT_PROPERTY", "properties": {...}, "timestamp": ...}。
        新后端无 HTTP 属性/日志接口，所有读数由此缓存提供。
        """
        if not isinstance(payload, dict):
            return
        kind = payload.get("messageType")
        ts = payload.get("timestamp") or int(time.time() * 1000)
        props = payload.get("properties")
        if kind == "REPORT_PROPERTY" and isinstance(props, dict):
            for key, value in props.items():
                sock = str(key).upper()
                if sock in SOCKET_KEYS and isinstance(value, str):
                    prev = self._sockets.get(sock)
                    if prev is None or ts >= prev["ts"]:
                        self._sockets[sock] = {"ts": ts, "fields": dict(parse_qsl(value))}
                    continue
                item: dict[str, Any] = {"property": key, "value": value, "timestamp": ts}
                if isinstance(value, (int, float)):
                    item["numberValue"] = value
                self._properties[key] = item
        elif kind == "WRITE_PROPERTY" and isinstance(props, dict) and props:
            self._writes.append((int(ts), dict(props)))
            self._writes.sort(key=lambda w: w[0], reverse=True)
            del self._writes[30:]
        elif kind == "EVENT" and payload.get("event") == "menuStatus":
            data = payload.get("data") or {}
            if data.get("menu") == "M10" and isinstance(data.get("param"), str):
                fields = dict(parse_qsl(data["param"]))
                if fields.get("condition", "").strip() == "OK":
                    try:
                        value = int(fields.get("TDS", "0"))
                    except ValueError:
                        return
                    if value > 0 and (self._salt_test is None or ts >= self._salt_test["ts"]):
                        self._salt_test = {"value": value, "ts": int(ts)}

    async def async_get_properties(self) -> dict[str, dict[str, Any]]:
        """返回 WS 上报缓存的最新属性，{属性名: 属性项}。"""
        return dict(self._properties)

    async def async_get_socket_reports(self, deep: bool = False) -> dict[str, dict[str, Any]]:
        """返回 WS 上报缓存的每个 SOCKETn 最近一次状态。"""
        return dict(self._sockets)

    async def async_get_recent_writes(self) -> list[tuple[int, dict[str, Any]]]:
        """返回 WS 上报缓存的写入记录，最新在前。"""
        return list(self._writes)

    async def async_get_salt_test(self, deep: bool = False) -> dict[str, Any] | None:
        """返回 WS 上报缓存的最新一次 M10 盐测结果。"""
        return self._salt_test

    # ------------------------------------------------------------ WebSocket 通道

    async def async_bind_ws(self, ws: Any) -> None:
        """由 push 模块绑定当前的 WebSocket 连接，用于下发 type=12 控制帧。"""
        self._ws = ws

    async def async_unbind_ws(self) -> None:
        self._ws = None

    async def async_ws_send(self, frame: str) -> None:
        """通过已绑定的 WebSocket 发送一帧文本；未连接时抛 PoolIQConnectionError。"""
        ws = self._ws
        if ws is None:
            raise PoolIQConnectionError("Live channel is not connected")
        try:
            await ws.send_str(frame)
        except (aiohttp.ClientError, TimeoutError, RuntimeError) as err:
            raise PoolIQConnectionError(f"WS send failed: {err}") from err

    async def async_set_socket(self, socket: str, mode: str) -> None:
        """把插座设为 ON / OFF / AUTO（与 Pool IQ App 写入的属性完全一致）。"""
        socket = socket.upper()
        mode = mode.upper()
        if socket not in SOCKET_KEYS or mode not in SOCKET_MODES:
            raise ValueError(f"Invalid socket/mode: {socket} {mode}")
        await self.async_write_properties({socket: f"SW={mode}"})

    async def async_write_properties(self, values: dict[str, Any]) -> None:
        """向设备写入一个或多个属性设置（type=12 / WRITE_PROPERTY）。"""
        frame = self.command_frame({
            "messageType": "WRITE_PROPERTY",
            "properties": values,
        })
        await self.async_ws_send(frame)

    async def async_invoke(
        self, function: str, inputs: dict[str, Any] | None = None, *, wait: bool = True
    ) -> Any:
        """调用设备功能，例如 optionRequest（增压、盐测等）。

        通过 WebSocket type=12 / INVOKE_FUNCTION 下发；设备执行结果由状态上报确认。
        """
        invocation: list[dict[str, Any]] = [
            {"name": key, "value": value} for key, value in (inputs or {}).items()
        ]
        frame = self.command_frame({
            "messageType": "INVOKE_FUNCTION",
            "functionId": function,
            "inputs": invocation,
        })
        await self.async_ws_send(frame)
        return None

    async def async_trigger_report(self) -> None:
        """要求设备立即上报一次全部属性（triggerReport 功能调用）。"""
        await self.async_invoke("triggerReport")
