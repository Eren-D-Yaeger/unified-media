"""窄窗口布局门禁（1.6.0 真机 150% DPI 截图缺陷 A/B/C 的回归锁）。

三条缺陷都不是"看起来有点挤"，而是**控件真的画不出来**：

A. 900 档控制条右端被裁 —— 时间码显示成 ``00:00 / 00:0``，音量/全屏按钮落在
   可视区外。根因不是最小宽不够，而是控制条装在 ``widgetResizable(False)`` 的
   滚动区里：内层宽度只在视口变宽时被撑大、**从不缩回**（实测三档都停在
   1040px），于是每一档都要横向滚动才能看到右端。
B. 1040/900 档播放列表按钮成「残字」（``＋文件`` → ``文``）—— 五个按钮的自然
   宽总和 361px，布局把它们压到 26~45px，而 ``setMaximumWidth(52)`` 还额外
   卡了一道。
C. 1320 双栏任务区「打开所在目录」右缘被裁 —— 最小宽写死 98，QSS 的
   ``padding: 6px 14px`` 让自然宽变成 108，被压掉 10px，右边框/圆角画不出来；
   同一处的横向滚动条就是用户截图里那条 1px 贯穿线（视口宽 415 = 线长 415）。

本文件把这些写成**几何不变量**（不靠截图比对）：

1. 控制条任何子控件的右缘都不越过父容器（900/1040/1320/1600 四档）；
2. 时间码宽度 ≥ ``fontMetrics`` 实测所需的 "00:00 / 00:00" 宽；
3. 播放列表按钮要么是完整文字、要么是图标（宽度都够画），不允许残字；
4. 任务区三个按钮不越过视口、不被压到自然宽以下、横向滚动条不出现。
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QPushButton, QWidget

from app.ui.pages.player.player_page import TIME_TEXT_TEMPLATE
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

#: 四档目标窗口（逻辑像素）
SIZES: tuple[tuple[int, int], ...] = (
    (900, 620),
    (1040, 660),
    (1320, 820),
    (1600, 900),
)

#: QSS 给普通按钮的水平 chrome：``padding: 6px 14px`` 的 28 + 上下边框 2
BUTTON_CHROME: int = 30
#: 图标模式专用样式 ``QPushButton#PlaylistTool`` 的水平 chrome：``padding: 4px 2px`` 的 4 + 边框 2
ICON_CHROME: int = 6


@pytest.fixture()
def make_window(qtbot, context):
    """按尺寸造主窗口（每个用例各自建、结尾统一 close）。"""
    windows: list[MainWindow] = []

    def factory(width: int, height: int) -> MainWindow:
        window = MainWindow(context=context)
        qtbot.addWidget(window)
        window.resize(width, height)
        window.show()
        qtbot.wait(200)
        windows.append(window)
        return window

    yield factory
    for window in windows:
        window.close()


def _transport_controls(page) -> list[tuple[str, QWidget]]:
    return [
        ("打开", page.btn_open),
        ("上一个", page.btn_prev),
        ("播放", page.btn_play),
        ("下一个", page.btn_next),
        ("停止", page.btn_stop),
        ("进度", page.position_slider),
        ("时间码", page.time_label),
        ("倍速", page.speed_combo),
        ("音量", page.volume_slider),
        ("静音", page.btn_mute),
        ("全屏", page.btn_fullscreen),
    ]


# ---------------------------------------------------------------------------
# 缺陷 A：控制条不越界 / 时间码完整 / 音量与全屏可见
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("width,height", SIZES)
def test_transport_controls_stay_inside_parent(make_window, width: int, height: int) -> None:
    """控制条任何子控件都要完整落在**视口**里（缺陷 A 的核心不变量）。

    口径用视口而不是内层 widget：1.6.0 的内层被钉在 1040px 时，"右缘 ≤ 内层宽"
    是成立的（满宽本身就是内层），越界的其实是视口 —— 用户看到的裁切就在这里。
    """
    page = make_window(width, height).player_page
    viewport = page.transport_scroll.viewport()
    limit = viewport.width()

    offenders = []
    for label, widget in _transport_controls(page):
        top_left = widget.mapTo(viewport, QPoint(0, 0))
        right = top_left.x() + widget.width() - 1
        if right > limit - 1:
            offenders.append(f"{label} right={right} > 视口 {limit}（宽 {widget.width()}）")
        if top_left.x() < 0:
            offenders.append(f"{label} 左缘越界 x={top_left.x()}")
    assert offenders == [], f"[{width}x{height}] 控制条子控件越界：" + "；".join(offenders)


@pytest.mark.parametrize("width,height", SIZES)
def test_transport_content_follows_viewport(make_window, width: int, height: int) -> None:
    """内层宽度必须跟随视口（1.6.0 的 ``widgetResizable(False)`` 会把它钉在 1040px）。"""
    page = make_window(width, height).player_page
    viewport = page.transport_scroll.viewport().width()
    bar = page.transport_bar
    assert bar.width() <= viewport, (
        f"[{width}x{height}] 控制条内层 {bar.width()} 宽于视口 {viewport}："
        "又回到「内层只增不减」的老路，右端会被推到视口外"
    )
    assert not page.transport_scroll.horizontalScrollBar().isVisible(), (
        f"[{width}x{height}] 控制条还需要横向滚动 → 右端控件在视口外（缺陷 A 复发）"
    )


@pytest.mark.parametrize("width,height", SIZES)
def test_time_label_is_wide_enough_for_full_text(make_window, width: int, height: int) -> None:
    """时间码宽度 ≥ ``fontMetrics`` 实测所需（900 档被切成 00:00 / 00:0 的回归锁）。"""
    page = make_window(width, height).player_page
    label = page.time_label
    needed = label.fontMetrics().horizontalAdvance(TIME_TEXT_TEMPLATE)
    assert label.width() >= needed, (
        f"[{width}x{height}] 时间码宽 {label.width()} < 显示 {TIME_TEXT_TEMPLATE!r} "
        f"所需的 {needed}（会显示成 00:00 / 00:0）"
    )
    assert label.minimumWidth() >= needed, (
        f"[{width}x{height}] 时间码最小宽 {label.minimumWidth()} < 所需 {needed}"
    )
    # 只"够宽"还不够：它必须在视口里（真机截图里被切掉是因为整块被推到视口外）
    viewport = page.transport_scroll.viewport()
    origin = label.mapTo(viewport, QPoint(0, 0))
    assert origin.x() + label.width() <= viewport.width(), (
        f"[{width}x{height}] 时间码右缘 {origin.x() + label.width()} 越过视口 "
        f"{viewport.width()}（会显示成 00:00 / 00:0）"
    )


@pytest.mark.parametrize("width,height", [(900, 620), (1040, 660), (1320, 820)])
def test_volume_and_fullscreen_buttons_are_visible(make_window, width: int, height: int) -> None:
    """音量与全屏按钮必须真的在可视区里（900 档原先整只跑到视口外）。"""
    page = make_window(width, height).player_page
    viewport = page.transport_scroll.viewport()
    for label, widget in (("静音", page.btn_mute), ("全屏", page.btn_fullscreen)):
        assert widget.isVisible(), f"[{width}x{height}] {label} 按钮不可见"
        origin = widget.mapTo(viewport, QPoint(0, 0))
        assert 0 <= origin.x() and origin.x() + widget.width() <= viewport.width(), (
            f"[{width}x{height}] {label} 按钮在视口外：x={origin.x()} "
            f"w={widget.width()} 视口={viewport.width()}"
        )
        assert widget.width() >= widget.minimumSizeHint().width(), (
            f"[{width}x{height}] {label} 按钮被压扁："
            f"{widget.width()} < {widget.minimumSizeHint().width()}"
        )


@pytest.mark.parametrize("width,height", [(900, 620), (1320, 820), (1600, 900)])
def test_narrow_window_wraps_secondary_transport_controls(
    make_window, width: int, height: int
) -> None:
    """窄档折成两行：主行的播放/进度/时间码仍在第一行，次级控件在第二行。"""
    page = make_window(width, height).player_page
    bar = page.transport_bar
    assert bar.wrapped is True, (
        f"[{width}x{height}] 控制条没有折行（单行最小宽 {bar.single_row_width()}，"
        f"视口 {page.transport_scroll.viewport().width()}）"
    )
    assert bar.secondary_row.isVisible() is True
    # 主行控件在同一行、次行控件整体在下面
    assert page.position_slider.mapTo(bar, QPoint(0, 0)).y() < page.volume_slider.mapTo(
        bar, QPoint(0, 0)
    ).y(), "进度条与音量条应分处两行"


def test_wide_window_keeps_single_row_transport(make_window) -> None:
    """1040（单栏整幅，视口 804）仍是一行：宽档布局不因这次修复改变。"""
    page = make_window(1040, 660).player_page
    bar = page.transport_bar
    assert bar.wrapped is False, (
        f"1040 档不该折行（单行需要 {bar.single_row_width()}，"
        f"视口 {page.transport_scroll.viewport().width()}）"
    )
    # 一行时全部控件同高一行（y 相同）
    ys = {page.btn_open.mapTo(bar, QPoint(0, 0)).y()}
    ys.add(page.btn_fullscreen.mapTo(bar, QPoint(0, 0)).y())
    assert len(ys) == 1, f"1040 档控件不在同一行：y={sorted(ys)}"


@pytest.mark.parametrize("width,height", [(1040, 660), (1320, 820), (1600, 900)])
def test_transport_buttons_keep_natural_width(make_window, width: int, height: int) -> None:
    """按钮不被压到自然宽以下（宽档 ±1px 容差，Qt 布局的整数取整）。"""
    page = make_window(width, height).player_page
    for label, widget in _transport_controls(page):
        if isinstance(widget, QPushButton):
            need = widget.minimumSizeHint().width()
            assert widget.width() + 1 >= need, (
                f"[{width}x{height}] {label} 按钮 {widget.width()} < 自然宽 {need}"
            )


# ---------------------------------------------------------------------------
# 缺陷 B：播放列表按钮不许出现残字
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("width,height", SIZES)
def test_playlist_buttons_never_clip_their_text(make_window, width: int, height: int) -> None:
    """每个按钮的宽度都够画它当前的文字（文字模式）或图标（图标模式）。"""
    page = make_window(width, height).player_page
    row = page.playlist_button_row
    chrome = ICON_CHROME if row.icon_mode else BUTTON_CHROME
    offenders = []
    for button in row.buttons:
        text = button.text()
        needed = button.fontMetrics().horizontalAdvance(text) + chrome
        if button.width() < needed:
            offenders.append(
                f"{text!r} 宽 {button.width()} < 需要 {needed}（会显示成残字）"
            )
        if not text:
            offenders.append("按钮文字为空")
    assert offenders == [], f"[{width}x{height}] 播放列表按钮残字：" + "；".join(offenders)


@pytest.mark.parametrize("width,height", SIZES)
def test_playlist_buttons_are_either_full_text_or_icon(
    make_window, width: int, height: int
) -> None:
    """呈现只有两种合法形态：完整文字（``＋文件``）或单字形图标（``＋``）+ tooltip。"""
    page = make_window(width, height).player_page
    row = page.playlist_button_row
    full_texts = {"＋文件", "＋目录", "－", "↑", "↓"}
    for button in row.buttons:
        text = button.text()
        if row.icon_mode:
            assert len(text) == 1, f"[{width}x{height}] 图标模式下文字应只有一个字形，实际 {text!r}"
            assert button.toolTip(), f"[{width}x{height}] 图标按钮 {text!r} 缺 tooltip"
        else:
            assert text in full_texts, (
                f"[{width}x{height}] 文字模式下按钮文字不完整：{text!r}（应为 {full_texts} 之一）"
            )


def test_playlist_buttons_use_icons_when_panel_is_narrow(make_window) -> None:
    """窄面板（1320 双栏实测 169px）下必须是图标模式 —— 五个完整文字放不下。"""
    page = make_window(1320, 820).player_page
    row = page.playlist_button_row
    assert row.icon_mode is True, (
        f"面板 {page.playlist_panel.width()}px 下仍是文字模式："
        f"单行需要 {row.sizeHint().width()}px"
    )
    assert [b.text() for b in row.buttons] == ["＋", "⊞", "－", "↑", "↓"]


def test_playlist_button_row_stays_shrinkable(make_window) -> None:
    """按钮行自身的最小宽只有一个按钮，不把面板的最小宽顶上去。"""
    page = make_window(1320, 820).player_page
    row = page.playlist_button_row
    assert row.minimumSizeHint().width() <= 60, (
        f"按钮行最小宽 {row.minimumSizeHint().width()}，会把播放列表面板撑宽"
    )


def test_playlist_panel_ratio_regression(make_window) -> None:
    """1320 双栏的播放列表宽度与这次修复前一致（±2px）。"""
    page = make_window(1320, 820).player_page
    assert abs(page.playlist_panel.width() - 169) <= 2, (
        f"播放列表宽 {page.playlist_panel.width()}px 偏离 169px（这次修复不该改比例）"
    )


@pytest.mark.parametrize("width,height", SIZES)
def test_playlist_panel_children_do_not_overlap(
    make_window, width: int, height: int
) -> None:
    """播放列表面板的子控件**不能互相重叠**（垂直预算不够时的实测缺陷）。

    1040×660 / 900×620 实测：面板总最小高 344 > 面板实际 310，Qt 只能压空状态，
    空状态又被 ``minimumHeight`` 钳回真实高度 → 压在按钮行上（重叠 30~65px，
    现象是「列表为空」的虚线框盖在按钮底下）。修法见 ``_build_side_panel`` 的
    列表最小高与 ``_sync_playlist_empty_visibility``。
    """
    page = make_window(width, height).player_page
    panel = page.playlist_panel
    items = [
        ("列表", page.playlist_list),
        ("空状态", page.playlist_empty_state),
        ("按钮行", page.playlist_button_row),
        ("最近播放", page.recent_list),
    ]
    spans = []
    for name, widget in items:
        if not widget.isVisible():
            continue
        origin = widget.mapTo(panel, QPoint(0, 0))
        spans.append((origin.y(), origin.y() + widget.height(), name))
    spans.sort()
    overlaps = [
        f"{n1}({b1}) 压住 {n2}({y2})"
        for (y1, b1, n1), (y2, _b2, n2) in zip(spans, spans[1:])
        if b1 > y2
    ]
    assert overlaps == [], f"[{width}x{height}] 播放列表面板子控件重叠：" + "；".join(overlaps)


# ---------------------------------------------------------------------------
# 缺陷 C：任务区工具条三按钮不被裁 + 1px 黑线（横向滚动条）消失
# ---------------------------------------------------------------------------
def test_task_toolbar_buttons_not_clipped_at_1320(make_window) -> None:
    """1320 双栏：三个按钮都完整（宽度 ≥ 自然宽，右缘不越过视口）。"""
    page = make_window(1320, 820).downloader_page
    toolbar = page.task_toolbar_scroll
    viewport = toolbar.viewport()
    assert viewport.width() > 0
    for label, button in (
        ("取消", page.btn_cancel),
        ("全取消", page.btn_cancel_all),
        ("打开所在目录", page.btn_open_folder),
    ):
        assert button.isVisible(), f"{label} 按钮不可见"
        assert button.width() >= button.sizeHint().width() - 1, (
            f"{label} 被压到 {button.width()} < 自然宽 {button.sizeHint().width()}"
            "（右边框/圆角会画不出来）"
        )
        origin = button.mapTo(viewport, QPoint(0, 0))
        assert origin.x() + button.width() <= viewport.width(), (
            f"{label} 右缘 {origin.x() + button.width()} 越过视口 {viewport.width()}"
        )


def test_task_toolbar_has_no_horizontal_scrollbar_at_1320(make_window) -> None:
    """1px 贯穿线 = 工具条的横向滚动条：修好后它不该再出现。

    线长 415px == 视口宽（真机 UIA 实测），且只在按钮超出视口时才会被创建 ——
    按钮不再超宽，滚动条就不存在，Qt 也就没有东西可画。
    """
    page = make_window(1320, 820).downloader_page
    toolbar = page.task_toolbar_scroll
    bar = toolbar.horizontalScrollBar()
    assert bar.maximum() == 0, f"横向滚动条仍有 {bar.maximum()}px 可滚（内容超出视口）"
    assert bar.isVisible() is False, "横向滚动条仍然可见（= 那条 1px 线）"


def test_task_toolbar_wraps_open_folder_button_at_1320(make_window) -> None:
    """一行塞不下时「打开所在目录」折到第二行，而不是被裁/进滚动条。"""
    page = make_window(1320, 820).downloader_page
    assert page._task_toolbar_two_rows is True
    row_widget = page.task_toolbar_row
    origin_row = page.btn_open_folder.mapTo(row_widget, QPoint(0, 0))
    # 折行后它不在主行控件之间的水平范围里：y 应当大于主行按钮的 y
    assert page.btn_open_folder.mapTo(
        page.task_toolbar_scroll.widget(), QPoint(0, 0)
    ).y() > page.btn_cancel.mapTo(page.task_toolbar_scroll.widget(), QPoint(0, 0)).y(), (
        "「打开所在目录」没有折到第二行"
    )
    assert origin_row is not None


def test_task_toolbar_single_row_at_1600(make_window) -> None:
    """1600 双栏（视口 388）一行放得下：不折行、不滚动（宽档布局不变）。"""
    page = make_window(1600, 900).downloader_page
    assert page._task_toolbar_two_rows is False
    assert page.task_toolbar_scroll.horizontalScrollBar().isVisible() is False
    ys = {
        page.btn_cancel.mapTo(page.task_toolbar_scroll.widget(), QPoint(0, 0)).y(),
        page.btn_open_folder.mapTo(page.task_toolbar_scroll.widget(), QPoint(0, 0)).y(),
    }
    assert len(ys) == 1, f"1600 档按钮不在同一行：y={sorted(ys)}"
