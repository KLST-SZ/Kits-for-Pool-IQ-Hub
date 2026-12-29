"""全局常量与工具函数。

这里集中定义了：
- 集成标识（domain）、版本号、云端后端地址；
- 配置表单字段名；
- 盐氯机故障码位图（fault flags）及其文字翻译；
- 泳池灯类型与颜色/灯光秀编码映射。

被其他所有模块 import 使用。
"""
from __future__ import annotations

# 集成的 domain，必须与 manifest.json 中的 domain 一致，也是配置文件/URL 的命名空间
DOMAIN = "kits_for_pool_iq_hub"
VERSION = "0.4.17"

# Pool IQ App 使用的云端后端地址（HTTP 明文，是厂商的设计）。
# REST 走 8850，实时 WebSocket 走 9220；用户一般不要改。
DEFAULT_HOST = "http://47.107.254.12:8850"

# mallapi 登录 / 设备接口共用的固定请求头参数
TENANT_ID = "1735277023141826560"
LOGIN_TYPE = 5
CLIENT_TYPE = "APP"
LATITUDE = "23.1869"
LONGITUDE = "113.419152"
PRODUCT_CODE = "SLIMLINE"
APP_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 15; DCO-AL00 Build/V417IR; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/110.0.5481.154 "
    "Mobile Safari/537.36 uni-app (Immersed/24.0) Html5Plus/1.0"
)

# 凭证由配套的 Pool IQ App 分享链接提供（thirdSession），集成不再保存邮箱/密码。

DEFAULT_SCAN_INTERVAL = 30  # 默认轮询间隔（秒）
OLD_DEFAULT_SCAN_INTERVAL = 300  # 0.4.2 之前的旧默认值，仅用于旧配置迁移

# 分享凭证导入端点：GET /api/kits_for_pool_iq_hub/share?token=<thirdSession>
SHARE_PATH = "/api/kits_for_pool_iq_hub/share"
SHARE_NAME = "api:kits_for_pool_iq_hub:share"

# 配置条目（ConfigEntry）里保存的字段名
CONF_HOST = "host"                    # 后端主机地址
CONF_THIRD_SESSION = "third_session"  # 登录成功的第三方凭证（thirdSession）
CONF_USERNAME = "username"            # 旧版登录用户名（仅用于迁移识别）
CONF_PASSWORD = "password"            # 旧版登录密码（仅用于迁移识别）
CONF_DEVICE_ID = "device_id"          # 设备 MAC
CONF_DEVICE_NAME = "device_name"      # 设备列表中的 deviceName，用作 HA 设备名
CONF_SCAN_INTERVAL = "scan_interval"  # 轮询间隔（秒）
CONF_SHOW_PANEL = "show_panel"        # 是否在侧边栏显示 Kits for Pool IQ Hub 面板

# Home Assistant 会为列表中每个平台加载对应的 <平台>.py 文件，创建相应实体
PLATFORMS = ["sensor", "binary_sensor", "switch", "select", "number", "button", "light"]

# 设备报警原因位图（device_info.fault 为 16 位报警位图，与 com.klst.pool.enums.DeviceFaultEnum 一致）。
# fault = 0 表示正常；非 0 时从 bit0 起由小到大解析全部置位 bit，多个报警并存，
# 以 "; " 连接；bit12~15 暂未定义，置位时按 "Unknown alarm (bit N)" 兜底。
FAULT_FLAGS: tuple[tuple[int, str], ...] = (
    (0x0001, "HIGH TDS -SEE MANUAL"),    # bit0  原水 TDS 过高，详见说明书
    (0x0002, "INTERNAL TEMP HIGH"),      # bit1  机内温度过高
    (0x0004, "LOW TDS -SEE MANUAL"),     # bit2  原水 TDS 过低，详见说明书
    (0x0008, "NO OUTPUT-SEE MANUAL"),    # bit3  无产出，详见说明书
    (0x0010, "WATER FLOW FAULT"),        # bit4  水流故障
    (0x0020, "WATER TEMP HIGH"),         # bit5  水温过高
    (0x0040, "WATER TEMP LOW"),          # bit6  水温过低
    (0x0080, "WATER TEMP HIGH FAST"),    # bit7  水温快速升高
    (0x0100, "T/FORMER TEMP HIGH"),      # bit8  T/FORMER 温度过高
    (0x0200, "LON OUT-SEE MANUAL"),      # bit9  离子输出异常，详见说明书
    (0x0400, "EXTREMELY HIGH SALT"),     # bit10 盐度极高
    (0x0800, "CHECK IONISER RODS"),      # bit11 请检查电离电极棒
)


def fault_list(code) -> list[str] | None:
    """按 bit 由小到大解析 16 位报警位图；无报警返回空列表 []，无法解析返回 None。"""
    try:
        value = int(code) & 0xFFFF  # 按无符号 16 位解析，避免负值（符号位扩展）影响位判断
    except (TypeError, ValueError):
        return None
    faults = [desc for flag, desc in FAULT_FLAGS if value & flag]
    for bit in range(12, 16):
        if value & (1 << bit):
            faults.append(f"Unknown alarm (bit {bit})")
    return faults


def fault_text(code) -> str | None:
    """返回 "Normal"（无故障）或用 "; " 拼接的所有当前报警；无法解析返回 None。"""
    if code is None:
        return "Normal"
    faults = fault_list(code)
    if faults is None:
        return None
    return "; ".join(faults) if faults else "Normal"


# 泳池灯类型（App 里选择的 "light type"，设备通过插座的 "manufacturer" 字段上报）。
# 每种灯把设备认识的颜色/灯光秀编码映射到 Home Assistant 里显示的 effect 名称。
# 注意：灯必须在点亮状态下才会换颜色，所以给关闭的灯选颜色时会先把它打开。
LIGHT_PROFILES: dict[str, dict[str, str]] = {
    "AQUAQUIP_INS": {  # Aqua-Quip InstaTouch（也适用于 Waterco 灯）
        "L2_AQUA": "Aqua",
        "L2_BLUE": "Blue",
        "L2_GREEN": "Green",
        "L2_GOLD": "Gold",
        "L2_MAGENTA": "Magenta",
        "L2_RED": "Red",
        "L2_WHITE": "White",
        "L2_SEASIDE": "Seaside",
        "L2_SLOW_SCROLL": "Slow scroll",
        "L2_FAST_SCROLL": "Fast scroll",
        "L2_FIREWORKS": "Fireworks",
        "L2_DISCO": "Disco",
        "L2_FLASH": "Flash",
    },
}
# App 中的灯类型名称，用于面板上显示「当前设置的是哪种灯」
LIGHT_TYPE_NAMES: dict[str, str] = {
    "AQUAQUIP_INS": "Aqua-Quip InstaTouch",
    "SINGLE_COLOUR": "Single colour",
}
