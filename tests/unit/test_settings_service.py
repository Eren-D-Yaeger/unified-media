"""单元测试：设置服务默认值与收敛（app.services.settings）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.settings.settings_service import (
    CONCURRENCY_MAX,
    SCHEMA_VERSION,
    SPEED_MAX_PERCENT,
    VOLUME_MAX,
    SettingsService,
    default_settings,
    redact,
    sanitize,
)

pytestmark = pytest.mark.unit


def test_defaults_are_readable_without_file(settings_service: SettingsService) -> None:
    """磁盘上没有 settings.json 时，读取返回完整默认值而不是抛异常。"""
    loaded = settings_service.load()

    assert loaded["schema_version"] == SCHEMA_VERSION
    assert loaded["theme"] in ("dark", "light")
    assert loaded["volume"] == 100
    assert loaded["speed_percent"] == 100
    assert loaded["remember_position"] is True
    assert loaded["recent_files"] == []
    assert loaded["resume"] == {}
    assert loaded["concurrency"] >= 1


def test_default_settings_returns_independent_copies() -> None:
    """默认值必须每次深拷贝，否则调用方改动会污染全局。"""
    first = default_settings()
    second = default_settings()

    first["recent_files"].append("C:/x.mp4")
    first["resume"]["C:/y.mp4"] = 12.5

    assert second["recent_files"] == []
    assert second["resume"] == {}


def test_get_with_default(settings_service: SettingsService) -> None:
    settings_service.load()

    assert settings_service.get("concurrency") == default_settings()["concurrency"]
    assert settings_service.get("no_such_key", "fallback") == "fallback"


def test_invalid_values_are_coerced(settings_service: SettingsService, app_paths) -> None:
    """手写非法值不能把程序带崩，必须收敛到合法范围。"""
    app_paths.config_dir.mkdir(parents=True, exist_ok=True)
    settings_service.settings_file.write_text(
        json.dumps(
            {
                "volume": -5,
                "speed_percent": 9999,
                "concurrency": 0,
                "seek_step_seconds": "abc",
                "theme": "霓虹紫",
                "quality": "不存在",
                "remember_position": "false",
                "recent_files": "不是列表",
                "resume": {"C:/a.mp4": "bad", "C:/b.mp4": 30},
                "log_level": "VERBOSE",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    loaded = settings_service.load()

    assert loaded["volume"] == 0  # 夹到下限
    assert loaded["speed_percent"] == SPEED_MAX_PERCENT  # 夹到上限
    assert loaded["concurrency"] == 1  # 夹到下限
    assert loaded["seek_step_seconds"] == default_settings()["seek_step_seconds"]
    assert loaded["theme"] == "dark"  # 非法选项回落
    assert loaded["quality"] == default_settings()["quality"]
    assert loaded["remember_position"] is False  # 字符串 "false" 正确解析
    assert loaded["recent_files"] == []
    assert loaded["resume"] == {"C:/b.mp4": 30.0}  # 只保留合法数值项
    assert loaded["log_level"] == "INFO"


def test_corrupted_json_falls_back_to_defaults(settings_service: SettingsService, app_paths) -> None:
    """JSON 损坏时不崩溃、回默认值。"""
    app_paths.config_dir.mkdir(parents=True, exist_ok=True)
    settings_service.settings_file.write_text("{ 这不是 JSON ", encoding="utf-8")

    loaded = settings_service.load()

    assert loaded == sanitize({}, default_settings())


def test_save_and_reload_roundtrip(settings_service: SettingsService) -> None:
    """保存后用新实例读回，值保持一致。"""
    settings_service.load()
    settings_service.set("volume", 42)
    settings_service.set("theme", "light")
    settings_service.set("concurrency", 5)
    written = settings_service.save()

    assert written.is_file()
    assert json.loads(written.read_text(encoding="utf-8"))["volume"] == 42

    reloaded = SettingsService(settings_file=settings_service.settings_file)
    data = reloaded.load()
    assert data["volume"] == 42
    assert data["theme"] == "light"
    assert data["concurrency"] == 5


def test_save_is_atomic_no_temp_left(settings_service: SettingsService, app_paths) -> None:
    """原子写入：写完后 config 目录里不残留 .tmp 文件。"""
    settings_service.load()
    settings_service.save()

    leftovers = [p.name for p in app_paths.config_dir.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_on_change_callback(settings_service: SettingsService) -> None:
    """变更回调只在实际变化时触发（UI 桥接依赖该语义）。"""
    seen: list[tuple[str, object]] = []
    settings_service.on_change = lambda key, value: seen.append((key, value))
    settings_service.load()

    settings_service.set("volume", 80)
    settings_service.set("volume", 80)  # 相同值不触发

    assert seen == [("volume", 80)]


def test_redact_hides_sensitive_keys() -> None:
    """脱敏：cookie/token/password 不出现在日志导出里。"""
    data = {
        "cookie_file": "D:/secret/cookies.txt",
        "nested": {"api_token": "abc123", "proxy": "http://127.0.0.1:7890"},
        "list": [{"password": "p@ss"}],
    }

    masked = redact(data)

    assert masked["cookie_file"] == "***"
    assert masked["nested"]["api_token"] == "***"
    assert masked["nested"]["proxy"] == "http://127.0.0.1:7890"
    assert masked["list"][0]["password"] == "***"


def test_reset_restores_defaults(settings_service: SettingsService) -> None:
    settings_service.load()
    settings_service.set("volume", 1)

    restored = settings_service.reset()

    assert restored["volume"] == VOLUME_MAX
    assert restored["concurrency"] <= CONCURRENCY_MAX


def test_legacy_settings_without_schema_version_are_migrated(tmp_path: Path) -> None:
    """旧播放器的 settings.json 没有 schema_version，载入后应补齐。"""
    settings_file = tmp_path / "config" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"volume": 60, "recent_files": ["C:/a.mp4"]}), encoding="utf-8")

    service = SettingsService(settings_file=settings_file)
    data = service.load()

    assert data["schema_version"] == SCHEMA_VERSION
    assert data["volume"] == 60
    assert data["recent_files"] == ["C:/a.mp4"]


# ---------------------------------------------------------------------------
# K62：设置持久化白名单（曾把 AI/翻译/API 相关的 13 个键全丢掉）
# ---------------------------------------------------------------------------
def test_new_translation_and_ai_keys_survive_reload(tmp_path) -> None:
    """★ 回归：这些键曾被 ``sanitize()`` 丢弃 → "改完重启就回默认"。

    受影响的不只是 1.2.0 新增的 api_*，还包括既有的 translate_mode / hwdec /
    ai_* / subtitle_scale_percent（一直是"能改不保存"）。
    """
    from app.services.settings.settings_service import SettingsService

    path = tmp_path / "settings.json"
    values = {
        "api_key": "sk-persist-test-123",
        "api_base_url": "http://127.0.0.1:3065/v1",
        "api_model": "deepseek-v4.1-flash",
        "api_provider": "hunyuan-gateway",
        "api_timeout_s": 180,
        "translate_engine": "api",
        "translate_mode": "text",
        "hwdec": "nvdec",
        "subtitle_scale_percent": 130,
        "ai_model_size": "base",
        "ai_device": "cuda",
        "ai_language": "en",
        "ai_python": "D:/x/python.exe",
    }
    service = SettingsService(path)
    service.load()
    for key, value in values.items():
        service.set(key, value)
    service.save()

    reloaded = SettingsService(path)
    reloaded.load()
    for key, value in values.items():
        assert reloaded.get(key) == value, f"{key} 没被持久化（拿到 {reloaded.get(key)!r}）"


def test_defaults_match_backend_constants() -> None:
    """默认 API 配置必须与 ``translate_backend`` 的常量一致（避免两份默认值漂移）。"""
    from app.services.player.translate_backend import DEFAULT_API_BASE_URL, DEFAULT_API_MODEL
    from app.services.settings.settings_service import default_settings

    defaults = default_settings()
    assert defaults["api_base_url"] == DEFAULT_API_BASE_URL
    assert defaults["api_model"] == DEFAULT_API_MODEL
    assert defaults["translate_engine"] == "argos", "默认引擎必须仍是本地 Argos"


def test_api_key_is_treated_as_sensitive() -> None:
    """API Key 必须进脱敏名单，否则导出设置到日志就会明文。"""
    from app.services.settings.settings_service import SENSITIVE_KEYS

    assert "api_key" in SENSITIVE_KEYS


def test_sanitize_clamps_api_timeout_and_beats(tmp_path) -> None:
    """越界值要被收敛，而不是原样写回。"""
    from app.services.settings.settings_service import SettingsService

    path = tmp_path / "settings.json"
    service = SettingsService(path)
    service.load()
    service.set("api_timeout_s", 999999)
    service.set("subtitle_scale_percent", 1)
    service.save()

    reloaded = SettingsService(path)
    reloaded.load()
    assert reloaded.get("api_timeout_s") == 3600
    assert reloaded.get("subtitle_scale_percent") == 50


# ---------------------------------------------------------------------------
# 1.5.0：链接框草稿（video_urls_draft）
# 同一类坑：UI 会写的键必须**同时**进 default_settings() 与 sanitize()，
# 只写磁盘不进白名单 → 重启被静默丢弃。
# ---------------------------------------------------------------------------
def test_video_urls_draft_survives_reload(tmp_path) -> None:
    """写入 → save → 全新实例 load，草稿必须还在。"""
    path = tmp_path / "settings.json"
    draft = "https://example.com/a\nhttps://example.com/b"
    service = SettingsService(path)
    service.load()
    service.set("video_urls_draft", draft)
    service.save()

    reloaded = SettingsService(path)
    reloaded.load()

    assert reloaded.get("video_urls_draft") == draft


def test_video_urls_draft_is_truncated_to_4000_chars(tmp_path) -> None:
    """超过 4000 字符必须被截断，否则 settings.json 会被整份粘贴撑大。"""
    path = tmp_path / "settings.json"
    service = SettingsService(path)
    service.load()
    service.set("video_urls_draft", "x" * 5000)
    service.save()

    reloaded = SettingsService(path)
    reloaded.load()

    assert len(reloaded.get("video_urls_draft")) == 4000


def test_video_urls_draft_is_not_redacted() -> None:
    """草稿是用户自己的链接，不是凭据：脱敏名单不该命中它（否则诊断导出拿不回来）。"""
    data = redact({"video_urls_draft": "https://example.com/a"})

    assert data["video_urls_draft"] == "https://example.com/a"
