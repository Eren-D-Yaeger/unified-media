"""设置页「测试连通」按钮：真点按钮验证接线（后台探测 + 结构化结论）。

为什么要真点按钮：按钮的槽函数就是唯一的入口，直接调方法会漏掉
``clicked.connect`` 这一环（本项目历史上正是"CLI 绿、GUI 挂"的写法）。

为什么不断言中间态"正在测试…"：探测可能在断言前就完成（127.0.0.1:1 立即 RST），
断言中间态会变成竞态。——断言"最终出现结构化结论"才是稳定的。
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from app.services.settings.settings_service import SettingsService
from app.ui.pages.settings.settings_page import SettingsPage

pytestmark = pytest.mark.gui


def test_proxy_button_rejects_bad_format(
    qtbot, settings_service: SettingsService
) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    page.input_proxy.setText("not-a-proxy")
    qtbot.mouseClick(page.btn_proxy_test, Qt.MouseButton.LeftButton)

    assert "无效" in page.proxy_status.text()


def test_proxy_button_probes_unreachable_proxy_async(
    qtbot, settings_service: SettingsService
) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    page.input_proxy.setText("http://127.0.0.1:1")
    qtbot.mouseClick(page.btn_proxy_test, Qt.MouseButton.LeftButton)

    # 后台线程跑完 → 主线程拿到结构化结果（阶段 + 中文原因）
    qtbot.waitUntil(
        lambda: "代理不可用" in page.proxy_status.text(),
        timeout=10000,
    )
    text = page.proxy_status.text()
    assert "端口连接" in text
    assert "127.0.0.1" in text
    assert page.btn_proxy_test.isEnabled() is True
    assert page._proxy_worker is None


def test_proxy_button_empty_means_direct(
    qtbot, settings_service: SettingsService
) -> None:
    page = SettingsPage(settings_service)
    qtbot.addWidget(page)

    page.input_proxy.setText("   ")
    qtbot.mouseClick(page.btn_proxy_test, Qt.MouseButton.LeftButton)

    assert "直连" in page.proxy_status.text()
