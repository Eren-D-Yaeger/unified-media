"""QA S2 门禁：最小窗口 1040×660 下播放页必须**零裁切**。

三条断言都要（缺一不可）：
① `player_page.minimumSizeHint().width() <= 470`
② `splitter.sizes()` 中**可见**的那一栏 ≥ 其 `minimumSizeHint().width()`
   （1.6.0 起 1040 自动收窄为单栏，被收起的一栏 sizes=0 是预期，
   见 ``tests/gui/test_workbench_responsive.py`` 的断点用例）
③ 控制条上每个按钮 `isVisible()` 且 `width() >= minimumSizeHint().width()`
"""

from __future__ import annotations

import pytest

from app.ui.pages.workbench.workbench_page import MODE_BOTH
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

MIN_WINDOW = (1040, 660)
MAX_PLAYER_MIN_WIDTH = 470


@pytest.fixture()
def small_window(qtbot, context) -> MainWindow:
    window = MainWindow(context=context)
    qtbot.addWidget(window)
    window.resize(*MIN_WINDOW)
    window.show()
    qtbot.wait(120)
    yield window
    window.close()


def test_player_page_min_width_within_budget(small_window: MainWindow) -> None:
    page = small_window.player_page

    assert page.minimumSizeHint().width() <= MAX_PLAYER_MIN_WIDTH, (
        f"播放页最小宽 {page.minimumSizeHint().width()} 超过 {MAX_PLAYER_MIN_WIDTH}，窄窗口会裁切"
    )


def test_splitter_allocates_at_least_child_minimum(small_window: MainWindow) -> None:
    """1040×660 下**可见**的那一栏必须拿到自身最小宽（零裁切）。

    口径变更（1.6.0）：1040 窗口现在会自动收窄为单栏（双栏下下载中心只剩
    371px，表头「进度」被省略成「进」、任务表出横向滚动条），所以被收起的
    那一栏 ``sizes=0`` 是**预期**，不再参与这条断言；仍在显示的那一栏必须
    >= 自身最小宽，且单栏拿到整幅宽度。
    """
    workbench = small_window.workbench_page
    assert workbench is not None
    assert workbench.mode != MODE_BOTH, (
        f"1040 窗口应自动收窄为单栏，实际 {workbench.mode}"
    )

    splitter = workbench.splitter
    sizes = splitter.sizes()

    visible = 0
    for index in range(splitter.count()):
        child = splitter.widget(index)
        if not child.isVisible():
            continue
        visible += 1
        need = child.minimumSizeHint().width()
        assert sizes[index] >= need, (
            f"第 {index} 栏只分到 {sizes[index]}px < 其最小宽 {need}px（会裁切）"
        )

    assert visible == 1, f"单栏下应只有 1 栏可见，实际 {visible}"
    # 单栏 = 整幅宽度（工作台 860 − 页面左右边距 12+12 = 836）
    assert sum(sizes) >= workbench.width() - 30, (
        f"单栏没有拿到整幅宽度：splitter={sizes}，工作台 {workbench.width()}px"
    )


def test_transport_buttons_are_visible_and_not_clipped(small_window: MainWindow) -> None:
    page = small_window.player_page
    buttons = {
        "打开": page.btn_open,
        "上一个": page.btn_prev,
        "播放": page.btn_play,
        "下一个": page.btn_next,
        "停止": page.btn_stop,
        "静音": page.btn_mute,
        "全屏": page.btn_fullscreen,
    }

    for label, button in buttons.items():
        assert button.isVisible(), f"{label} 按钮不可见"
        assert button.width() >= button.minimumSizeHint().width(), (
            f"{label} 按钮被裁切：width={button.width()} < min={button.minimumSizeHint().width()}"
        )


def test_subtitle_bar_scrolls_instead_of_forcing_width(small_window: MainWindow) -> None:
    """字幕条放进滚动区：窄窗口下允许横向滚动，而不是把页面顶宽。"""
    page = small_window.player_page

    assert page.subtitle_scroll is not None
    assert page.subtitle_scroll.widget() is not None
