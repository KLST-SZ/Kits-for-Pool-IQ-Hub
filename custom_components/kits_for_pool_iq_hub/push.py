"""云端实时消息推送（WebSocket）。

云端有一个 WebSocket 通道，会实时推送某台设备的所有消息：属性上报、App 或
Home Assistant 写入的设置、以及屏幕事件（如盐测结果）。Pool IQ App 用的就是
同一通道，所以 App 里的改动能瞬间同步过来。轮询仍然保留作为兜底。

本模块只负责「保持连接 + 把消息交给回调」，具体如何解释消息在 coordinator.py 里。
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from .api import PoolIQClient, PoolIQError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

RECONNECT_MIN = 5  # 断线重连的最小等待秒数
RECONNECT_MAX = 300  # 指数退避的最大等待秒数
# token 约 1 小时有效；在到期前主动重连以换取新 token
SESSION_MAX = 50 * 60


class PoolIQPush:
    """为每台设备维持一条 WebSocket 连接，把每条消息转交给回调函数。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        client: PoolIQClient,
        on_message: Callable[[dict[str, Any]], None],
        on_state: Callable[[bool], None],
    ) -> None:
        self._session = session
        self._client = client
        self._on_message = on_message  # 收到消息时的回调 → coordinator.handle_push
        self._on_state = on_state      # 连接状态变化时的回调 → coordinator.push_state
        self._task: asyncio.Task | None = None
        self.connected = False

    def start(self, create_task: Callable[[Awaitable[Any], str], asyncio.Task]) -> None:
        """用 HA 提供的 create_task 启动后台长连接任务（保证卸载时能被 HA 管理）。"""
        if self._task is None:
            self._task = create_task(self._run(), f"{DOMAIN} push {self._client.device_id}")

    async def stop(self) -> None:
        """取消后台任务并标记连接已断开。"""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        self._set_connected(False)

    def _set_connected(self, value: bool) -> None:
        """连接状态变化时通知协调器（协调器会据此调整轮询频率）。"""
        if self.connected != value:
            self.connected = value
            self._on_state(value)

    async def _run(self) -> None:
        """重连循环：断开后按指数退避 + 随机抖动重试，避免频繁冲击云端。"""
        delay = RECONNECT_MIN
        while True:
            try:
                await self._session_once()
                delay = RECONNECT_MIN  # 正常结束的会话：立刻重连
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, TimeoutError, PoolIQError, ValueError) as err:
                _LOGGER.debug("Live channel for %s dropped: %s", self._client.device_id, err)
                delay = min(delay * 2, RECONNECT_MAX)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error on the Pool IQ live channel")
                delay = min(delay * 2, RECONNECT_MAX)
            self._set_connected(False)
            await asyncio.sleep(delay + random.uniform(0, 2))  # 加 0~2 秒抖动

    async def _session_once(self) -> None:
        """建立一次 WebSocket 会话，订阅本设备消息，直到断开或会话到期。"""
        url, _token = await self._client.async_push_url()
        async with self._session.ws_connect(
            url, timeout=aiohttp.ClientWSTimeout(ws_close=10)
        ) as ws:
            await self._client.async_bind_ws(ws)
            try:
                # 订阅该设备（type=10），与 Pool IQ App 一致
                await ws.send_str(self._client.subscribe_frame(self._client.device_id))
                # 连接状态变化后由协调器确认设备在线，在线才触发立即上报
                self._set_connected(True)
                _LOGGER.debug("Live channel open for %s", self._client.device_id)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + SESSION_MAX  # 到点主动结束，换取新 thirdSession
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return  # 刷新会话
                    try:
                        msg = await ws.receive(timeout=remaining)
                    except TimeoutError:
                        return
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except ValueError:
                            continue
                        if not isinstance(data, dict):
                            continue
                        if data.get("type") == "ping":
                            await ws.send_str('{"type":"pong"}')
                            continue
                        # 订阅/控制应答 {"code":0,"msg":"订阅成功",...} 等帧忽略
                        if data.get("type") != "report":
                            continue
                        # 设备上报的消息体在 data.payload 中
                        payload = (data.get("data") or {}).get("payload")
                        if isinstance(payload, dict):
                            self._client.ingest_report(payload)
                            self._on_message(payload)
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise aiohttp.ClientError(f"closed ({msg.type.name})")
            finally:
                try:
                    await ws.send_str(self._client.unsubscribe_frame(self._client.device_id))
                except (aiohttp.ClientError, RuntimeError):
                    pass
                await self._client.async_unbind_ws()
