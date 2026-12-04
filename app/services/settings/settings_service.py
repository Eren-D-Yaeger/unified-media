"""应用设置服务（纯 Python，零 Qt 依赖）。

职责：读写 ``<数据目录>\\config\\settings.json``，向播放器 / 下载器 / UI 提供配置。

设计要点（延续旧项目 LocalSpeedPlayer 已验证的做法）：
- **原子写入**：先写同目录临时文件再 ``os.replace``，断电不会留下半截 JSON；
- **默认值兜底**：文件缺失或 JSON 损坏时回落到默认值，不抛异常给 UI；
- **逐字段收敛**：载入后对已知字段做类型/范围校正，手写非法值不会让程序崩；
- **schema_version + 迁移**：旧实现只写不读，新项目必须能识别旧版本；
- 敏感字段（cookie / token / password）写入日志时必须脱敏（见 ``SENSITIVE_KEYS``）。

本模块**不得** import PySide6——V3 的 `下载核心可脱离 GUI 独立运行` 依赖这一点。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION: int = 1

#: 写日志/导出时需要脱敏的键名（小写包含匹配）。
SENSITIVE_KEYS: tuple[str, ...] = (
    "cookie", "token", "password", "secret", "authorization",
    # 在线翻译 API 的 Key：一旦有人把设置导出到日志/诊断就会明文
    "api_key",
)

THEME_CHOICES: tuple[str, ...] = ("dark", "light")

#: 画质档位（与旧下载器 QUALITY_OPTIONS 对齐，V4 会补齐完整列表）。
QUALITY_CHOICES: tuple[str, ...] = (
    "最佳画质",
    "1080P",
    "720P",
    "480P",
    "仅音频MP3",
)

SPEED_MIN_PERCENT: int = 25
SPEED_MAX_PERCENT: int = 600
VOLUME_MIN: int = 0
VOLUME_MAX: int = 100
CONCURRENCY_MIN: int = 1
CONCURRENCY_MAX: int = 8


def default_settings() -> dict[str, Any]:
    """返回一份全新的默认设置（每次调用都是独立副本）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        # 外观
        "theme": "dark",
        "language": "zh_CN",
        # 播放器
        "volume": 100,
        "muted": False,
        "speed_percent": 100,
        "seek_step_seconds": 5.0,
        "volume_step": 5,
        "remember_position": True,
        "recent_files": [],
        "resume": {},
        # 下载器
        "download_dir": "",
        "quality": "最佳画质",
        "concurrency": 3,
        "proxy": "",
        "cookie_file": "",
        "write_thumbnail": False,
        "write_metadata": False,
        "write_subtitles": False,
        # 视频页签链接框的草稿（1.5.0）：只存用户**输入原文**，
        # 不存抖音解析出来的签名直链（那些地址会过期，写进配置等于下次打开就是坏链接）。
        "video_urls_draft": "",
        # 高级
        "log_level": "INFO",
        # 播放器硬解 / 字幕字号（设置页有 UI，但此前**没进白名单**→ 改完不持久）
        "hwdec": "auto-safe",
        "subtitle_scale_percent": 100,
        # AI 字幕（同上：一直是"能改但不保存"，重启回到默认）
        "ai_model_size": "small",
        "ai_device": "auto",
        "ai_language": "auto",
        "ai_python": "",
        # 翻译：空串表示"未设置，由程序自动判断"（有文本模型就默认高精度）
        "translate_mode": "",
        "translate_engine": "argos",
        # 在线翻译 API（1.2.0）。默认值必须与 translate_backend 的常量一致：
        # 这里不直接 import 是为了不把 ctranslate2 相关模块拖进设置层，
        # 但 tests/unit/test_settings_service.py 有断言锁死两者一致。
        "api_provider": "hunyuan-gateway",
        "api_base_url": "http://127.0.0.1:3065/v1",
        "api_model": "deepseek-v4.1-flash",
        "api_key": "",
        "api_timeout_s": 120,
        # 翻译方向 / 质量 / 术语表 / 失败降级（1.3.0）。
        # 1.2.0 的教训：翻译面板会写 ``translate_src`` / ``translate_dst``，
        # 但这两个键**不在**白名单里，于是 ``sanitize()`` 静默丢弃 → "面板记住了
        # 方向"只在内存里成立，重启就回到默认。凡是 UI 会写的键都必须在这里登记。
        "translate_src": "auto",  # 自动识别（面板/一键翻译都优先用它）
        "translate_dst": "zh",
        "translate_quality": "standard",  # fast=窗口4 / standard=8 / fine=12
        "glossary_path": "",  # 术语词典 JSON（从翻译面板搬到设置）
        "translate_fallback_enabled": True,
        # 本地失败是否允许改用在线服务：**默认关**——勾选等于把字幕全文外发，
        # 必须是用户的显式选择，不能因为本地模型没装就"自动上云"。
        "translate_fallback_allow_online": False,
        # 字幕显示方式：True = 双语（原文上、译文下）；False = 仅译文
        "translate_bilingual": True,
    }


