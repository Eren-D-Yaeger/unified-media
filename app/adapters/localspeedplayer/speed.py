# 迁移来源：LocalSpeedPlayer/src/local_speed_player/core/speed.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""倍速校验与步进逻辑（纯函数，可被自动化测试完整覆盖）。

设计要点：
- 内部统一使用"百分之一倍"的整数单位（units）表示倍速，彻底规避浮点累计误差。
  例如 2.5x -> 250，2.65x -> 265。
- 对外暴露的 value 为 float，仅用于显示与交给播放内核。
"""
from __future__ import annotations

from dataclasses import dataclass

from .player_config import (
    SPEED_MAX,
    SPEED_MIN,
    SPEED_STEP,
    SPEED_UNITS_MAX,
    SPEED_UNITS_MIN,
    SPEED_UNITS_STEP,
)

__all__ = [
    "SPEED_MIN",
    "SPEED_MAX",
    "SPEED_STEP",
    "SPEED_UNITS_MIN",
    "SPEED_UNITS_MAX",
    "SPEED_UNITS_STEP",
    "SpeedValidation",
    "to_units",
    "from_units",
    "clamp_units",
    "clamp_speed",
    "step_up",
    "step_down",
    "validate_input",
    "format_speed",
]


def to_units(value: float) -> int:
    """float 倍速 -> 整数单位（百分之一倍）。"""
    return int(round(float(value) * 100))


def from_units(units: int) -> float:
    """整数单位 -> float 倍速。"""
    return int(units) / 100.0


def clamp_units(units: int) -> int:
    """把整数单位夹紧到 [最小, 最大] 区间。"""
    units = int(units)
    if units < SPEED_UNITS_MIN:
        return SPEED_UNITS_MIN
    if units > SPEED_UNITS_MAX:
        return SPEED_UNITS_MAX
    return units


def clamp_speed(value: float) -> float:
    return from_units(clamp_units(to_units(value)))


def step_up(units: int, steps: int = 1) -> int:
    """增加倍速，每次 0.10x。到达上限后再增加保持不变。"""
    return clamp_units(int(units) + SPEED_UNITS_STEP * int(steps))


def step_down(units: int, steps: int = 1) -> int:
    """降低倍速，每次 0.10x。到达下限后再降低保持不变。"""
    return clamp_units(int(units) - SPEED_UNITS_STEP * int(steps))


def format_speed(value: float) -> str:
    """统一显示格式：保留两位小数，例如 2.60。"""
    return f"{from_units(to_units(value)):.2f}"


@dataclass(frozen=True)
class SpeedValidation:
    """倍速输入校验结果。"""

    ok: bool
    units: int = 0
    value: float = 0.0
    message: str = ""
    # 校验通过时给出规整后的展示文本，例如输入 "2.6" -> "2.60"
    raw_numeric: float | None = None

    @property
    def text(self) -> str:
        return format_speed(self.value) if self.ok else ""


def _parse_number(text: str) -> float | None:
    """尝试把用户输入解析成 float，失败返回 None。

    允许末尾出现 x / × / X / 倍 等修饰符。
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    # 去掉常见的倍速修饰符
    for suffix in ("倍速", "倍", "x", "X", "×", "*", " "):
        while s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    for prefix in ("速度", "倍速"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def validate_input(text: str) -> SpeedValidation:
    """校验用户在输入框中输入的自定义倍速。

    规则：
    - 支持 1 位或 2 位小数（2.6 / 2.65 / 2 / 6.00）；
    - 范围 0.25 ~ 6.00，超出即拒绝并给出提示；
    - 字母、空值、负数、超过两位小数一律拒绝。
    """
    raw = str(text).strip() if text is not None else ""
    if not raw:
        return SpeedValidation(False, message=f"请输入 {SPEED_MIN:.2f} ~ {SPEED_MAX:.2f} 之间的倍速")

    # 小数位数检查（先于数值解析，避免 "2.651" 被四舍五入后放行）
    body = raw
    for suffix in ("倍速", "倍", "x", "X", "×", "*", " "):
        while body.endswith(suffix):
            body = body[: -len(suffix)].strip()
    body = body.lstrip("+")
    if body.startswith("-"):
        return SpeedValidation(False, message="倍速不能为负数")
    if body.count(".") > 1:
        return SpeedValidation(False, message="倍速格式不正确，最多包含一个小数点")
    if "." in body and len(body.split(".", 1)[1]) > 2:
        return SpeedValidation(False, message="倍速最多保留两位小数")

    value = _parse_number(raw)
    if value is None:
        return SpeedValidation(False, message="无法识别的倍速，请输入数字，例如 2.65")

    units = to_units(value)
    # 注意：这里不用 clamp，而是明确拒绝越界值
    if units < SPEED_UNITS_MIN:
        return SpeedValidation(False, message=f"倍速不能低于 {SPEED_MIN:.2f}x")
    if units > SPEED_UNITS_MAX:
        return SpeedValidation(False, message=f"倍速不能高于 {SPEED_MAX:.2f}x")

    final_units = clamp_units(units)
    return SpeedValidation(
        True,
        units=final_units,
        value=from_units(final_units),
        message="",
        raw_numeric=value,
    )
