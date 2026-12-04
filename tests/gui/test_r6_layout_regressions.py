"""1.6.0 r6 真机验收三处缺陷的门禁（全部 offscreen，无网络、无真实播放）。

三处缺陷（真机 150% DPI 实测）：

① **回归**：1320×820 双栏，任务工具条第二行被裁 ——
   ``_sync_task_toolbar_height()`` 用 ``toolbar.minimumSizeHint()``（56）算高度，
   而折行后内层 holder 需要 66（31 + 4 + 31）→ ``setFixedHeight(56)`` 把第二行削掉 10px。
   UIA rect (1540,892,162,46) 实际只画到 y=923：没有下边框和圆角。

② **回归**：900×620 空状态文字第二行被裁 —— 控制条折两行后视频区从 252 掉到 230，
   而空状态最小高 140、``y=118`` → ``118 + 140 = 258 > 230``，溢出 28px。

③ **遗留（三档都有）**：字幕滚动区 / 最近播放的横向滚动条画成 1px 深色线 ——
   QSS 只写了 ``QScrollBar:vertical``，横向走默认样式。

这里的断言全部是**几何 / 像素**不变量，不做截图比对：

- 工具有：holder 高度 ≥ 自身最小高，第二行按钮的 ``geometry().bottom()`` 不越过视口；
- 空状态：可见则整体落在视频容器内（且标签不被切），不可见则**不占位**（画面吃满）；
- 横线：滚动条频段里不允许出现"亮像素"（主题里所有正常颜色 R/G/B 都 ≤ 0x66），
  修前该频段实测有 342 个纯白像素 + 348 个 #9f9f9f 像素。
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidgetItem

from app.ui.pages.workbench.workbench_page import MODE_BOTH
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

SETTLE_MS: int = 180

#: 回归基线（1.6.0 r6 修完实测，offscreen 100% DPI 逻辑像素）
BASE_TRANSPORT_HEIGHT: dict[tuple[int, int], int] = {(1320, 820): 82, (1600, 900): 82}
BASE_TASK_TOOLBAR_HEIGHT: dict[tuple[int, int], int] = {(1320, 820): 58, (1600, 900): 54}
TOLERANCE: int = 2

#: 真机 150% DPI 下按钮 / 行高实测 31（本机 100% 是 27）
REAL_DPI_ROW_HEIGHT: int = 31


@pytest.fixture()
def arrange(qtbot, window: MainWindow):
    """摆到指定尺寸并**强制双栏**（下载中心 + 播放页同时在场）。"""

    def _arrange(width: int, height: int):
        window.resize(width, height)
        qtbot.wait(60)
        window.navigate("workbench")
        window.workbench_page.set_focus_mode(MODE_BOTH, auto=True)
        qtbot.wait(SETTLE_MS)
        assert window.workbench_page.mode == MODE_BOTH, "未能进入双栏工作台"
        return window.downloader_page, window.player_page

    return _arrange


def _bottom_in_viewport(button, viewport) -> tuple[int, int]:
    """按钮相对**工具条视口**的 top 与 bottom（``bottom`` 是 y + height）。"""
    top_left = button.mapTo(viewport, button.rect().topLeft())
    return top_left.y(), top_left.y() + button.height()


def _assert_task_toolbar_intact(page, tag: str) -> None:
    toolbar = page.task_toolbar_scroll
    holder = toolbar.widget()
    viewport = toolbar.viewport()
    assert holder is not None
    assert holder.height() >= holder.minimumSizeHint().height(), (
        f"[{tag}] 工具条内层 holder 被压扁：h={holder.height()} < "
        f"最小高 {holder.minimumSizeHint().height()}"
    )
    assert viewport.height() >= holder.minimumSizeHint().height(), (
        f"[{tag}] 视口 {viewport.height()} 装不下内容 {holder.minimumSizeHint().height()}"
        f"（工具栏 h={toolbar.height()}，横向滚动条是否占位要看这里）"
    )
    button = page.btn_open_folder
    top, bottom = _bottom_in_viewport(button, viewport)
    assert bottom <= viewport.height(), (
        f"[{tag}] 「打开所在目录」越出视口底边：bottom={bottom} > 视口高 {viewport.height()}"
        f"（工具条 h={toolbar.height()}，holder {holder.height()}/{holder.minimumSizeHint().height()}）"
    )
    assert button.height() >= button.minimumSizeHint().height(), (
        f"[{tag}] 按钮自身被削：{button.height()} < {button.minimumSizeHint().height()}"
    )


def _assert_video_empty_invariant(player_page, tag: str) -> str:
    """空状态要么完整落在视频区内，要么彻底隐藏且不占位。返回实际分支。"""
    state = player_page.video_empty_state
    holder = player_page.video_container
    if state.isVisible():
        assert state.height() >= state.minimumHeight(), (
            f"[{tag}] 空状态 h={state.height()} < 最小高 {state.minimumHeight()}"
        )
        assert state.y() + state.height() <= holder.height(), (
            f"[{tag}] 空状态溢出视频区：bottom={state.y() + state.height()} > "
            f"视频区 {holder.height()}（溢出 {state.y() + state.height() - holder.height()}px）"
        )
        for name in ("glyph_label", "title_label", "description_label", "hint_label"):
            label = getattr(state, name)
            if not label.isVisible():
                continue
            rect = label.geometry()
            assert rect.bottom() <= state.height(), (
                f"[{tag}] 空状态文字 {name} 被切：底边 {rect.bottom()} > 控件高 {state.height()}"
            )
        return "visible"
    # 隐藏分支：不许占位（画面吃满整个视频区，不留一条空白缝）
    assert player_page.video_widget.height() >= holder.height() - 8, (
        f"[{tag}] 空状态已隐藏但仍在占位：画面高 {player_page.video_widget.height()} "
        f"vs 视频区 {holder.height()}"
    )
    return "hidden"


def _bright_pixels(widget, band: int) -> int:
    """控件底部 ``band`` 行里"亮像素"（任一通道 > 0x64）的个数。

    主题里所有颜色最亮是 #f2f4f7（文字），滚动条槽/滑块是 #14161a / #333a44；
    修前那条横线是纯白 + #9f9f9f，远超阈值。
    """
    image = widget.grab().toImage()
    height, width = image.height(), image.width()
    top = max(0, height - band)
    count = 0
    for y in range(top, height):
        for x in range(width):
            color = image.pixelColor(x, y)
            if max(color.red(), color.green(), color.blue()) > 100:
                count += 1
    return count


# ---- 缺陷 1：任务工具条第二行不许被裁 --------------------------------
def test_task_toolbar_second_row_is_inside_viewport_at_1320(arrange) -> None:
    page, _player = arrange(1320, 820)
    assert page._task_toolbar_two_rows, "1320 双栏下应已折成两行（前提不成立）"
    _assert_task_toolbar_intact(page, "1320x820")


def test_task_toolbar_height_follows_holder_at_real_dpi_metrics(arrange, qtbot) -> None:
    """把行高放大到真机 150% DPI 的 31px：工具条必须跟着 holder 长到 66。

    反向验证：修前 ``max(34, toolbar.minimumSizeHint())`` 停在 58，
    而 holder 需要 66 —— 本用例会红（第二行 bottom=66 > 视口 58）。
    """
    page, _player = arrange(1320, 820)
    toolbar = page.task_toolbar_scroll
    holder = toolbar.widget()
    rows = (page.task_toolbar_row, page.task_toolbar_extra_row)
    buttons = (page.btn_cancel, page.btn_cancel_all, page.btn_open_folder)
    try:
        for widget in rows + buttons:
            widget.setMinimumHeight(REAL_DPI_ROW_HEIGHT)
        holder.layout().invalidate()
        holder.layout().activate()
        page._sync_task_toolbar_height()
        qtbot.wait(120)

        assert holder.minimumSizeHint().height() == REAL_DPI_ROW_HEIGHT * 2 + 4, (
            f"折行后 holder 需要 {REAL_DPI_ROW_HEIGHT * 2 + 4}，实测 "
            f"{holder.minimumSizeHint().height()}"
        )
        assert toolbar.height() >= holder.minimumSizeHint().height(), (
            f"工具条高 {toolbar.height()} < 折行后真实需求 "
            f"{holder.minimumSizeHint().height()}（第二行会被削掉）"
        )
        _assert_task_toolbar_intact(page, "1320x820@150%")
    finally:
        for widget in rows + buttons:
            widget.setMinimumHeight(0)
        page._sync_task_toolbar_buttons()
        holder.layout().invalidate()
        holder.layout().activate()
        page._sync_task_toolbar_height()
        qtbot.wait(120)


def test_task_toolbar_height_shrinks_back_after_metrics_return(arrange, qtbot) -> None:
    """不许出现"只升不降"的棘轮：度量回落之后高度要回到 58 附近。"""
    page, _player = arrange(1320, 820)
    toolbar = page.task_toolbar_scroll
    holder = toolbar.widget()
    for widget in (
        page.task_toolbar_row,
        page.task_toolbar_extra_row,
        page.btn_cancel,
        page.btn_cancel_all,
        page.btn_open_folder,
    ):
        widget.setMinimumHeight(REAL_DPI_ROW_HEIGHT)
    holder.layout().invalidate()
    holder.layout().activate()
    page._sync_task_toolbar_height()
    qtbot.wait(120)
    grown = toolbar.height()

    for widget in (
        page.task_toolbar_row,
        page.task_toolbar_extra_row,
        page.btn_cancel,
        page.btn_cancel_all,
        page.btn_open_folder,
    ):
        widget.setMinimumHeight(0)
    page._sync_task_toolbar_buttons()
    holder.layout().invalidate()
    holder.layout().activate()
    page._sync_task_toolbar_height()
    qtbot.wait(140)

    base = BASE_TASK_TOOLBAR_HEIGHT[(1320, 820)]
    assert grown > base, f"放大度量后工具条没长（{grown} vs 基线 {base}），实验无效"
    assert abs(toolbar.height() - base) <= TOLERANCE, (
        f"度量回落后工具条没缩回：{toolbar.height()}，基线 {base}±{TOLERANCE}"
    )


# ---- 缺陷 2：空状态不许溢出视频区 ------------------------------------
@pytest.mark.parametrize("width,height", [(1320, 820), (1040, 660), (900, 620)])
def test_video_empty_state_never_overflows_video_area(arrange, width, height) -> None:
    _page, player = arrange(width, height)
    branch = _assert_video_empty_invariant(player, f"{width}x{height}")
    assert branch in ("visible", "hidden")


def test_video_empty_state_hides_when_video_area_is_too_short(arrange, qtbot) -> None:
    """把视频区压到"空状态 + 画面"都装不下的高度：必须收起而不是硬塞。

    真机 900×620 就是这样：视频区 230，空状态 140 + 画面最小 140 = 280。
    """
    _page, player = arrange(1320, 820)
    state = player.video_empty_state
    holder = player.video_container
    need = state.minimumHeight() + player.video_widget.minimumHeight()
    try:
        holder.setMaximumHeight(need - 20)
        qtbot.wait(SETTLE_MS)
        player._sync_empty_state_heights()
        qtbot.wait(120)
        assert not state.isVisible(), (
            f"视频区 {holder.height()} 装不下 {need}，空状态却仍然可见（= 硬压到裁切）"
        )
        branch = _assert_video_empty_invariant(player, "受限视频区")
        assert branch == "hidden"
    finally:
        holder.setMaximumHeight(16777215)
        qtbot.wait(SETTLE_MS)
        player._sync_empty_state_heights()
        qtbot.wait(120)


def test_video_empty_state_returns_when_space_grows(arrange, qtbot) -> None:
    """收起是"按空间"的临时决定，空间回来必须自己回来（不是永久隐藏）。"""
    _page, player = arrange(1320, 820)
    state = player.video_empty_state
    holder = player.video_container
    need = state.minimumHeight() + player.video_widget.minimumHeight()
    holder.setMaximumHeight(need - 20)
    qtbot.wait(SETTLE_MS)
    player._sync_empty_state_heights()
    qtbot.wait(120)
    assert not state.isVisible(), "前置条件失败：受限时没有收起"

    holder.setMaximumHeight(16777215)
    qtbot.wait(SETTLE_MS)
    player._sync_empty_state_heights()
    qtbot.wait(120)
    assert state.isVisible(), "空间恢复后空状态没有回来（永久隐藏 = 变相删功能）"
    _assert_video_empty_invariant(player, "空间恢复")


# ---- 缺陷 3：横向滚动条不再画成 1px 深色线 --------------------------
def test_subtitle_scroll_horizontal_bar_is_styled(arrange) -> None:
    """字幕条：横向滚动条必须按主题样式画（10px 槽 + 圆角滑块），不是原生那条线。

    A/B 证据（修前 / 修后 grab 同一控件）：
    - 修前：视口 38px、滚动条 14px 高，底部频段有 342 个纯白像素与 348 个 #9f9f9f 像素；
    - 修后：视口 42px、滚动条 10px 高，底部频段最亮是滑块 #333a44（R=0x33）。
    """
    _page, player = arrange(1320, 820)
    area = player.subtitle_scroll
    bar = area.horizontalScrollBar()
    assert bar.isVisible(), (
        "字幕条内容在 1320 双栏下确实比视口宽（实测内容 1012 / 视口 582），"
        "本用例的前提是它真的出现了"
    )
    assert bar.height() <= 12, f"横向滚动条高 {bar.height()}，样式没生效（应 ≤ 12）"
    bright = _bright_pixels(area, bar.height())
    assert bright == 0, (
        f"字幕区底部 {bar.height()} 行仍有 {bright} 个亮像素 —— 就是那条 1px 深色线"
        f"（QSS 缺 QScrollBar:horizontal）"
    )
    assert area.viewport().height() >= area.height() - bar.height() - 2


def test_recent_list_has_no_horizontal_scrollbar(arrange, qtbot) -> None:
    """最近播放是文件名列表：横向滚动条没有意义，必须彻底关掉。"""
    _page, player = arrange(1320, 820)
    recent = player.recent_list
    recent.clear()
    recent.addItem(QListWidgetItem("D:/downloads/一个非常长的文件名_" * 6 + ".mp4"))
    qtbot.wait(120)
    assert recent.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff, (
        "最近播放列表的横向滚动条策略应为 AlwaysOff"
    )
    assert not recent.horizontalScrollBar().isVisible(), (
        f"最近播放列表仍有横向滚动条（h={recent.horizontalScrollBar().height()}）"
        f"—— 那条 1px 线就是它画的"
    )


# ---- 回归锁：控制条 / 任务工具条形态不变（±2px）--------------------
@pytest.mark.parametrize("width,height", [(1320, 820), (1600, 900)])
def test_transport_bar_shape_unchanged(arrange, width, height) -> None:
    _page, player = arrange(width, height)
    expected = BASE_TRANSPORT_HEIGHT[(width, height)]
    actual = player.transport_scroll.height()
    assert abs(actual - expected) <= TOLERANCE, (
        f"[{width}x{height}] 控制条高度 {actual}，基线 {expected}±{TOLERANCE}"
    )
    assert player.transport_bar.height() >= player.transport_bar.minimumSizeHint().height()


@pytest.mark.parametrize("width,height", [(1320, 820), (1600, 900)])
def test_task_toolbar_shape_unchanged(arrange, width, height) -> None:
    page, _player = arrange(width, height)
    expected = BASE_TASK_TOOLBAR_HEIGHT[(width, height)]
    actual = page.task_toolbar_scroll.height()
    assert abs(actual - expected) <= TOLERANCE, (
        f"[{width}x{height}] 任务工具条高度 {actual}，基线 {expected}±{TOLERANCE}"
    )
    if (width, height) == (1600, 900):
        assert not page._task_toolbar_two_rows, "1600 档应保持单行形态"
    _assert_task_toolbar_intact(page, f"{width}x{height}")
