"""分享凭证导入端点（GET /api/kits_for_pool_iq_hub/share?token=<thirdSession>）。

配套 App 登录成功后把 thirdSession 拼成分享链接；用户点开链接即由本端点校验凭证、
创建或续期配置条目，并自动发现账号下所有设备，无需手动填表认证。
"""
from __future__ import annotations

import html
import logging
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import SOURCE_DISCOVERY, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PoolIQAuthError, PoolIQClient, PoolIQError
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_HOST,
    CONF_THIRD_SESSION,
    DEFAULT_HOST,
    DOMAIN,
    SHARE_NAME,
    SHARE_PATH,
)

_LOGGER = logging.getLogger(__name__)
_VIEW_REGISTERED = f"{DOMAIN}_share_view_registered"


def async_register_share_view(hass: HomeAssistant) -> None:
    """幂等注册分享凭证端点。

    全新安装时还没有任何配置条目，HA 不会调用集成的 async_setup；
    因此在 config flow（用户打开「添加集成」或 Marketplace 安装后进入配置流程）
    也需要调用本函数，确保分享链接在添加第一个设备前就可用。
    """
    if hass.data.get(_VIEW_REGISTERED):
        return
    hass.http.register_view(PoolIQShareView())
    hass.data[_VIEW_REGISTERED] = True


def _page(
    title: str, message: str, ok: bool, devices: list[str] | None = None
) -> web.Response:
    """生成卡片式结果页，自动跟随系统浅色/深色主题。"""
    items = ""
    if devices:
        items = "<ul>" + "".join(f"<li>{html.escape(d)}</li>" for d in devices) + "</ul>"
    color = "#2e7d32" if ok else "#c62828"
    badge = "OK" if ok else "ERROR"
    body = f"""
      <div class="card">
        <div class="badge" style="background:{color}">{badge}</div>
        <h1>{html.escape(title)}</h1>
        <p>{html.escape(message)}</p>
        {items}
        <p class="hint">You can close this page now.</p>
      </div>"""
    return web.Response(
        text=f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kits for Pool IQ Hub</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; padding:24px;
    font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
    background:#f5f5f5; color:#212121; }}
  @media (prefers-color-scheme:dark) {{ body {{ background:#121212; color:#e0e0e0; }} }}
  .card {{ background:#fff; color:inherit; border-radius:16px; padding:32px; max-width:460px;
    width:100%; box-shadow:0 8px 30px rgba(0,0,0,.12); box-sizing:border-box; }}
  @media (prefers-color-scheme:dark) {{ .card {{ background:#1e1e1e; }} }}
  .badge {{ display:inline-block; color:#fff; font-size:12px; font-weight:600;
    letter-spacing:.5px; padding:4px 10px; border-radius:999px; }}
  h1 {{ font-size:22px; margin:16px 0 8px; }}
  p {{ margin:8px 0; line-height:1.5; }}
  ul {{ margin:12px 0; padding-left:20px; line-height:1.7; }}
  .hint {{ font-size:13px; opacity:.6; margin-top:20px; }}
</style></head><body>{body}</body></html>""",
        content_type="text/html",
    )


class PoolIQShareView(HomeAssistantView):
    """点开分享链接即导入凭证并自动添加/续期设备。"""

    url = SHARE_PATH
    name = SHARE_NAME
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        token = (request.query.get("token") or "").strip()
        if not token:
            return _page("Missing credential", "The share link has no token parameter.", False)

        client = PoolIQClient(
            session=async_get_clientsession(hass),
            host=DEFAULT_HOST,
            token=token,
        )
        try:
            devices = await client.async_device_list()
        except PoolIQAuthError:
            return _page(
                "Credential expired",
                "The thirdSession is no longer valid. Please share a fresh link from the Pool IQ app.",
                False,
            )
        except PoolIQError as err:
            _LOGGER.debug("Share credential validation failed: %s", err)
            return _page(
                "Could not verify credential",
                "Could not reach the Pool IQ cloud. Please try again later.",
                False,
            )

        cloud: dict[str, dict[str, Any]] = {}
        for dev in devices:
            mac = str(dev.get("mac") or dev.get("deviceId") or "").strip()
            if mac:
                cloud[mac] = dev
        if not cloud:
            return _page("No devices found", "No devices were found on this account.", False)

        entries = hass.config_entries.async_entries(DOMAIN)
        by_mac = {
            str(e.unique_id or e.data.get(CONF_DEVICE_ID) or "").strip(): e for e in entries
        }

        names: list[str] = []
        for mac, dev in cloud.items():
            name = str(dev.get("deviceName") or f"Pool IQ ({mac[-4:]})").strip()
            names.append(name)
            existing = by_mac.get(mac)
            if existing is not None:
                if existing.data.get(CONF_THIRD_SESSION) != token:
                    data = {
                        **existing.data,
                        CONF_THIRD_SESSION: token,
                        CONF_HOST: DEFAULT_HOST,
                    }
                    data.pop("username", None)
                    data.pop("password", None)
                    hass.config_entries.async_update_entry(existing, data=data)
                    # 已加载条目的 update_listener 会自动 reload；未加载（如迁移后无凭证）
                    # 的条目需在此显式 reload，才能让新凭证生效
                    if existing.state is not ConfigEntryState.LOADED:
                        await hass.config_entries.async_reload(existing.entry_id)
            else:
                await hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": SOURCE_DISCOVERY},
                    data={
                        CONF_DEVICE_ID: mac,
                        CONF_DEVICE_NAME: name,
                        CONF_HOST: DEFAULT_HOST,
                        CONF_THIRD_SESSION: token,
                    },
                )

        return _page(
            "Kits for Pool IQ Hub ready",
            "Credentials imported. Your devices are being set up automatically.",
            True,
            names,
        )
