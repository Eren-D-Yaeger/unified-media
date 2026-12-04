"""下载中心「任务区」垂直预算门禁（1.6.0 布局修复）。

背景（第三方 150% DPI 实测）：1320×820 双栏工作台，右栏下载中心约 496px 宽时，
任务区被垂直压扁 —— 工具条胶囊被削顶、空状态被表格切掉一半、说明行断在「进度、速」、
1040×660 下空状态内的 QLabel 直接塌成 0/1px（用户截图里那条贯穿卡片的 1px 线）。

本文件把「不压扁」写成**几何不变量**，而不是截图比对：

a. 三档窗口（1320×820 / 1040×660 / 1600×900）双栏下，下载页里所有可见控件
   ``height() >= minimumSizeHint().height()``；
b. 空状态与任务表**互斥**：永远只有一个 isVisible；
c. 有任务时任务表高度 > 表头 + 一行；
d. 无任务时空状态完整（自身与三个标签都不裁切，含换行说明）；
e. 没有 0/1px 的可见控件（1px 线的来源）；
f. 宽窗口下顶部 3:2 的已发布比例不被这次修复改变（回归锁）。

口径说明（为什么排除两类控件）：``QHeaderView`` 与 ``QScrollBar``、以及
``QSpinBox``/``QComboBox`` 内部的 editor，尺寸由 Qt 自己的 style 决定，
不参与页面布局分配（实测表头 30px 时表头文字仍完整可见）。它们不列入本门禁，
但会在 ``test_qt_chrome_is_excluded_only_for_known_controls`` 里被点名锁住，
防止以后靠扩大排除范围来"过关"。
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QHeaderView,
    QPushButton,
    QScrollBar,
    QWidget,
)

from app.ui.pages.workbench.workbench_page import MODE_BOTH
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

#: 三档目标窗口（逻辑像素）
SIZES: tuple[tuple[int, int], ...] = ((1320, 820), (1040, 660), (1600, 900))

#: 宽窗口下顶部页签区应占的份额（``TOP_STRETCH = (3, 2)`` 的已发布承诺）
TABS_SHARE_MIN: float = 0.55
TABS_SHARE_MAX: float = 0.65

QT_CHROME_TYPES = (QHeaderView, QScrollBar)


def _describe(widget: QWidget) -> str:
    name = widget.objectName()
    text = ""
    getter = getattr(widget, "text", None)
    if callable(getter):
        try:
            text = str(getter() or "")[:12]
        except TypeError:
            text = ""
    return f"{type(widget).__name__}({name or text or '-'})"


def _is_qt_chrome(widget: QWidget) -> bool:
    """Qt 自己摆位的子控件（不参与我们的布局分配）。"""
    if isinstance(widget, QT_CHROME_TYPES):
        return True
    return isinstance(widget.parentWidget(), (QAbstractSpinBox, QComboBox))


def _visible_layout_widgets(root: QWidget):
    """遍历 root 下所有**可见**且由布局分配的控件。"""
    for widget in root.findChildren(QWidget):
        if not widget.isVisible():
            continue
        if _is_qt_chrome(widget):
            continue
        yield widget


def _vertical_offenders(root: QWidget) -> list[str]:
    offenders: list[str] = []
    for widget in _visible_layout_widgets(root):
        need = widget.minimumSizeHint().height()
        if widget.height() < need:
            offenders.append(
                f"{_describe(widget)} h={widget.height()} < minHint={need}"
                f"（差 {need - widget.height()}px）"
            )
    return offenders


def _short_widgets(root: QWidget) -> list[str]:
    bad: list[str] = []
    for widget in _visible_layout_widgets(root):
        if widget.height() <= 1:
            bad.append(f"{_describe(widget)} h={widget.height()}")
    return bad


@pytest.fixture()
def arrange(qtbot, window: MainWindow):
    """把窗口摆到指定尺寸并**强制双栏**（1040 档是 1.6.0 之前的真实布局）。"""

    def _arrange(width: int, height: int):
        window.resize(width, height)
        qtbot.wait(60)
        window.navigate("workbench")
        workbench = window.workbench_page
        workbench.set_focus_mode(MODE_BOTH, auto=True)
        qtbot.wait(120)
        page = window.downloader_page
        assert workbench.mode == MODE_BOTH, "未能进入双栏工作台"
        assert page.isVisible(), "下载中心未显示"
        return page

    return _arrange


# ---- a. 三档：没有任何可见控件的 height 小于它的 minimumSizeHint ----------
@pytest.mark.parametrize("width,height", SIZES)
def test_all_visible_widgets_fit_their_minimum_height(
    arrange, qtbot, width: int, height: int
) -> None:
    page = arrange(width, height)
    offenders = _vertical_offenders(page)
    assert offenders == [], (
        f"[{width}x{height}] 右栏下载中心仍有 {len(offenders)} 个控件被压扁："
        + "；".join(offenders[:6])
    )


# ---- b. 空状态 / 任务表互斥 ----------------------------------------------
def test_empty_state_and_task_table_never_share_space(arrange, qtbot) -> None:
    page = arrange(1320, 820)
    assert page.task_empty_state.isVisible(), "无任务时应显示空状态"
    assert not page.task_table.isVisible(), "无任务时任务表不该在场（会抢高度）"
    assert page.task_stack.currentWidget() is page.task_empty_state

    page._on_submitted(
        {"task_id": "t-area-1", "url": "https://example.com/a.mp4", "title": "任务一"}
    )
    qtbot.wait(60)
    assert page.task_table.isVisible(), "有任务时任务表必须可见"
    assert not page.task_empty_state.isVisible(), "有任务时空状态必须让位"
    assert page.task_stack.currentWidget() is page.task_table
    assert not (page.task_table.isVisible() and page.task_empty_state.isVisible())


# ---- c. 有任务：表格高度 > 表头 + 一行 ------------------------------------
def test_task_table_gets_more_than_header_and_one_row(arrange, qtbot) -> None:
    page = arrange(1320, 820)
    page._on_submitted(
        {"task_id": "t-area-2", "url": "https://example.com/b.mp4", "title": "任务二"}
    )
    qtbot.wait(80)
    header = page.task_table.horizontalHeader().height()
    row = page.task_table.verticalHeader().defaultSectionSize()
    assert page.task_table.height() > header + row, (
        f"任务表 {page.task_table.height()}px 不够「表头 {header} + 一行 {row}」"
    )


# ---- d. 无任务：空状态自身与三个标签都不裁切 ------------------------------
@pytest.mark.parametrize("width,height", SIZES)
def test_empty_state_is_fully_visible_without_tasks(
    arrange, qtbot, width: int, height: int
) -> None:
    page = arrange(width, height)
    state = page.task_empty_state
    assert state.isVisible()
    assert state.height() >= state.minimumSizeHint().height(), (
        f"[{width}x{height}] 空状态 {state.height()} < 需要 {state.minimumSizeHint().height()}"
    )
    for label in (state.glyph_label, state.title_label, state.description_label):
        if not label.isVisible():
            continue
        needed = label.heightForWidth(max(1, label.width()))
        assert label.height() >= needed, (
            f"[{width}x{height}] 空状态文字 {_describe(label)} 被切："
            f"h={label.height()} < 换行需要 {needed}（宽 {label.width()}）"
        )


# ---- e. 没有 0/1px 的可见控件（用户那条「1px 贯穿线」）-------------------
@pytest.mark.parametrize("width,height", SIZES)
def test_no_visible_widget_is_collapsed_to_one_pixel(
    arrange, qtbot, width: int, height: int
) -> None:
    page = arrange(width, height)
    bad = _short_widgets(page)
    assert bad == [], f"[{width}x{height}] 存在被压成 0/1px 的可见控件：" + "；".join(bad[:6])


# ---- f. 宽窗口比例回归锁 --------------------------------------------------
def test_wide_window_keeps_committed_split_ratio(arrange, qtbot) -> None:
    page = arrange(1600, 900)
    sizes = page.splitter.sizes()
    total = sum(sizes)
    assert total > 0
    share = sizes[0] / total
    assert TABS_SHARE_MIN <= share <= TABS_SHARE_MAX, (
        f"1600 档页签区占 {share:.1%}，超出 3:2 承诺区间"
        f"（{TABS_SHARE_MIN:.0%}~{TABS_SHARE_MAX:.0%}），sizes={sizes}"
    )
    bottom = page.bottom_splitter.sizes()
    assert bottom[0] > bottom[1], "任务表应比日志宽（3:2 的已发布承诺）"


# ---- 工具条：按钮不被削顶（原始症状）--------------------------------------
def test_task_toolbar_shows_every_button_unclipped(arrange, qtbot) -> None:
    page = arrange(1320, 820)
    toolbar = page.task_toolbar_scroll
    assert toolbar.height() >= toolbar.minimumSizeHint().height(), (
        f"工具条 {toolbar.height()} < 最小高 {toolbar.minimumSizeHint().height()}"
    )
    buttons = [
        w for w in toolbar.findChildren(QPushButton) if w.isVisible()
    ]
    assert len(buttons) >= 3, f"工具条按钮只剩 {len(buttons)} 个"
    for button in buttons:
        assert button.height() >= button.minimumSizeHint().height(), (
            f"工具条按钮 {_describe(button)} 被削顶："
            f"h={button.height()} < {button.minimumSizeHint().height()}"
        )


# ---- 排除范围锁：只允许已知的 Qt 内部控件被排除 ---------------------------
def test_qt_chrome_is_excluded_only_for_known_controls(arrange, qtbot) -> None:
    page = arrange(1320, 820)
    excluded = [w for w in page.findChildren(QWidget) if w.isVisible() and _is_qt_chrome(w)]
    kinds = {type(w).__name__ for w in excluded}
    assert kinds <= {"QHeaderView", "QScrollBar", "QLineEdit"}, (
        f"排除范围被扩大了：{sorted(kinds)}"
    )
