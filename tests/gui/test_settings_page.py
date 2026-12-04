"""P2 设置页可写 + 持久化；P3 日志脱敏端到端。"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from app.bootstrap.logging_setup import own_handlers, redact_text, setup_logging
from app.services.settings.settings_service import SettingsService
from app.ui.pages.settings.settings_page import SettingsPage
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui


# ---------------------------------------------------------------- P2 设置页
def test_settings_page_has_editable_fields(qtbot, settings_service: SettingsService) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    assert page.spin_concurrency.isEnabled()
    assert page.spin_volume.isEnabled()
    assert page.combo_theme.isEnabled()
    assert page.btn_proxy_test.isEnabled()
    assert page.input_download_dir.isEnabled()


def test_settings_page_applies_and_persists(qtbot, app_paths, tmp_path: Path) -> None:
    """改 5 个字段 → 存盘 → 用新 SettingsService 读回一致。"""
    settings = SettingsService(app_paths.settings_file)
    settings.load()
    page = SettingsPage(settings, paths=app_paths)
    qtbot.addWidget(page)

    page.set_download_dir(str(tmp_path / "dl"))
    page.spin_concurrency.setValue(6)
    page.spin_volume.setValue(42)
    page.combo_quality.setCurrentText("720P")
    page.combo_theme.setCurrentText("light")
    page.apply_all()

    reloaded = SettingsService(app_paths.settings_file)
    data = reloaded.load()
    assert data["download_dir"] == str(tmp_path / "dl")
    assert data["concurrency"] == 6
    assert data["volume"] == 42
    assert data["quality"] == "720P"
    assert data["theme"] == "light"


def test_settings_survive_window_rebuild(qtbot, context, tmp_path: Path) -> None:
    """改完 → 关闭 → 重建 MainWindow → 读回一致（重启后仍保留）。"""
    page = context.settings
    first = MainWindow(context=context)
    qtbot.addWidget(first)
    first.settings_page_apply = None

    from app.ui.pages.settings.settings_page import SettingsPage

    editor = SettingsPage(page, paths=context.paths)
    qtbot.addWidget(editor)
    editor.spin_concurrency.setValue(7)
    editor.spin_volume.setValue(33)
    editor.apply_all()
    first.close()

    from app.bootstrap.context import create_context

    fresh = create_context(context.paths.home)
    assert fresh.settings.get("concurrency") == 7
    assert fresh.settings.get("volume") == 33


def test_proxy_validation_message(qtbot, settings_service: SettingsService) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    page.input_proxy.setText("not-a-proxy")
    page.test_proxy()

    assert "无效" in page.proxy_status.text() or "无效" in page.status_label.text()


# ---------------------------------------------------------------- P3 脱敏
def test_redact_text_masks_secrets() -> None:
    assert "abc123" not in redact_text("Cookie: SESSDATA=abc123; other=1")
    assert "pass" not in redact_text("proxy http://user:pass@host:8080")
    assert "tok" not in redact_text("Authorization: Bearer tok-xyz")


def test_log_file_does_not_contain_secrets(app_paths) -> None:
    logger = setup_logging(app_paths, console=False)
    try:
        logger.info("Cookie: SESSDATA=abc123456789")
        logger.info("proxy=http://user:supersecret@127.0.0.1:7890")
        try:
            raise RuntimeError("token=deadbeef-secret")
        except RuntimeError:
            logger.exception("下载失败（token=deadbeef-secret）")
        for handler in own_handlers(logger):
            handler.flush()
    finally:
        for handler in own_handlers(logger):
            logger.removeHandler(handler)
            handler.close()

    content = app_paths.log_file.read_text(encoding="utf-8")
    assert "abc123456789" not in content, "Cookie 值泄漏到日志"
    assert "supersecret" not in content, "URL 凭据泄漏到日志"
    assert "deadbeef-secret" not in content, "token 泄漏到日志"
    assert "***" in content