def _clamp_int(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    """把任意输入收敛成 [minimum, maximum] 内的整数。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    if isinstance(value, bool):
        return fallback
    return max(minimum, min(maximum, number))


def _clamp_float(value: Any, minimum: float, maximum: float, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if isinstance(value, bool):
        return fallback
    return max(minimum, min(maximum, number))


def _as_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    if isinstance(value, int):
        return bool(value)
    return fallback


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, (str, Path))]


def _as_seconds_map(value: Any) -> dict[str, float]:
    """``resume``/``positions`` 类映射：只保留 str -> 正数。"""
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for key, raw in value.items():
        if not isinstance(key, str):
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if seconds <= 0:
            continue
        result[key] = seconds
    return result


def _as_choice(value: Any, choices: tuple[str, ...], fallback: str) -> str:
    if isinstance(value, str) and value in choices:
        return value
    return fallback


def sanitize(raw: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """把任意来源的字典收敛为合法的设置字典。

    Args:
        raw: 从磁盘或调用方拿到的原始数据（可能缺键、类型错误、越界）。
        defaults: 默认值（提供 fallback 与键白名单）。

    Returns:
        完整设置字典：``defaults`` 的全部键都存在且类型正确；未知键被丢弃。
    """
    result = copy.deepcopy(defaults)

    result["schema_version"] = _clamp_int(raw.get("schema_version", SCHEMA_VERSION), 0, 9999, SCHEMA_VERSION)
    result["theme"] = _as_choice(raw.get("theme"), THEME_CHOICES, defaults["theme"])
    result["language"] = raw.get("language") if isinstance(raw.get("language"), str) else defaults["language"]

    result["volume"] = _clamp_int(raw.get("volume"), VOLUME_MIN, VOLUME_MAX, defaults["volume"])
    result["muted"] = _as_bool(raw.get("muted"), defaults["muted"])
    result["speed_percent"] = _clamp_int(
        raw.get("speed_percent"), SPEED_MIN_PERCENT, SPEED_MAX_PERCENT, defaults["speed_percent"]
    )
    result["seek_step_seconds"] = _clamp_float(
        raw.get("seek_step_seconds"), 1.0, 120.0, defaults["seek_step_seconds"]
    )
    result["volume_step"] = _clamp_int(raw.get("volume_step"), 1, 20, defaults["volume_step"])
    result["remember_position"] = _as_bool(raw.get("remember_position"), defaults["remember_position"])
    result["recent_files"] = _as_str_list(raw.get("recent_files"))[:20]
    result["resume"] = _as_seconds_map(raw.get("resume"))

    download_dir = raw.get("download_dir")
    result["download_dir"] = download_dir if isinstance(download_dir, str) else defaults["download_dir"]
    result["quality"] = _as_choice(raw.get("quality"), QUALITY_CHOICES, defaults["quality"])
    result["concurrency"] = _clamp_int(
        raw.get("concurrency"), CONCURRENCY_MIN, CONCURRENCY_MAX, defaults["concurrency"]
    )
    result["proxy"] = raw.get("proxy") if isinstance(raw.get("proxy"), str) else defaults["proxy"]
    result["cookie_file"] = raw.get("cookie_file") if isinstance(raw.get("cookie_file"), str) else defaults["cookie_file"]
    result["write_thumbnail"] = _as_bool(raw.get("write_thumbnail"), defaults["write_thumbnail"])
    result["write_metadata"] = _as_bool(raw.get("write_metadata"), defaults["write_metadata"])
    result["write_subtitles"] = _as_bool(raw.get("write_subtitles"), defaults["write_subtitles"])
    # 1.5.0：视频链接框草稿。和其它 UI 会写的键一样**必须显式回填**（否则"能写盘、
    # 重启就没"）。长度封顶 4000：用户可能把整份分享文案/日志粘进来，不截断会让
    # settings.json 无上限膨胀；截断放在收敛层，调用方不必自己判长度。
    draft = raw.get("video_urls_draft")
    result["video_urls_draft"] = (
        draft[:4000] if isinstance(draft, str) else defaults["video_urls_draft"]
    )

    level = raw.get("log_level")
    result["log_level"] = level if isinstance(level, str) and level.upper() in (
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    ) else defaults["log_level"]

    # ---- 播放器/AI/翻译的键（此前不在白名单里：UI 能改、磁盘能写，
    #      但 load() 时被丢弃 → 表现为"改完重启就回到默认"）----
    for key in ("hwdec", "ai_model_size", "ai_device", "ai_language", "ai_python",
                "translate_mode", "translate_engine", "api_provider", "api_base_url",
                "api_model", "api_key",
                # 1.3.0：翻译方向 / 质量 / 术语词典。
                # 语言码**不做枚举校验**：目标语言允许用户手输任意语言码
                # （面板是 editable 下拉），写死白名单会把它丢回默认。
                "translate_src", "translate_dst", "translate_quality", "glossary_path"):
        value = raw.get(key)
        result[key] = value if isinstance(value, str) else defaults[key]

    # 1.3.0：失败降级两个开关（沿用 _as_bool，兼容 "1"/"true"/1 等手写值）
    result["translate_fallback_enabled"] = _as_bool(
        raw.get("translate_fallback_enabled"), defaults["translate_fallback_enabled"]
    )
    result["translate_fallback_allow_online"] = _as_bool(
        raw.get("translate_fallback_allow_online"), defaults["translate_fallback_allow_online"]
    )

    result["subtitle_scale_percent"] = _clamp_int(
        raw.get("subtitle_scale_percent"), 50, 300, defaults["subtitle_scale_percent"]
    )
    result["translate_bilingual"] = _as_bool(
        raw.get("translate_bilingual"), defaults["translate_bilingual"]
    )
    result["api_timeout_s"] = _clamp_int(
        raw.get("api_timeout_s"), 5, 3600, defaults["api_timeout_s"]
    )

    return result


def migrate(raw: dict[str, Any]) -> dict[str, Any]:
    """按 ``schema_version`` 迁移旧配置。

    当前只有 v1；保留该函数是为了让后续版本有唯一明确的迁移入口
    （旧项目 ``settings.py`` 的 ``version`` 字段只写不读，导致无法迁移）。
    """
    version = raw.get("schema_version")
    try:
        version_int = int(version) if version is not None else 0
    except (TypeError, ValueError):
        version_int = 0

    migrated = dict(raw)
    if version_int < 1:
        # v0 / 缺失：旧播放器的 settings.json 无 schema_version。
        migrated.setdefault("theme", "dark")
        migrated["schema_version"] = 1

    return migrated


def redact(value: Any) -> Any:
    """递归脱敏设置字典（供日志/诊断导出使用）。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in SENSITIVE_KEYS) and item:
                out[str(key)] = "***"
            else:
                out[str(key)] = redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


