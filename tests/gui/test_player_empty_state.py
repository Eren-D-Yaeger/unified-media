"""播放页空状态门禁：标签必须**真的有宽度**，换行文字不许被截。

背景（1.6.0，与下载中心同源）：``EmptyState.allow_shrink()`` 会把四个标签的
宽度策略设成 ``Ignored``，而 EmptyState 内部布局是 ``AlignCenter``（项按
``sizeHint`` 摆放）—— 实测 1320/1040/1600 三档下标签宽度**全部是 0**，
整段文字不可见；再叠一个 ``setMaximumHeight(96)``（布局最小高 107）就是
"上限比下限还小"，控件天然被裁切。

播放页的两个空状态（视频区 / 播放列表）都已改用下载中心的既有做法：
只放开最小宽 + ``fit_wrapped_heights()`` 按实测换行回填高度。

四条断言（两档窗口 × 两个空状态，逐条都验）：
① 空状态可见（不是被藏掉充数）；
② 每个可见标签 ``width() > 0``；
③ ``height() >= heightForWidth(width())`` —— 换行后的行数拿得到高度；
④ 标签矩形完整落在空状态矩形内（没有被父控件切掉边缘）。
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QSizePolicy

from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

#: 默认窗口 + 最小窗口两档
SIZES: tuple[tuple[int, int], ...] = ((1320, 820), (1040, 660))

SETTLE_MS: int = 180


def _state(window: MainWindow, name: str):
    page = window.player_page
    return getattr(page, name)


def _assert_labels_readable(state, label: str) -> None:
    assert state.isVisible(), f"{label}：空状态不可见（不能用「看不见」充数）"
    assert state.width() > 0 and state.height() > 0, (
        f"{label}：空状态几何退化 {state.width()}x{state.height()}"
    )

    checked = 0
    for name in ("glyph_label", "title_label", "description_label", "hint_label"):
        item = getattr(state, name)
        if not item.isVisible():
            continue
        checked += 1
        assert item.width() > 0, f"{label}.{name} 宽度为 0，文字整段不可见"
        needed = item.heightForWidth(item.width())
        assert item.height() >= needed, (
            f"{label}.{name} 被截：实得高 {item.height()} < 按当前宽度需要 {needed}"
            f"（宽 {item.width()}）"
        )
        # 标签矩形必须完整落在空状态内（AlignCenter 布局下被父控件切边就是这个症状）
        rect = item.geometry()
        assert rect.left() >= 0 and rect.top() >= 0, f"{label}.{name} 被推到了控件外：{rect}"
        assert rect.right() <= state.width(), (
            f"{label}.{name} 右边越界：{rect.right()} > {state.width()}"
        )
        assert rect.bottom() <= state.height(), (
            f"{label}.{name} 底边越界：{rect.bottom()} > {state.height()}"
        )
    assert checked >= 3, f"{label}：只检查到 {checked} 个可见标签，空状态内容缺项"


@pytest.mark.parametrize("width,height", SIZES)
def test_player_video_empty_state_labels_are_readable(
    window: MainWindow, qtbot, width: int, height: int
) -> None:
    """视频区空状态：两档窗口下标签宽度 > 0 且换行文字不被截。"""
    window.resize(width, height)
    qtbot.wait(SETTLE_MS)
    _assert_labels_readable(_state(window, "video_empty_state"), f"{width}×{height} 视频区")


@pytest.mark.parametrize("width,height", SIZES)
def test_player_playlist_empty_state_labels_are_readable(
    window: MainWindow, qtbot, width: int, height: int
) -> None:
    """播放列表空状态：两档窗口下标签宽度 > 0 且换行文字不被截。"""
    window.resize(width, height)
    qtbot.wait(SETTLE_MS)
    _assert_labels_readable(
        _state(window, "playlist_empty_state"), f"{width}×{height} 播放列表"
    )


def test_player_empty_state_labels_do_not_use_ignored_width_policy(
    window: MainWindow, qtbot
) -> None:
    """反向锁：宽度策略不许再回到 ``Ignored``（那是宽度变 0 的根因）。"""
    page = window.player_page
    offenders: list[str] = []
    for state_name in ("video_empty_state", "playlist_empty_state"):
        state = getattr(page, state_name)
        for label_name in ("glyph_label", "title_label", "description_label", "hint_label"):
            label = getattr(state, label_name)
            policy = label.sizePolicy().horizontalPolicy()
            if policy == QSizePolicy.Policy.Ignored:
                offenders.append(f"{state_name}.{label_name}")
    assert offenders == [], f"这些标签的宽度策略又回成 Ignored（宽度会变 0）：{offenders}"


def test_player_empty_state_height_tracks_wrapped_text(window: MainWindow, qtbot) -> None:
    """窄栏说明文字换行后，空状态的最小高要跟着涨（不是永远 107）。"""
    page = window.player_page
    window.resize(1040, 660)
    qtbot.wait(SETTLE_MS)
    narrow = page.playlist_empty_state.minimumHeight()
    window.resize(1600, 900)
    qtbot.wait(SETTLE_MS)
    wide = page.playlist_empty_state.minimumHeight()

    assert narrow >= wide, (
        f"窄栏最小高 {narrow} 反而小于宽栏 {wide}，说明没有按当前宽度重算换行"
    )
