"""分享凭证导入端点（GET /api/kits_for_pool_iq_hub/share?token=<thirdSession>）。

配套 App 登录成功后把 thirdSession 拼成分享链接；用户点开链接即由本端点校验凭证、
创建或续期配置条目，并自动发现账号下所有设备，无需手动填表认证。

页面先秒回一个带进度条的加载页，再由页面内 JS 分阶段请求：
  - action=devices：校验凭证、返回设备列表（发现 N 台设备）；
  - action=add&mac=...&name=...：按设备顺序逐台添加/续期，前端据此更新进度。
"""
from __future__ import annotations

import html
import logging
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import SOURCE_DISCOVERY, ConfigEntry, ConfigEntryState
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


_STYLE = """
  body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px;
    font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
    background:#f5f5f5; color:#212121; }
  @media (prefers-color-scheme:dark) { body { background:#121212; color:#e0e0e0; } }
  .card { background:#fff; color:inherit; border-radius:16px; padding:32px; max-width:460px;
    width:100%; box-shadow:0 8px 30px rgba(0,0,0,.12); box-sizing:border-box; }
  @media (prefers-color-scheme:dark) { .card { background:#1e1e1e; } }
  .badge { display:inline-block; color:#fff; font-size:12px; font-weight:600;
    letter-spacing:.5px; padding:4px 10px; border-radius:999px; }
  h1 { font-size:22px; margin:16px 0 8px; }
  p { margin:8px 0; line-height:1.5; }
  ul { margin:12px 0; padding-left:20px; line-height:1.7; }
  .hint { font-size:13px; opacity:.6; margin-top:20px; }
  .spinner { width:36px; height:36px; border:3px solid rgba(128,128,128,.25);
    border-top-color:#2e7d32; border-radius:50%; animation:spin .8s linear infinite; }
  @keyframes spin { to { transform:rotate(360deg); } }
  .bar { height:8px; background:rgba(128,128,128,.2); border-radius:999px;
    overflow:hidden; margin:16px 0 8px; }
  .fill { height:100%; background:#2e7d32; border-radius:999px;
    transition:width .3s ease; }
  .devlist { list-style:none; padding:0; margin:12px 0 0; }
  .devlist li { display:flex; justify-content:space-between; align-items:center;
    gap:12px; padding:8px 0; border-bottom:1px solid rgba(128,128,128,.15); font-size:14px; }
  .devlist li:last-child { border-bottom:none; }
  .devstate { font-size:12px; opacity:.65; white-space:nowrap; }
  .active { color:#2e7d32; font-weight:600; opacity:1; }
"""


