"""盐氯机控制：电源模式、输出、冬季/SPA 模式、pH 投药、增压、盐测。

设计要点：
- 每个控件只在设备上报了它所驱动的属性时才创建，因此普通控制器（无盐池）
  不会凭空出现盐氯机实体。
- 所有设置都按 Pool IQ App 完全相同的格式写入；增压和盐测是设备功能调用
  （optionRequest，菜单 M4 / M10），也与 App 发送的一致。
- 本文件提供选择器(select)、数值(number)、开关(switch)、按钮(button)四类实体
  及对应的工厂函数，由各平台文件调用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.components.number import (
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.exceptions import HomeAssistantError

from .coordinator import PoolIQCoordinator
from .entity import PoolIQEntity

# 判断设备是否带盐氯机的标志属性：只要上报了 OutputSetPoint 就是盐氯机
CHLORINATOR_MARKER = "OutputSetPoint"


# --------------------------------------------------------------------- 选择器 select


@dataclass(frozen=True, kw_only=True)
class ChlorSelectDescription(SelectEntityDescription):
    prop: str
    choices: dict[str, str]  # HA 显示标签 -> 写入设备的值


CHLOR_SELECTS: tuple[ChlorSelectDescription, ...] = (
    ChlorSelectDescription(
        key="PowerMode_ctl",
        prop="PowerMode",
        name="Chlorinator mode",
        icon="mdi:power",
        choices={"On": "ON", "Off": "OFF", "Auto": "AUTO"},
    ),
    ChlorSelectDescription(
        key="ReriodSet_ctl",
        prop="ReriodSet",
        name="Timer cycle",
        icon="mdi:timer-outline",
        entity_category=EntityCategory.CONFIG,
        choices={"Single": "SINGLE_CYCLE", "Double": "DOUBLE_CYCLE"},
    ),
)

# 工作模式显示名 → 设备上报值（NULL 表示普通模式）
WORK_MODES = {"Normal": "NULL", "Winter": "WINTER", "Spa": "SPA"}
# 每种特殊工作模式对应的 (开关属性, 该模式输出设定值属性)
MODE_SWITCH = {"WINTER": ("WinterMode", "WinterModeSet"), "SPA": ("SpaMode", "SpaModeSet")}


def active_mode(coordinator: PoolIQCoordinator) -> str:
    """从设备上报的 WorkMode 推断当前处于 NULL(普通) / WINTER / SPA。"""
    props = (coordinator.data or {}).get("properties") or {}
    mode = str((props.get("WorkMode") or {}).get("value", "NULL")).upper()
    return mode if mode in MODE_SWITCH else "NULL"


class WorkModeSelect(PoolIQEntity, SelectEntity):
    """Normal / Winter / Spa 工作模式；跟随设备上报，因此 App 端改动也能同步显示。"""

    _attr_icon = "mdi:pool"
    _attr_options = list(WORK_MODES)
    _attr_name = "Work mode"

    def __init__(self, coordinator: PoolIQCoordinator) -> None:
        super().__init__(coordinator, "WorkMode_ctl")

    @property
    def current_option(self) -> str | None:
        props = (self.coordinator.data or {}).get("properties") or {}
        raw = str((props.get("WorkMode") or {}).get("value", "")).upper()
        for label, value in WORK_MODES.items():
            if raw == value:
                return label
        return None  # boost、盐测等特殊模式由 Special mode 传感器显示

    async def async_select_option(self, option: str) -> None:
        target = WORK_MODES[option]
        current = active_mode(self.coordinator)
        if target == current:
            return
        props = (self.coordinator.data or {}).get("properties") or {}
        # 切换模式时输出设定值会变，先清掉暂存的旧输出，让设备上报决定
        self.coordinator.forget_pending("OutputSetPoint", "WorkMode")
        # 设备为每个特殊模式各配一个开关，切换前先关掉当前模式的开关
        if current in MODE_SWITCH:
            switch, _ = MODE_SWITCH[current]
            show = {"WorkMode": "NULL"} if target == "NULL" else None
            await self.coordinator.async_write({switch: "OFF"}, show=show)
        elif target == "NULL":
            # 起点未知时，确保两个模式开关都关掉
            await self.coordinator.async_write({"WinterMode": "OFF"}, show={"WorkMode": "NULL"})
            await self.coordinator.async_write({"SpaMode": "OFF"})
        if target in MODE_SWITCH:
            switch, set_key = MODE_SWITCH[target]
            show = {"WorkMode": target}
            level = (props.get(set_key) or {}).get("value")
            if level is not None:
                show["OutputSetPoint"] = level
            await self.coordinator.async_write({switch: "ON"}, show=show)


class ChlorSelect(PoolIQEntity, SelectEntity):
    """由 ChlorSelectDescription 定义的普通选择实体（电源模式、定时周期）。"""

    entity_description: ChlorSelectDescription

    def __init__(self, coordinator: PoolIQCoordinator, desc: ChlorSelectDescription) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc
        self._attr_options = list(desc.choices)

    @property
    def current_option(self) -> str | None:
        value = self._prop_value(self.entity_description.prop)
        for label, raw in self.entity_description.choices.items():
            if str(value).upper() == raw:
                return label
        return None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_write(
            {self.entity_description.prop: self.entity_description.choices[option]}
        )


# --------------------------------------------------------------------- 数值 number


@dataclass(frozen=True, kw_only=True)
class ChlorNumberDescription(NumberEntityDescription):
    prop: str


CHLOR_NUMBERS: tuple[ChlorNumberDescription, ...] = (
    ChlorNumberDescription(
        key="WinterModeSet_ctl",
        prop="WinterModeSet",
        name="Winter mode output",
        icon="mdi:snowflake",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
    ),
    ChlorNumberDescription(
        key="SpaModeSet_ctl",
        prop="SpaModeSet",
        name="Spa mode output",
        icon="mdi:hot-tub",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
    ),
    ChlorNumberDescription(
        key="pHRunForPerDay_ctl",
        prop="pHRunForPerDay",
        name="pH1 run time",
        icon="mdi:timer-outline",
        native_min_value=0,
        native_max_value=1440,
        native_step=1,
        native_unit_of_measurement="min/day",
        mode=NumberMode.BOX,
    ),
)


class ActiveOutputNumber(PoolIQEntity, NumberEntity):
    """当前工作模式的输出设定值：普通模式用 OutputSetPoint，冬季/SPA 用各自设定值。"""

    _attr_name = "Output setpoint"
    _attr_icon = "mdi:water-percent"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PoolIQCoordinator) -> None:
        super().__init__(coordinator, "OutputSetPoint_ctl")

    def _setting(self) -> str:
        """根据当前工作模式返回应读写的输出属性名。"""
        mode = active_mode(self.coordinator)
        return MODE_SWITCH[mode][1] if mode in MODE_SWITCH else "OutputSetPoint"

    @property
    def native_value(self) -> float | None:
        # 设备把当前模式的输出统一上报为 OutputSetPoint（如冬季时显示 70）
        item = self._prop("OutputSetPoint") or self._prop(self._setting()) or {}
        raw = item.get("numberValue", item.get("value"))
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"applies_to": {"OutputSetPoint": "Normal", "WinterModeSet": "Winter",
                               "SpaModeSet": "Spa"}[self._setting()]}

    async def async_set_native_value(self, value: float) -> None:
        level = int(round(value))
        await self.coordinator.async_write({self._setting(): level},
                                           show={"OutputSetPoint": level})


class ChlorNumber(PoolIQEntity, NumberEntity):
    """由 ChlorNumberDescription 定义的普通数值实体。"""

    entity_description: ChlorNumberDescription

    def __init__(self, coordinator: PoolIQCoordinator, desc: ChlorNumberDescription) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def native_value(self) -> float | None:
        item = self._prop(self.entity_description.prop) or {}
        raw = item.get("numberValue", item.get("value"))
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_write({self.entity_description.prop: int(round(value))})


class BoostHours(PoolIQEntity, RestoreNumber):
    """从 Home Assistant 启动增压时的时长（小时）；值保存在 HA 本地，可重启恢复。"""

    _attr_name = "Boost duration"
    _attr_icon = "mdi:rocket-launch-outline"
    _attr_native_min_value = 1
    _attr_native_max_value = 24
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PoolIQCoordinator) -> None:
        super().__init__(coordinator, "boost_hours")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()  # 恢复上次保存的时长
        if last and last.native_value:
            self.coordinator.boost_hours = int(last.native_value)

    @property
    def native_value(self) -> float:
        return float(self.coordinator.boost_hours)

    async def async_set_native_value(self, value: float) -> None:
        if self.coordinator.boost_ends is not None:
            raise HomeAssistantError("Stop boost before changing its duration.")
        self.coordinator.boost_hours = int(value)
        self.async_write_ha_state()


class PhAmount(PoolIQEntity, RestoreNumber):
    """pH2 投药量（mL）；只有按下「Start Prime / Demand Dosing」时才会真正下发。"""

    _attr_name = "pH2 Prime / Demand amount"
    _attr_icon = "mdi:beaker-outline"
    _attr_native_min_value = 10
    _attr_native_max_value = 2000
    _attr_native_step = 10
    _attr_native_unit_of_measurement = "mL"
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PoolIQCoordinator) -> None:
        super().__init__(coordinator, "ph_amount")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value:
            self.coordinator.ph_amount = int(last.native_value)

    @property
    def native_value(self) -> float:
        return float(self.coordinator.ph_amount)

    async def async_set_native_value(self, value: float) -> None:
        # 仅本地暂存，不写设备
        self.coordinator.ph_amount = int(value)
        self.async_write_ha_state()


# -------------------------------------------------------------------- 开关 switch


@dataclass(frozen=True, kw_only=True)
class ChlorSwitchDescription(SwitchEntityDescription):
    prop: str
    on_value: str = "ON"
    off_value: str = "OFF"


CHLOR_SWITCHES: tuple[ChlorSwitchDescription, ...] = (
    ChlorSwitchDescription(key="pHSwitch_ctl", prop="pHSwitch", name="pH dosing",
                           icon="mdi:beaker-outline"),
)


class ChlorSwitch(PoolIQEntity, SwitchEntity):
    """由 ChlorSwitchDescription 定义的开关（如 pH 投药开关）。"""

    entity_description: ChlorSwitchDescription

    def __init__(self, coordinator: PoolIQCoordinator, desc: ChlorSwitchDescription) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def is_on(self) -> bool | None:
        value = self._prop_value(self.entity_description.prop)
        if value is None:
            return None
        return str(value).upper() in (self.entity_description.on_value, "1")

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_write(
            {self.entity_description.prop: self.entity_description.on_value}
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_write(
            {self.entity_description.prop: self.entity_description.off_value}
        )


# -------------------------------------------------------------------- 按钮 button


class ChlorButton(PoolIQEntity, ButtonEntity):
    """按 Pool IQ App 的方式调用设备功能（增压、盐测、pH 投药启停）。"""

    def __init__(self, coordinator: PoolIQCoordinator, desc: ButtonEntityDescription) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    async def async_press(self) -> None:
        key = self.entity_description.key
        hours = self.coordinator.boost_hours
        if key == "boost_start":
            # App 在按启动前会先打开增压屏幕（菜单 M4）
            await self.coordinator.async_invoke(
                "optionRequest", {"menu": "M4", "button": "NULL", "param": "NULL"}
            )
            await self.coordinator.async_invoke(
                "optionRequest",
                {"menu": "M4", "button": "CHLORBOOST=START", "param": f"RUNHOURS={hours}"},
                wait=False,
            )
            self.coordinator.set_boost(time.time() + hours * 3600)
            self.coordinator.hold("SpecMode", 2)
        elif key == "boost_stop":
            await self.coordinator.async_invoke(
                "optionRequest",
                {"menu": "M4", "button": "CHLORBOOST=STOP", "param": f"RUNHOURS={hours}"},
                wait=False,
            )
            self.coordinator.set_boost(None)
            self.coordinator.hold("SpecMode", 0)
        elif key == "ph_start":
            # 与 App 相同：写入投药量即启动一次投药
            await self.coordinator.async_write({"pHRunAtDose": self.coordinator.ph_amount})
        elif key == "ph_stop":
            await self.coordinator.async_write({"pHRunLeft": 0})
        elif key == "salt_test":
            # 打开盐度测试屏幕（菜单 M10）即开始测试
            await self.coordinator.async_invoke(
                "optionRequest", {"menu": "M10", "button": "NULL", "param": "NULL"}
            )


CHLOR_BUTTONS: tuple[ButtonEntityDescription, ...] = (
    ButtonEntityDescription(key="boost_start", name="Start boost", icon="mdi:rocket-launch"),
    ButtonEntityDescription(key="boost_stop", name="Stop boost", icon="mdi:stop-circle-outline"),
    ButtonEntityDescription(key="salt_test", name="Test Salt Level", icon="mdi:shaker-outline"),
    ButtonEntityDescription(key="ph_start", name="Start Prime / Demand Dosing", icon="mdi:play-circle-outline"),
    ButtonEntityDescription(key="ph_stop", name="Stop Prime / Demand Dosing", icon="mdi:stop-circle-outline"),
)


# ---------------------------------------------------------------- 工厂函数


def is_chlorinator(coordinator: PoolIQCoordinator) -> bool:
    """协调器是否代表一台盐氯机。"""
    return coordinator.has(CHLORINATOR_MARKER)


def chlor_selects(c: PoolIQCoordinator) -> list[SelectEntity]:
    ents: list[SelectEntity] = [ChlorSelect(c, d) for d in CHLOR_SELECTS if c.has(d.prop)]
    if is_chlorinator(c) and c.has("WorkMode"):
        ents.insert(1, WorkModeSelect(c))
    return ents


def chlor_numbers(c: PoolIQCoordinator) -> list[NumberEntity]:
    ents: list[NumberEntity] = [ChlorNumber(c, d) for d in CHLOR_NUMBERS if c.has(d.prop)]
    if is_chlorinator(c):
        ents.insert(0, ActiveOutputNumber(c))
        ents.append(BoostHours(c))
        if c.has("pHSwitch"):
            ents.append(PhAmount(c))
    return ents


def chlor_switches(c: PoolIQCoordinator) -> list[ChlorSwitch]:
    return [ChlorSwitch(c, d) for d in CHLOR_SWITCHES if c.has(d.prop)]


def chlor_buttons(c: PoolIQCoordinator) -> list[ChlorButton]:
    return [ChlorButton(c, d) for d in CHLOR_BUTTONS] if is_chlorinator(c) else []
