"""配置流程（Config Flow）：Home Assistant 里「添加集成」的入口。

凭证来自配套 App 分享的 thirdSession（GET /api/kits_for_pool_iq_hub/share?token=...），
由 share.py 的端点校验后经 SOURCE_DISCOVERY 静默创建条目；本模块不再需要
邮箱/密码表单，手动「添加集成」时提示用户使用分享链接。
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_DISCOVERY,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback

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
)
from .share import async_register_share_view


class PoolIQConfigFlow(ConfigFlow, domain=DOMAIN):
    """处理「添加集成」的初始配置表单与静默发现。"""

    VERSION = 1
    MINOR_VERSION = 3  # 与 __init__.py 的 async_migrate_entry 对应

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """手动添加集成时确保分享端点已注册，并提示使用配套 App 的分享链接。"""
        async_register_share_view(self.hass)
        return self.async_abort(reason="use_share_link")

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """thirdSession 过期时 HA 触发重新认证，引导用户重新分享链接。"""
        async_register_share_view(self.hass)
        return self.async_abort(reason="use_share_link")

    async def async_step_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """分享凭证导入端点发现新设备时静默创建条目，无需用户操作。"""
        if user_input is None:
            return self.async_abort(reason="no_devices")
        mac = str(user_input[CONF_DEVICE_ID]).strip()
        session = str(user_input.get(CONF_THIRD_SESSION) or "").strip()
        if not session:
            return self.async_abort(reason="invalid_auth")
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()
        name = str(user_input.get(CONF_DEVICE_NAME) or f"Pool IQ ({mac[-4:]})")
        return self.async_create_entry(
            title=name,
            data={
                CONF_HOST: user_input.get(CONF_HOST, DEFAULT_HOST),
                CONF_THIRD_SESSION: session,
                CONF_DEVICE_ID: mac,
                CONF_DEVICE_NAME: name,
            },
            options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL, CONF_SHOW_PANEL: True},
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        """告诉 HA 该集成的「配置」页用哪个 OptionsFlow 类。"""
        return PoolIQOptionsFlow(entry)


class PoolIQOptionsFlow(OptionsFlow):
    """已添加设备的选项设置：允许改轮询间隔与侧边栏面板开关。"""

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        # 表单默认值取当前已保存的选项
        current = self._entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        show_panel = self._entry.options.get(CONF_SHOW_PANEL, True)
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                    vol.Coerce(int), vol.Range(min=30, max=3600)
                ),
                vol.Required(CONF_SHOW_PANEL, default=show_panel): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors={})