@dataclass
class SettingsService:
    """JSON 设置读写服务。

    Args:
        settings_file: 配置文件路径。
        defaults: 默认设置提供器（测试可注入），默认 :func:`default_settings`。
        on_change: 可选回调，键值变化后触发（UI 层自行桥接为 Qt 信号）。
    """

    settings_file: Path
    defaults_factory: Callable[[], dict[str, Any]] = default_settings
    on_change: Callable[[str, Any], None] | None = None

    def __post_init__(self) -> None:
        self.settings_file = Path(self.settings_file)
        self._defaults: dict[str, Any] = self.defaults_factory()
        self._data: dict[str, Any] = copy.deepcopy(self._defaults)

    # ---- 读取 -----------------------------------------------------------
    def load(self) -> dict[str, Any]:
        """从磁盘载入设置；任何错误都回落到默认值（不抛异常）。"""
        raw: dict[str, Any] = {}
        if self.settings_file.exists():
            try:
                text = self.settings_file.read_text(encoding="utf-8")
                loaded = json.loads(text) if text.strip() else {}
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                raw = {}

        self._data = sanitize(migrate(raw), self._defaults)
        return dict(self._data)

    def as_dict(self) -> dict[str, Any]:
        """返回当前内存中设置的浅拷贝。"""
        return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    # ---- 写入 -----------------------------------------------------------
    def set(self, key: str, value: Any) -> None:
        """设置单个键（不落盘，需调用 :meth:`save`）。"""
        if self._data.get(key) == value:
            return
        self._data[key] = value
        if self.on_change is not None:
            self.on_change(key, value)

    def update(self, values: dict[str, Any]) -> None:
        for key, value in values.items():
            self.set(key, value)

    def save(self) -> Path:
        """原子写入配置文件，返回实际写入路径。"""
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, ensure_ascii=False, indent=2, sort_keys=True)

        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(self.settings_file.parent),
            prefix=".settings-",
            suffix=".tmp",
            delete=False,
        )
        try:
            with handle as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(handle.name, self.settings_file)
        except BaseException:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise
        return self.settings_file

    def reset(self) -> dict[str, Any]:
        """恢复默认值（不落盘）。"""
        self._data = copy.deepcopy(self._defaults)
        return dict(self._data)