def _document(body: str) -> web.Response:
    """包成完整 HTML 页面，共用样式。"""
    return web.Response(
        text=f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kits for Pool IQ Hub</title>
<style>{_STYLE}</style></head><body>{body}</body></html>""",
        content_type="text/html",
    )


def _card_html(
    title: str, message: str, ok: bool, devices: list[str] | None = None
) -> str:
    """生成卡片式结果内容，自动跟随系统浅色/深色主题。"""
    items = ""
    if devices:
        items = "<ul>" + "".join(f"<li>{html.escape(d)}</li>" for d in devices) + "</ul>"
    color = "#2e7d32" if ok else "#c62828"
    badge = "OK" if ok else "ERROR"
    return f"""
      <div class="card">
        <div class="badge" style="background:{color}">{badge}</div>
        <h1>{html.escape(title)}</h1>
        <p>{html.escape(message)}</p>
        {items}
        <p class="hint">You can close this page now.</p>
      </div>"""


def _page(
    title: str, message: str, ok: bool, devices: list[str] | None = None
) -> web.Response:
    """生成完整的结果页（用于无 token 等无需加载进度的场景）。"""
    return _document(_card_html(title, message, ok, devices))


def _json(payload: dict[str, Any]) -> web.Response:
    return web.json_response(payload)


def _loading_page() -> web.Response:
    """立即返回带进度条的加载页，由页面内 JS 分阶段请求完成设备导入。

    用户点开分享链接即可看到「验证凭证 → 发现 N 台设备 → 逐台添加及进度」，
    而不是等云端校验期间浏览器一直空白转圈。
    """
    body = """
      <div class="card" id="result">
        <div class="spinner"></div>
        <h1>Verifying your credential</h1>
        <p>Please wait while we check your Pool IQ account…</p>
      </div>
      <script>
        const params = new URLSearchParams(location.search);
        const token = params.get('token') || '';

        function esc(s) {
          return String(s).replace(/[&<>"']/g, c =>
            ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
        }
        function setCard(html) {
          document.getElementById('result').outerHTML = html;
        }
        function call(action, extra) {
          const p = new URLSearchParams({ token, action });
          for (const k in (extra || {})) p.set(k, extra[k]);
          return fetch(location.pathname + '?' + p.toString(), { cache: 'no-store' })
            .then(r => r.json());
        }
        function errorCard(title, message) {
          return `<div class="card" id="result"><div class="badge" style="background:#c62828">ERROR</div>` +
            `<h1>${esc(title)}</h1><p>${esc(message)}</p>` +
            `<p class="hint">You can close this page now.</p></div>`;
        }
        function progressCard(devices, done, current) {
          const total = devices.length;
          const pct = total ? Math.round(done / total * 100) : 0;
          const remaining = total - done;
          const headline = current
            ? `Adding ${esc(current)}`
            : (done === 0 ? `Found ${total} device${total === 1 ? '' : 's'}` : 'Finishing up');
          const detail = done === 0
            ? `${total} device${total === 1 ? '' : 's'} found, preparing to add…`
            : (remaining > 0
                ? `${done} of ${total} added · ${remaining} remaining`
                : `All ${total} device${total === 1 ? '' : 's'} added`);
          const rows = devices.map((d, i) => {
            let state = 'Pending';
            let cls = '';
            if (i < done) state = '✓ Added';
            else if (i === done && current) { state = 'Adding…'; cls = 'active'; }
            return `<li><span>${esc(d.name)}</span><span class="devstate ${cls}">${state}</span></li>`;
          }).join('');
          return `<div class="card" id="result">
            <div class="badge" style="background:#2e7d32">IN PROGRESS</div>
            <h1>${headline}</h1>
            <div class="bar"><div class="fill" style="width:${pct}%"></div></div>
            <p>${detail}</p>
            <ul class="devlist">${rows}</ul>
          </div>`;
        }
        function doneCard(devices) {
          const items = devices.map(d => `<li>${esc(d.name)}</li>`).join('');
          return `<div class="card" id="result">
            <div class="badge" style="background:#2e7d32">OK</div>
            <h1>Kits for Pool IQ Hub ready</h1>
            <p>Credentials imported. Your devices are being set up automatically.</p>
            <ul>${items}</ul>
            <p class="hint">You can close this page now.</p>
          </div>`;
        }

        call('devices').then(data => {
          if (!data.ok) {
            setCard(errorCard(data.title, data.message));
            return;
          }
          const devices = data.devices;
          let i = 0;
          setCard(progressCard(devices, 0, null));

          function step() {
            if (i >= devices.length) {
              setCard(doneCard(devices));
              return;
            }
            const dev = devices[i];
            setCard(progressCard(devices, i, dev.name));
            call('add', { mac: dev.mac, name: dev.name }).then(res => {
              if (!res.ok) {
                setCard(errorCard(res.title, res.message));
                return;
              }
              i += 1;
              step();
            }).catch(() => {
              setCard(errorCard('Could not load',
                'Please try opening the share link again.'));
            });
          }
          step();
        }).catch(() => {
          setCard(errorCard('Could not load',
            'Please try opening the share link again.'));
        });
      </script>"""
    return _document(body)


def _device_identity(dev: dict[str, Any]) -> tuple[str, str] | None:
    """从云端设备记录中取 (mac, name)，无 mac 则忽略。"""
    mac = str(dev.get("mac") or dev.get("deviceId") or "").strip() if isinstance(dev, dict) else ""
    if not mac:
        return None
    name = str(dev.get("deviceName") or f"Pool IQ ({mac[-4:]})").strip()
    return mac, name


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

        action = request.query.get("action")
        if not action:
            return _loading_page()
        if action == "devices":
            return await self._async_devices(hass, token)
        if action == "add":
            return await self._async_add(
                hass,
                token,
                (request.query.get("mac") or "").strip(),
                (request.query.get("name") or "").strip(),
            )
        return _json({"ok": False, "title": "Invalid request", "message": "Unknown action."})

    async def _async_devices(self, hass: HomeAssistant, token: str) -> web.Response:
        """校验凭证并返回账号下设备列表（按云端顺序，即添加顺序）。"""
        client = PoolIQClient(
            session=async_get_clientsession(hass),
            host=DEFAULT_HOST,
            token=token,
        )
        try:
            devices = await client.async_device_list()
        except PoolIQAuthError:
            return _json({
                "ok": False,
                "title": "Credential expired",
                "message": "The thirdSession is no longer valid. Please share a fresh link from the Pool IQ app.",
            })
        except PoolIQError as err:
            _LOGGER.debug("Share credential validation failed: %s", err)
            return _json({
                "ok": False,
                "title": "Could not verify credential",
                "message": "Could not reach the Pool IQ cloud. Please try again later.",
            })

        found = [_device_identity(dev) for dev in devices]
        cloud = [item for item in found if item is not None]
        if not cloud:
            return _json({
                "ok": False,
                "title": "No devices found",
                "message": "No devices were found on this account.",
            })
        return _json({
            "ok": True,
            "devices": [{"mac": mac, "name": name} for mac, name in cloud],
        })

    async def _async_add(
        self, hass: HomeAssistant, token: str, mac: str, name: str
    ) -> web.Response:
        """添加或续期单台设备，供前端逐台调用以展示实时进度。"""
        if not mac:
            return _json({"ok": False, "title": "Invalid request", "message": "Missing mac."})

        entries = hass.config_entries.async_entries(DOMAIN)
        existing: ConfigEntry | None = next(
            (
                e for e in entries
                if str(e.unique_id or e.data.get(CONF_DEVICE_ID) or "").strip() == mac
            ),
            None,
        )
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
                    CONF_DEVICE_NAME: name or f"Pool IQ ({mac[-4:]})",
                    CONF_HOST: DEFAULT_HOST,
                    CONF_THIRD_SESSION: token,
                },
            )
        return _json({"ok": True, "mac": mac, "name": name})
