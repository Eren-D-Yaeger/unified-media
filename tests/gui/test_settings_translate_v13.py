"""1.3.0：翻译配置搬进设置页 + 语言表扩到 20 种 + 方向提示按引擎判断。

覆盖三件事（每件都对应一个真实缺陷）：

1. **键持久化**：``translate_src`` / ``translate_dst`` 从前不在
   ``default_settings()`` 白名单里，面板写进去也会被 ``sanitize()`` 丢掉 ——
   "记住了方向"只在内存里成立。这里用"写 → 新建 service → load → 读回"闭环锁死。
2. **设置页控件**：源/目标语言、质量、术语词典、失败降级（含在线开关）。
3. **方向提示不再误报**：在线 API 没有语言包概念，``en→ja`` + api 不该提示
   "未安装 en_ja 语言包"，而 argos 该提示。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.settings.settings_service import SettingsService, default_settings, sanitize
from app.ui.pages.player.translation_panel import LANGUAGE_CHOICES, TranslationPanel
from app.ui.pages.settings.settings_page import SettingsPage

pytestmark = pytest.mark.gui

NEW_KEYS = (
    "translate_src",
    "translate_dst",
    "translate_quality",
    "glossary_path",
    "translate_fallback_enabled",
    "translate_fallback_allow_online",
)

SRT_TEXT = "1\n00:00:01,000 --> 00:00:02,000\n你好\n\n2\n00:00:02,000 --> 00:00:03,000\n再见\n"


class _MemSettings:
    """最小设置替身（只需 get/set，与 SettingsService 的调用面一致）。"""

    def __init__(self, data: dict[str, object] | None = None) -> None:
        self.data: dict[str, object] = dict(data or {})

    def get(self, key, default=None):  # noqa: ANN001
        return self.data.get(key, default)

    def set(self, key, value) -> None:  # noqa: ANN001
        self.data[key] = value


@pytest.fixture()
def srt_file(tmp_path: Path) -> Path:
    path = tmp_path / "demo.zh.srt"
    path.write_text(SRT_TEXT, encoding="utf-8")
    return path


# --------------------------------------------------------------- 默认值 / 持久化
def test_translate_defaults() -> None:
    """默认值：自动识别 / 标准质量 / 降级开 / 允许在线**关**。"""
    defaults = default_settings()
    assert defaults["translate_src"] == "auto"
    assert defaults["translate_quality"] == "standard"
    assert defaults["translate_fallback_enabled"] is True
    assert defaults["translate_fallback_allow_online"] is False
    assert defaults["translate_dst"] == "zh"
    assert defaults["glossary_path"] == ""


def test_new_keys_are_a_single_source_of_truth(settings_service: SettingsService) -> None:
    """键必须同时出现在 ``default_settings()`` 与 ``sanitize()`` 里，否则会被丢弃。"""
    defaults = default_settings()
    for key in NEW_KEYS:
        assert key in defaults
    # 任意原始值（不经过 UI）走 sanitize 也必须保留
    raw = {
        "translate_src": "en",
        "translate_dst": "ja",
        "translate_quality": "fine",
        "glossary_path": r"D:\terms\glossary.json",
        "translate_fallback_enabled": False,
        "translate_fallback_allow_online": True,
    }
    cleaned = sanitize(raw, defaults)
    for key in NEW_KEYS:
        assert cleaned[key] == raw[key], key


def test_new_keys_survive_restart(app_paths) -> None:
    """写 → 新建 SettingsService → load() → 6 个键全部读回一致（跨重启）。"""
    first = SettingsService(app_paths.settings_file)
    first.load()
    values = {
        "translate_src": "en",
        "translate_dst": "ja",
        "translate_quality": "fine",
        "glossary_path": r"D:\Projects\data\glossary.json",
        "translate_fallback_enabled": False,
        "translate_fallback_allow_online": True,
    }
    first.update(values)
    first.save()

    second = SettingsService(app_paths.settings_file)  # 模拟重启
    loaded = second.load()
    for key, expected in values.items():
        assert loaded[key] == expected, key


def test_new_keys_type_coercion(app_paths) -> None:
    """手写非法类型不得让程序崩：字符串键保底 str，布尔键按 _as_bool 收敛。"""
    defaults = default_settings()
    cleaned = sanitize(
        {
            "translate_src": 123,  # 非字符串 → 回默认
            "translate_quality": None,
            "translate_fallback_enabled": "yes",
            "translate_fallback_allow_online": "0",
        },
        defaults,
    )
    assert cleaned["translate_src"] == "auto"
    assert cleaned["translate_quality"] == "standard"
    assert cleaned["translate_fallback_enabled"] is True
    assert cleaned["translate_fallback_allow_online"] is False


# ------------------------------------------------------------------ 设置页控件
def test_settings_page_has_translate_controls(qtbot, settings_service: SettingsService) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    assert page.combo_translate_src.isEnabled()
    assert page.combo_translate_dst.isEditable() is True
    assert page.combo_translate_quality.count() >= 3
    assert page.input_glossary_path.isEnabled()
    assert page.btn_glossary_browse.isEnabled()
    assert page.check_translate_fallback.isEnabled()
    # 允许在线默认**不勾**（勾了等于同意外发字幕）
    assert page.check_translate_fallback_online.isChecked() is False
    assert "发送到在线服务商" in page.label_fallback_privacy.text()


def test_settings_page_apply_persists_translate_values(qtbot, app_paths, tmp_path: Path) -> None:
    """改控件 → apply_all() → 新 service 读回一致。"""
    settings = SettingsService(app_paths.settings_file)
    settings.load()
    page = SettingsPage(settings, paths=app_paths)
    qtbot.addWidget(page)

    page.combo_translate_src.setCurrentIndex(page.combo_translate_src.findData("en"))
    page.combo_translate_dst.setCurrentText("ja")  # 手输（editable）
    page.combo_translate_quality.setCurrentIndex(page.combo_translate_quality.findData("fine"))
    glossary = tmp_path / "glossary.json"
    page.input_glossary_path.setText(str(glossary))
    page.check_translate_fallback.setChecked(False)
    page.check_translate_fallback_online.setChecked(True)
    assert page.apply_all() is True

    reloaded = SettingsService(app_paths.settings_file).load()
    assert reloaded["translate_src"] == "en"
    assert reloaded["translate_dst"] == "ja"
    assert reloaded["translate_quality"] == "fine"
    assert reloaded["glossary_path"] == str(glossary)
    assert reloaded["translate_fallback_enabled"] is False
    assert reloaded["translate_fallback_allow_online"] is True


def test_settings_page_reloads_defaults_when_missing(qtbot, settings_service: SettingsService) -> None:
    """磁盘上没这些键时，控件回落到 default_settings()（不写第二份默认值）。"""
    settings_service.load()
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    defaults = default_settings()
    assert page.combo_translate_src.currentData() == defaults["translate_src"]
    assert page.combo_translate_quality.currentData() == defaults["translate_quality"]
    assert page.check_translate_fallback.isChecked() is True


def test_settings_page_without_service_shows_real_defaults(qtbot) -> None:
    """没有注入设置服务时（预览/单测），控件也必须显示 default_settings() 的值。"""
    page = SettingsPage()
    qtbot.addWidget(page)

    defaults = default_settings()
    assert page.combo_translate_src.currentData() == defaults["translate_src"] == "auto"
    assert page.combo_translate_dst.currentData() == defaults["translate_dst"] == "zh"
    assert page.combo_translate_quality.currentData() == defaults["translate_quality"]
    assert page.check_translate_fallback.isChecked() is True
    assert page.check_translate_fallback_online.isChecked() is False


# ------------------------------------------------------------------ 语言表 / 可编辑
def test_language_choices_expanded_to_20_plus() -> None:
    assert len(LANGUAGE_CHOICES) >= 20
    assert LANGUAGE_CHOICES[0] == ("自动识别", "auto")
    codes = [code for _label, code in LANGUAGE_CHOICES]
    for expected in (
        "zh", "en", "ja", "ko", "fr", "de", "es", "ru", "pt", "it",
        "th", "vi", "id", "ar", "tr", "pl", "nl", "sv", "uk", "hi",
    ):
        assert expected in codes, expected
    assert not codes.count("auto") > 1


def test_panel_target_combo_is_editable(srt_file: Path, qtbot) -> None:
    panel = TranslationPanel(str(srt_file))
    qtbot.addWidget(panel)

    assert panel.target_combo.isEditable() is True
    assert panel.source_combo.isEditable() is False
    # 手输任意语言码后 languages() 必须拿到该码（而不是 "None"）
    panel.target_combo.setCurrentText("th")
    assert panel.languages() == ("zh", "th")


# ------------------------------------------------------- 方向提示：按引擎判断
def test_pair_hint_api_engine_supports_any_direction(srt_file: Path) -> None:
    """en→ja + 在线 API：不该提示"未安装语言包"（旧实现就是这么误报的）。"""
    settings = _MemSettings({"translate_engine": "api"})
    panel = TranslationPanel(str(srt_file), settings=settings)
    panel.source_combo.setCurrentIndex(panel.source_combo.findData("en"))
    panel.target_combo.setCurrentIndex(panel.target_combo.findData("ja"))

    assert panel.refresh_pair_hint() is True
    text = panel.pair_hint.text()
    assert "在线 API" in text
    assert "未安装" not in text


def test_pair_hint_argos_engine_reports_missing_pack(srt_file: Path, monkeypatch) -> None:
    """en→ja + Argos：确实没装 en_ja，必须返回 False 并说明缺哪个包。"""
    import app.services.player.translation_service as ts

    monkeypatch.setattr(ts, "list_available_pairs", lambda root=None: ("zh_en",))

    settings = _MemSettings({"translate_engine": "argos"})
    panel = TranslationPanel(str(srt_file), settings=settings)
    panel.source_combo.setCurrentIndex(panel.source_combo.findData("en"))
    panel.target_combo.setCurrentIndex(panel.target_combo.findData("ja"))

    assert panel.refresh_pair_hint() is False
    text = panel.pair_hint.text()
    assert "未安装" in text
    assert "en_ja" in text


def test_pair_hint_auto_source_needs_explicit_language(srt_file: Path, monkeypatch) -> None:
    """源语言=自动识别 + 本地引擎：不拿 auto_xx 查语言包，直接要求指定源语言。"""
    import app.services.player.translation_service as ts

    monkeypatch.setattr(ts, "list_available_pairs", lambda root=None: ("zh_en",))

    settings = _MemSettings({"translate_engine": "argos", "translate_src": "auto"})
    panel = TranslationPanel(str(srt_file), settings=settings)
    assert panel.languages()[0] == "auto"  # 设置里的源语言是自动识别

    assert panel.refresh_pair_hint() is False
    assert "需要先指定源语言" in panel.pair_hint.text()
    assert "auto_" not in panel.pair_hint.text()


# ------------------------------------------------------- 术语词典路径优先级
def test_panel_glossary_path_prefers_settings(srt_file: Path, tmp_path: Path) -> None:
    from_settings = tmp_path / "from_settings.json"
    from_param = tmp_path / "from_param.json"

    panel = TranslationPanel(
        str(srt_file),
        settings=_MemSettings({"glossary_path": str(from_settings)}),
        glossary_path=from_param,
    )
    assert panel._glossary_path == from_settings

    # 设置里为空 → 沿用构造参数（向后兼容，参数不能删）
    panel2 = TranslationPanel(str(srt_file), settings=_MemSettings({}), glossary_path=from_param)
    assert panel2._glossary_path == from_param
