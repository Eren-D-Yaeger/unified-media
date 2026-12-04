"""设置页「在线翻译 API」＋「文本翻译引擎」的 GUI 用例。

覆盖点（全部 offscreen，**不联网**）：
- 新控件都在，且 Key 输入框初始为密码模式；
- 改 5 个字段 → ``apply_all()`` → 重建控件 → 读回一致，且本地 settings.json 里真的有这 5 个键；
- 「测试连通」在 probe 抛异常 / 返回不可用时都不崩，且状态文字有内容；
- 服务商切到 deepseek 时 Base URL 与模型自动填成预设值；
- ``translate_engine`` 默认 ``argos``（不改变老用户行为），且既有 ``translate_mode`` 语义不变。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtWidgets import QLineEdit

from app.services.player.translate_backend import TranslateAvailability, api_preset
from app.services.settings.settings_service import SettingsService
from app.ui.pages.settings import settings_page as settings_page_module
from app.ui.pages.settings.settings_page import SettingsPage

pytestmark = pytest.mark.gui


def _page(qtbot, settings: SettingsService) -> SettingsPage:
    page = SettingsPage(settings)
    qtbot.addWidget(page)
    return page


class _FakeApiBackend:
    """替换 ``ApiTranslateBackend``：要么抛异常，要么返回固定不可用结果（绝不联网）。"""

    def __init__(self, *_args: object, **kwargs: object) -> None:
        self.kwargs = kwargs

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        error = getattr(type(self), "_error", None)
        if error is not None:
            raise error
        return TranslateAvailability("api", False, "模拟：连接被拒绝（127.0.0.1:1）")


# ---------------------------------------------------------------- 控件存在性
def test_api_group_widgets_exist(qtbot, settings_service: SettingsService) -> None:
    page = _page(qtbot, settings_service)

    assert page.combo_api_provider.count() >= 4
    assert page.input_api_base_url.isEnabled()
    assert page.combo_api_model.isEditable()
    assert page.input_api_key.isEnabled()
    assert page.btn_api_test.isEnabled()
    assert page.api_status.text() == ""
    assert "字幕全文会发送到你配置的服务商" in page.label_api_privacy.text()
    assert "纯离线请选 Argos 或 Opus" in page.label_api_privacy.text()


def test_api_key_uses_password_echo_mode(qtbot, settings_service: SettingsService) -> None:
    page = _page(qtbot, settings_service)
    assert page.input_api_key.echoMode() == QLineEdit.EchoMode.Password

    page.check_api_key_show.setChecked(True)  # 「显示」临时切明文
    assert page.input_api_key.echoMode() == QLineEdit.EchoMode.Normal
    page.check_api_key_show.setChecked(False)
    assert page.input_api_key.echoMode() == QLineEdit.EchoMode.Password


# ---------------------------------------------------------------- 持久化
def test_api_fields_roundtrip_through_widget_rebuild(
    qtbot, app_paths, tmp_path: Path
) -> None:
    """改 5 个字段 → 存盘 → 重建控件 → 读回一致（沿用既有 settings 用例写法）。"""
    settings = SettingsService(app_paths.settings_file)
    settings.load()
    page = SettingsPage(settings, paths=app_paths)
    qtbot.addWidget(page)

    page.combo_api_provider.setCurrentIndex(page.combo_api_provider.findData("moonshot"))
    # 预设会先自动填；这里再手动改，验证「手改值」不会被误当成预设值
    page.input_api_base_url.setText("https://api.moonshot.cn/v1")
    page.combo_api_model.setCurrentText("moonshot-v1-32k")
    page.input_api_key.setText("sk-test-roundtrip-1234")
    page.combo_translate_engine.setCurrentIndex(page.combo_translate_engine.findData("opus"))
    page.spin_api_timeout.setValue(90)
    assert page.apply_all() is True

    # 1) 真的落到了本机 settings.json（Key 只存在这里，不在任何 git 跟踪文件里）
    on_disk = json.loads(settings.settings_file.read_text(encoding="utf-8"))
    assert on_disk["api_provider"] == "moonshot"
    assert on_disk["api_base_url"] == "https://api.moonshot.cn/v1"
    assert on_disk["api_model"] == "moonshot-v1-32k"
    assert on_disk["api_key"] == "sk-test-roundtrip-1234"
    assert on_disk["api_timeout_s"] == 90
    assert on_disk["translate_engine"] == "opus"

    # 2) 重建控件读回一致（载入时不得被服务商预设覆盖掉已存值）
    rebuilt = SettingsPage(settings, paths=app_paths)
    qtbot.addWidget(rebuilt)
    assert rebuilt.combo_api_provider.currentData() == "moonshot"
    assert rebuilt.input_api_base_url.text() == "https://api.moonshot.cn/v1"
    assert rebuilt.combo_api_model.currentText() == "moonshot-v1-32k"
    assert rebuilt.input_api_key.text() == "sk-test-roundtrip-1234"
    assert rebuilt.spin_api_timeout.value() == 90
    assert rebuilt.combo_translate_engine.currentData() == "opus"
    # Key 回填后仍是密码框
    assert rebuilt.input_api_key.echoMode() == QLineEdit.EchoMode.Password


def test_api_settings_survive_settings_service_reload(qtbot, app_paths) -> None:
    """跨进程重启（新建 SettingsService + load）后仍能读回。

    曾经是 xfail：``sanitize()`` 的键白名单里没有 api_*／translate_engine，
    真重启后会被丢弃。1.2.0 已补 ``default_settings()`` 与 ``sanitize()``，缺口关闭。
    """
    settings = SettingsService(app_paths.settings_file)
    settings.load()
    page = SettingsPage(settings, paths=app_paths)
    qtbot.addWidget(page)
    page.input_api_key.setText("sk-restart-0001")
    page.apply_all()

    reloaded = SettingsService(app_paths.settings_file)
    data = reloaded.load()
    assert data["api_key"] == "sk-restart-0001"


# ---------------------------------------------------------------- 测试连通
def test_api_test_button_does_not_crash_on_exception(
    qtbot, settings_service: SettingsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """probe 抛异常时：不崩、状态文字有内容、且提示里出现失败原因。"""
    page = _page(qtbot, settings_service)
    page.input_api_base_url.setText("http://127.0.0.1:1/v1")
    page.input_api_key.setText("sk-whatever")

    class _Boom(_FakeApiBackend):
        _error = OSError("模拟网络不可达")

    monkeypatch.setattr(settings_page_module.tb, "ApiTranslateBackend", _Boom)
    page.test_api_connectivity()  # 不允许抛

    text = page.api_status.text()
    assert text.strip(), "状态标签必须有内容"
    assert "失败" in text and "模拟网络不可达" in text


def test_api_test_reports_unavailable_without_network(
    qtbot, settings_service: SettingsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """probe 返回不可用（连不上 / Key 为空）时：状态文字给出具体原因。"""
    page = _page(qtbot, settings_service)
    page.input_api_base_url.setText("http://127.0.0.1:1/v1")
    page.input_api_key.setText("")
    with monkeypatch.context() as patch:
        patch.setattr(settings_page_module.tb, "ApiTranslateBackend", _FakeApiBackend)
        page.test_api_connectivity()

    text = page.api_status.text()
    assert text.strip()
    assert "不可用" in text
    assert "连接被拒绝" in text


def test_api_test_with_empty_base_url_does_not_probe(
    qtbot, settings_service: SettingsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = _page(qtbot, settings_service)
    page.input_api_base_url.setText("   ")

    def _explode(*_a: object, **_k: object):  # noqa: ANN202 - 不该被调用
        raise AssertionError("Base URL 为空时不应构造后端")

    monkeypatch.setattr(settings_page_module.tb, "ApiTranslateBackend", _explode)
    page.test_api_connectivity()

    assert "Base URL" in page.api_status.text()


# ---------------------------------------------------------------- 服务商预设
def test_provider_switch_fills_preset_values(
    qtbot, settings_service: SettingsService
) -> None:
    page = _page(qtbot, settings_service)

    page.combo_api_provider.setCurrentIndex(page.combo_api_provider.findData("deepseek"))
    preset = api_preset("deepseek")
    assert preset is not None
    assert page.input_api_base_url.text() == preset.base_url
    assert page.combo_api_model.currentText() == preset.model


# ---------------------------------------------------------------- 引擎选择
def test_translate_engine_options_and_default(
    qtbot, settings_service: SettingsService
) -> None:
    page = _page(qtbot, settings_service)

    keys = [
        page.combo_translate_engine.itemData(index)
        for index in range(page.combo_translate_engine.count())
    ]
    assert keys == ["argos", "opus", "api"]
    assert page.combo_translate_engine.currentData() == "argos"  # 默认不改变老行为
    assert page.collect()["translate_engine"] == "argos"


def test_translate_mode_semantics_unchanged(
    qtbot, settings_service: SettingsService
) -> None:
    """新增「文本翻译引擎」不得影响既有 translate_mode（text/voice）的语义。"""
    page = _page(qtbot, settings_service)
    page.combo_translate_mode.setCurrentIndex(1)
    assert page.collect()["translate_mode"] == "text"
    page.combo_translate_mode.setCurrentIndex(0)
    assert page.collect()["translate_mode"] == "voice"
