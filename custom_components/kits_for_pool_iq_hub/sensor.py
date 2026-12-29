"""Sensor 平台：把设备上报的各种读数暴露为 Home Assistant 传感器。

分为两组：
- SENSORS：通用读数（水温、盐度、实际输出、工作模式、故障码、诊断信息等）；
- CHLORINATOR_SENSORS：仅当设备上报了相应属性时才创建的盐氯机专用读数。

每个读数由一个 PoolIQSensorDescription（数据描述）定义如何取值、缩放、映射，
PoolIQSensor 类按这个描述从协调器数据里计算出最终状态值。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfMass,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, fault_text
from .coordinator import PoolIQCoordinator
from .entity import PoolIQEntity


@dataclass(frozen=True, kw_only=True)
class PoolIQSensorDescription(SensorEntityDescription):
    """传感器描述，附加了适合本设备协议的取值规则。"""

    # 设备把某些值放大 10 倍上报（如 WaterTemp 368 表示 36.8℃），读取时除以该值
    divide: float = 1.0
    # "number" 用 numberValue（数值型属性）；"text" 用 value（枚举/字符串型）
    source: str = "number"
    # 可选：把上报代码翻译成友好名称，例如 {"NULL": "Normal"}
    value_map: dict[str, str] | None = None
    # 可选：从全部属性计算出的值（用于定时窗口这类派生的读数）
    value_fn: Callable[[dict[str, Any]], Any] | None = None
    # 仅当设备上报了这个属性时才创建该实体
    requires: str | None = None
    # 当读取的属性名与 key 不同时指定（key 同时用于构造 unique_id）
    prop: str | None = None


def _epoch(value):
    """把 Unix 时间戳（秒）转为 UTC datetime，供 HA 的时间戳传感器显示倒计时。"""
    if not isinstance(value, (int, float)):
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(value, tz=timezone.utc)


# 温度探针的读数属性 → 探针名称属性（设备允许给两个探针自定义标签）
TEMP_LABELS = {"WaterTemp": "TempNameA", "WaterTempB": "TempNameB"}

# 通用传感器定义表
SENSORS: tuple[PoolIQSensorDescription, ...] = (
    # --- 主要读数 ---
    PoolIQSensorDescription(
        key="WaterTemp",
        name="Water temperature A",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        divide=10.0,  # 上报值 ×10
    ),
    PoolIQSensorDescription(
        key="WaterTempB",
        name="Water temperature B",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        divide=10.0,
    ),
    PoolIQSensorDescription(
        key="SaltLevel",
        name="Salt level",
        native_unit_of_measurement="ppm",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:shaker-outline",
    ),
    PoolIQSensorDescription(
        key="ActualOutput",
        name="Actual output",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:water-percent",
    ),
    PoolIQSensorDescription(
        key="OutputSetPoint",
        name="Output setpoint",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:target",
    ),
    PoolIQSensorDescription(
        key="ChlorineProduction",
        name="Chlorine production",
        native_unit_of_measurement=UnitOfMass.GRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:flask-outline",
    ),
    PoolIQSensorDescription(
        key="COPPER_LEVEL",
        name="Copper level",
        native_unit_of_measurement="ppm",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:water-opacity",
        entity_registry_enabled_default=False,  # 默认禁用，需要用户手动启用
    ),
    # --- 模式 / 状态（文本型）---
    PoolIQSensorDescription(
        key="WorkMode", name="Work mode", source="text", icon="mdi:cog-outline",
        value_map={"NULL": "Normal", "SPA": "Spa", "WINTER": "Winter", "BOOST": "Boost",
                   "BACKWASH": "Backwash", "SALT_TEST": "Salt test", "SALT_ADD": "Salt add"}
    ),
    PoolIQSensorDescription(
        key="PowerMode", name="Power mode", source="text", icon="mdi:power"
    ),
    PoolIQSensorDescription(
        key="CellStatus", name="Cell status", source="text", icon="mdi:flash-outline"
    ),
    PoolIQSensorDescription(
        key="CellDirection",
        name="Cell direction",
        source="text",
        icon="mdi:swap-horizontal",
        entity_registry_enabled_default=False,
    ),
    # --- 诊断信息 ---
    PoolIQSensorDescription(
        key="WIFI_RSSI",
        name="WiFi signal",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:wifi",
        entity_registry_enabled_default=False,
    ),
    PoolIQSensorDescription(
        key="Fault",
        name="Fault code",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert-circle-outline",
    ),
    PoolIQSensorDescription(
        key="PumpRunningHours",
        name="Pump running hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    PoolIQSensorDescription(
        key="CellRunningHours",
        name="Cell running hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    PoolIQSensorDescription(
        key="PowerOnHours",
        name="Power on hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    PoolIQSensorDescription(
        key="software_ver",
        name="Firmware version",
        source="text",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:chip",
        entity_registry_enabled_default=False,
    ),
)


def _num(props: dict[str, Any], key: str) -> int | None:
    """从属性字典中取某个整数值；取不到返回 None。"""
    item = props.get(key) or {}
    raw = item.get("numberValue", item.get("value"))
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _timer(n: int) -> Callable[[dict[str, Any]], Any]:
    """生成一个计算第 n 组定时窗口（如 "08:00-16:00"）的函数。"""
    def fn(props: dict[str, Any]) -> str | None:
        parts = [_num(props, f"T{n}_{k}") for k in ("OnHH", "OnMM", "OffHH", "OffMM")]
        if any(p is None for p in parts):
            return None
        on_h, on_m, off_h, off_m = parts
        if (on_h, on_m) == (off_h, off_m):
            return "Off"
        return f"{on_h:02d}:{on_m:02d}-{off_h:02d}:{off_m:02d}"
    return fn


def _fault_status(props: dict[str, Any]) -> str | None:
    """把 16 位报警位图翻成文字；HA 状态上限 255 字符，超出时截断。"""
    text = fault_text((props.get("Fault") or {}).get("value"))
    return text[:255] if text is not None else None


# 仅在设备上报相应属性（由 requires 指定）时创建的盐氯机专用传感器
CHLORINATOR_SENSORS: tuple[PoolIQSensorDescription, ...] = (
    PoolIQSensorDescription(
        # 增压结束时间，协调器写入 BoostEndsAt，HA 显示为倒计时
        key="boost_ends",
        requires="OutputSetPoint",
        name="Boost ends",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:rocket-launch-outline",
        value_fn=lambda props: _epoch((props.get("BoostEndsAt") or {}).get("value")),
    ),
    PoolIQSensorDescription(
        # 盐度测试结果：设备与 Pool IQ App 在盐测结束时显示的 ppm 数值
        key="SaltTestResult",
        requires="OutputSetPoint",
        name="Salt reading",
        native_unit_of_measurement="ppm",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:shaker-outline",
    ),
    PoolIQSensorDescription(
        # 把故障码位图翻译成可读文字（如 "LOW TDS -SEE MANUAL; LON OUT-SEE MANUAL"）
        key="fault_status",
        prop="Fault",
        requires="Fault",
        name="Status",
        source="text",
        icon="mdi:alert-circle-outline",
        value_fn=_fault_status,
    ),
    PoolIQSensorDescription(
        # 电源板温度以整数度上报（26 = 26℃），与水温探针的 ×10 不同
        key="power_pack_temp",
        prop="internal_temperature",
        requires="internal_temperature",
        name="Power pack temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PoolIQSensorDescription(
        key="SpecMode",
        name="Special mode",
        source="text",
        icon="mdi:star-cog-outline",
        requires="OutputSetPoint",
        value_map={"0": "Normal", "1": "Backwash", "2": "Boost", "3": "Salt test",
                   "4": "Output test", "5": "Pump single"},
    ),
    PoolIQSensorDescription(
        key="ControlMode",
        name="Running on",
        source="text",
        icon="mdi:timer-cog-outline",
        requires="OutputSetPoint",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_map={"NULL": "Idle", "T1": "Timer 1", "T2": "Timer 2", "P1": "Pump timer 1",
                   "P2": "Pump timer 2", "EX": "External control", "HP": "Heat pump"},
    ),
    PoolIQSensorDescription(
        key="SaltTestLevel",
        name="Salt test result",
        native_unit_of_measurement="ppm",
        icon="mdi:shaker-outline",
        requires="SaltTestLevel",
    ),
    PoolIQSensorDescription(
        key="pHRunLeft",
        name="pH dose remaining",
        icon="mdi:timer-sand",
        requires="pHRunLeft",
    ),
    PoolIQSensorDescription(
        key="timer1",
        name="Timer 1",
        icon="mdi:clock-outline",
        requires="T1_OnHH",
        value_fn=_timer(1),
    ),
    PoolIQSensorDescription(
        key="timer2",
        name="Timer 2",
        icon="mdi:clock-outline",
        requires="T2_OnHH",
        value_fn=_timer(2),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PoolIQCoordinator = hass.data[DOMAIN][entry.entry_id]
    # 通用传感器全部创建
    entities = [PoolIQSensor(coordinator, desc) for desc in SENSORS]
    # 盐氯机传感器只在其 requires 属性出现时创建
    entities += [
        PoolIQSensor(coordinator, desc)
        for desc in CHLORINATOR_SENSORS
        if coordinator.has(desc.requires or desc.key)
    ]
    async_add_entities(entities)


class PoolIQSensor(PoolIQEntity, SensorEntity):
    """由描述对象定义的单个读数传感器。"""

    entity_description: PoolIQSensorDescription

    def __init__(
        self, coordinator: PoolIQCoordinator, description: PoolIQSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        # 若设备给温度探针起了自定义名字（如 "Spa Temp."），用它作为实体名
        label_key = TEMP_LABELS.get(description.key)
        if label_key:
            label = self._prop_value(label_key)
            if isinstance(label, str) and label.strip().lower() not in ("", "none", "null"):
                base = label.strip().rstrip(".").replace("Temp", "temperature")
                self._attr_name = base[0].upper() + base[1:].lower()

    @property
    def native_value(self):
        """根据描述里的规则，从协调器数据计算当前读数。"""
        desc = self.entity_description
        if desc.value_fn is not None:
            # 自定义计算函数（定时窗口、故障文字、增压倒计时等）
            return desc.value_fn((self.coordinator.data or {}).get("properties") or {})

        item = self._prop(desc.prop or desc.key)
        if item is None:
            return None

        if desc.source == "text":
            value = item.get("value")
            if desc.value_map and value is not None:
                return desc.value_map.get(str(value), value)
            return value

        # 数值型优先取 numberValue，没有则退回 value
        raw = item.get("numberValue")
        if raw is None:
            raw = item.get("value")
        if raw is None:
            return None
        try:
            raw = float(raw)
        except (TypeError, ValueError):
            return item.get("value")

        divisor = self.entity_description.divide
        if divisor and divisor != 1.0:
            return round(raw / divisor, 1)
        # 整数保持干净（去掉 .0）
        return int(raw) if raw == int(raw) else raw
