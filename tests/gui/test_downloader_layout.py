"""缺陷 4 回归门禁：1040×660 下窗口放得下，下载中心布局不被挤压。

背景（打包版验收实测）：窗口最小高度被布局顶到 1084px，超过 1080p 屏幕工作区
（1019px）→ 窗口放不下；同时下载中心页签体被任务队列/日志挤到约 4 行。

三条断言（缺一不可）：
① ``win.minimumSizeHint().height() <= 900`` —— 窗口必须放得进 1080p 工作区；
② 下载页每个页签内所有交互控件 ``isVisible()`` 且 ``width() >= minimumSizeHint().width()``
   —— 不允许横向裁切；
③ 页签本体拿到可用高度（不再被任务表/日志挤成几行），且窄高度下纵向滚动真的生效。
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QWidget,
)

from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

MIN_WINDOW = (1040, 660)

#: 1080p 屏幕的工作区约 1019px；留出余量后要求窗口最小高度不超过 900。
MAX_WINDOW_MIN_HEIGHT = 900

#: 页签体最小可用高度（旧实现被挤到 87px ≈ 4 行表单）
MIN_TABS_HEIGHT = 120

#: 需要检查"可见且未被裁切"的交互控件类型
INTERACTIVE_TYPES = (
    QPushButton,
    QLineEdit,
    QComboBox,
    QSpinBox,
    QCheckBox,
    QPlainTextEdit,
    QTableWidget,
)


@pytest.fixture()
def small_window(qtbot, context) -> MainWindow:
    window = MainWindow(context=context)
    qtbot.addWidget(window)
    window.resize(*MIN_WINDOW)
    window.show()
    qtbot.wait(120)
    yield window
    window.close()


def _label(widget: QWidget) -> str:
    text = ""
    getter = getattr(widget, "text", None)
    if callable(getter):
        try:
            text = str(getter() or "")
        except TypeError:  # 某些控件 text 需要参数
            text = ""
    name = widget.objectName() or ""
    return f"{type(widget).__name__}({name or text[:16] or '-'})"


def test_window_minimum_height_fits_1080p_work_area(small_window: MainWindow) -> None:
    """① 窗口最小高度必须 <= 900（1080p 工作区 1019px 留余量）。"""
    minimum = small_window.minimumSizeHint()
    assert minimum.height() <= MAX_WINDOW_MIN_HEIGHT, (
        f"窗口最小高度 {minimum.height()}px 超过 {MAX_WINDOW_MIN_HEIGHT}px，"
        f"1080p 屏幕（工作区约 1019px）放不下"
    )
    # 实际窗口在 1040×660 下也必须达到该尺寸（否则就是被最小尺寸顶住了）
    assert small_window.height() == MIN_WINDOW[1]


def test_downloader_tab_controls_are_visible_and_not_clipped(
    small_window: MainWindow, qtbot
) -> None:
    """② 每个页签内的交互控件都可见且宽度不小于其最小宽度（无横向裁切）。"""
    small_window.navigate("downloader")
    qtbot.wait(60)
    page = small_window.downloader_page
    assert page.isVisible()

    problems: list[str] = []
    checked = 0
    for index in range(page.tabs.count()):
        page.tabs.setCurrentIndex(index)
        qtbot.wait(30)
        scroll = page.tabs.widget(index)
        for widget in scroll.findChildren(QWidget):
            if not isinstance(widget, INTERACTIVE_TYPES):
                continue
            if not widget.isVisible():
                problems.append(f"页签「{page.tabs.tabText(index)}」{_label(widget)} 不可见")
                continue
            checked += 1
            need = widget.minimumSizeHint().width()
            if widget.width() < need:
                problems.append(
                    f"页签「{page.tabs.tabText(index)}」{_label(widget)} 被裁切："
                    f"width={widget.width()} < min={need}"
                )
    assert checked >= 20, f"应检查到下载页的交互控件，实际只有 {checked} 个"
    assert problems == [], "；".join(problems[:5])


def test_downloader_tabs_get_usable_height_and_scroll(
    small_window: MainWindow, qtbot
) -> None:
    """③ 页签体不被任务表/日志挤扁，且窄高度下纵向滚动生效。"""
    small_window.navigate("downloader")
    qtbot.wait(80)
    page = small_window.downloader_page

    # 下载页本身必须满足自身最小高度（零裁切）
    assert page.height() >= page.minimumSizeHint().height(), (
        f"下载页高度 {page.height()} < 最小高度 {page.minimumSizeHint().height()}"
    )

    # 任务表与日志面板是**可压缩**的（不抢占页签空间）
    assert page.task_table.minimumHeight() <= 120
    assert page.log_view.minimumHeight() <= 120

    # 页签本体拿到可用高度（旧实现只有 ~87px）
    assert page.tabs.height() >= MIN_TABS_HEIGHT, (
        f"页签体只有 {page.tabs.height()}px，被任务队列/日志挤扁了"
    )

    # 最高的页签（主页批量）在窄高度下由纵向滚动条接管，而不是被压扁内层
    for index in range(page.tabs.count()):
        page.tabs.setCurrentIndex(index)
        qtbot.wait(30)
        scroll = page.tabs.widget(index)
        assert scroll.widget() is not None
        assert scroll.height() >= MIN_TABS_HEIGHT
        inner_height = scroll.widget().height()
        assert inner_height >= scroll.viewport().height(), "内层 widget 不应被强行压到可视区以下"
    page.tabs.setCurrentIndex(2)  # 主页批量（内容最高）
    qtbot.wait(30)
    tall = page.tabs.widget(2)
    assert tall.verticalScrollBar().isVisible(), "窄高度下必须能纵向滚动"
