"""工作台响应式门禁：窄窗口自动收窄 / 手动优先 / 切回入口 / 下载中心窄宽度无溢出。

背景（1.6.0 用户反馈）：窗口缩小时工作台两栏被压到各自最小宽（实测 900 窗口下
370/320，双栏物理下限 686，分隔器只剩 696），排版"挤成一团"；而 ``set_focus_mode``
三态**只能手动触发**，缩窗口不会自动切。

本文件锁四件事，全部离线（offscreen）：

1. **宽窗口回归锁**：1320/1600 下双栏、比例、页头高度、页面身份与 1.5.x 一致，
   并把这两档的实测几何（工作台尺寸 / 分隔器 sizes / 页面高度）逐项钉住；
2. **自动收窄**：工作台宽度 < ``NARROW_WIDTH`` 时自动单栏，页面对象**不重建**；
   1.6.0 起断点从 860 抬到 900（窗口 1080）—— 1040 窗口的双栏下下载中心只有
   371px（任务表出横向滚动条、日志面板被压到 118 < 自身 140 下限），不可用；
3. **手动优先**：用户手动选过模式后，resize 不再抢回控制权（``_auto_collapsed`` 语义）；
4. **切回入口**：页头三段切换器可点、状态正确、不增加页头高度；
5. **下载中心**：900/1000/1100 三档下页签无横向溢出（``hscroll`` 不出现）。
"""

from __future__ import annotations

import pytest

from app.ui.pages.workbench.workbench_page import (
    MODE_BOTH,
    MODE_DOWNLOADER,
    MODE_PLAYER,
    NARROW_WIDTH,
    WorkbenchPage,
)
from app.ui.shell.main_window import MainWindow
from app.ui.widgets.section_header import SectionHeader

pytestmark = pytest.mark.gui

#: 让 Qt 跑完一次布局 + 一次延迟重排（下载中心的折行判断在 0ms 定时器里）
SETTLE_MS: int = 150

#: 会触发自动收窄的窗口宽度（都对应工作台宽度 < NARROW_WIDTH）：
#: 900 → 页宽 720；1000 → 820；1030 → 850；1040 → 860（1.6.0 起也收窄）。
#: 断点落在窗口 1080（页宽 900 = NARROW_WIDTH）。
COLLAPSING_WINDOWS: tuple[int, ...] = (900, 1000, 1030, 1040)

#: 下载中心的三档窄窗口（brief 指定的 900/1000/1100）
NARROW_WINDOWS: tuple[int, ...] = (900, 1000, 1100)

#: 宽窗口两档（≥ 1320，回归锁）
WIDE_WINDOWS: tuple[tuple[int, int], ...] = ((1320, 820), (1600, 900))


def _workbench(window: MainWindow) -> WorkbenchPage:
    page = window.workbench_page
    assert isinstance(page, WorkbenchPage)
    return page


def _splitter_sizes(page: WorkbenchPage) -> list[int]:
    return list(page.splitter.sizes())


# ---- 1. 宽窗口回归锁 ------------------------------------------------------
def test_wide_window_keeps_two_panes_and_proportions(window: MainWindow, qtbot) -> None:
    """1320/1600 下仍是双栏、比例不变（播放器占 ~55%），且没有进入自动收窄。"""
    page = _workbench(window)

    for width, height in WIDE_WINDOWS:
        window.resize(width, height)
        qtbot.wait(SETTLE_MS)

        assert page.width() >= NARROW_WIDTH, (
            f"窗口 {width} 的工作台宽度只有 {page.width()}，断点判断的前提变了"
        )
        assert page.mode == MODE_BOTH, f"{width}×{height} 不该自动收窄，实际 {page.mode}"
        assert page.auto_collapsed is False
        assert page.visible_panel_names() == ["player", "downloader"]

        sizes = _splitter_sizes(page)
        assert sizes[0] > 0 and sizes[1] > 0, f"{width}×{height} 两栏都必须有实际宽度：{sizes}"
        ratio = sizes[0] / float(sizes[0] + sizes[1])
        assert 0.52 <= ratio <= 0.58, (
            f"{width}×{height} 播放器占比 {ratio:.3f} 偏离 1.5.x 的 0.553（{sizes}）"
        )
        assert sizes[1] >= 450, f"{width}×{height} 下载栏只有 {sizes[1]}px"


def test_wide_window_geometry_is_pinned(window: MainWindow, qtbot) -> None:
    """宽窗口回归锁（1.6.0 前实测值）：1320/1600 的几何必须逐项不变。

    这张表是改断点（860 → 900）之前实测的；断点只要不影响 >= 1080 的窗口，
    这些数字就一个都不该动。宽容差 ±2px 只吸收 Qt 布局的取整，不吸收"改小/改大"。

    =========  ===========  ================  ==================
    窗口        工作台        分隔器 sizes      播放器/下载器高度
    =========  ===========  ================  ==================
    1320×820   1140×742     [614, 496]        675 / 675
    1600×900   1420×822     [769, 621]        755 / 755
    =========  ===========  ================  ==================
    """
    from app.ui.pages.player.player_page import PlayerPage

    page = _workbench(window)

    expectations = {
        (1320, 820): (1140, 742, (614, 496), 675),
        (1600, 900): (1420, 822, (769, 621), 755),
    }

    for (width, height), (wb_w, wb_h, panes, pane_h) in expectations.items():
        window.resize(width, height)
        qtbot.wait(SETTLE_MS)

        assert page.mode == MODE_BOTH and page.auto_collapsed is False
        assert (page.width(), page.height()) == (wb_w, wb_h), (
            f"{width} 工作台变成 {page.width()}×{page.height()}，应保持 {wb_w}×{wb_h}"
        )

        sizes = _splitter_sizes(page)
        for got, want, name in zip(sizes, panes, ("播放器", "下载器")):
            assert abs(got - want) <= 2, (
                f"{width} {name}栏 {got}px 偏离 1.6.0 前实测 {want}px"
            )

        player, downloader = page.player_page, page.downloader_page
        assert isinstance(player, PlayerPage)
        for widget, name in ((player, "播放器"), (downloader, "下载器")):
            assert abs(widget.height() - pane_h) <= 2, (
                f"{width} {name}页高度 {widget.height()} 偏离 {pane_h}px"
            )
            # 页面自身不许被压到最小宽以下（控件会越界）
            assert widget.minimumSizeHint().width() <= widget.width(), (
                f"{width} {name}页最小宽 {widget.minimumSizeHint().width()} > "
                f"实际 {widget.width()}"
            )

        # 下载中心在这一档必须放得下（页签区不靠横向滚动兜底）
        assert downloader.minimumSizeHint().width() <= downloader.width()


def test_breakpoint_boundary_1040_collapses_1080_still_two_panes(
    window: MainWindow, qtbot
) -> None:
    """断点边界（1.6.0 改口径）：1040 自动收窄单栏；1080/1320 仍是双栏。

    **为什么把 1040 从"双栏"改成"单栏"**：1040×660 下工作台 860，双栏把下载
    中心压到 **371px** —— 表头「进度」被省略成「进」、任务表出现横向滚动条、
    任务面板被日志面板的 140px 下限挤到 193px。这个宽度的双栏物理上放得下、
    实际不可用，所以断点从 860（=窗口 1040）抬到 900（=窗口 1080）：
    1040 让给单栏（下载中心拿全部 860），1080 及以上的双栏承诺不变。
    """
    page = _workbench(window)

    window.resize(1040, 660)
    qtbot.wait(SETTLE_MS)
    assert page.width() == 860, f"1040 窗口的工作台宽度应为 860，实际 {page.width()}"
    assert page.mode != MODE_BOTH, "1040×660 应自动收窄为单栏（双栏下下载中心只有 371px）"
    assert page.auto_collapsed is True, "这条单栏必须由自动收窄产生，而不是用户手动选的"
    assert page.visible_panel_names() == ["player"]

    for width, height in ((1080, 660), (1320, 820)):
        window.resize(width, height)
        qtbot.wait(SETTLE_MS)
        assert page.width() >= NARROW_WIDTH, (
            f"{width} 窗口的工作台宽度 {page.width()} 应 >= 断点 {NARROW_WIDTH}"
        )
        assert page.mode == MODE_BOTH, f"{width}×{height} 必须保持双栏（既有布局承诺）"
        assert page.visible_panel_names() == ["player", "downloader"]


def test_downloader_single_pane_at_1040_is_usable(window: MainWindow, qtbot) -> None:
    """1040 收窄后，下载中心在单栏下必须**真的能用**（这是改断点的目的）。

    三条：① 拿到整幅宽度；② 任务表没有横向滚动条；③ 表头「进度」不被省略
    （列宽不小于文字宽度 —— Qt 的省略号只在 sectionSize < 文字宽度时出现）。
    """
    from app.ui.pages.downloader.downloader_page import TASK_COLUMNS

    page = _workbench(window)
    window.resize(1040, 660)
    qtbot.wait(SETTLE_MS)
    assert page.mode != MODE_BOTH, "前提：1040 已自动收窄"

    page.set_focus_mode(MODE_DOWNLOADER)  # 用户在单栏里切到下载中心
    qtbot.wait(SETTLE_MS)

    downloader = window.downloader_page
    assert downloader.isVisible()
    # 单栏 = 下载中心吃掉整幅工作台宽度（工作台 860 − 页面左右边距 12+12 = 836）
    assert downloader.width() >= page.width() - 30, (
        f"单栏下下载中心只有 {downloader.width()}px（工作台 {page.width()}px 未让位）"
    )

    # 有任务时任务表才会显示（无任务时栈里显示空状态，滚动条断言会变成空转）
    downloader._on_submitted(
        {"task_id": "t-1040-single", "url": "https://example.com/a.mp4", "title": "任务一"}
    )
    qtbot.wait(80)

    table = downloader.task_table
    assert table.isVisible(), "提交任务后任务表必须显示"
    assert table.horizontalScrollBar().isVisible() is False, (
        f"任务表出现横向滚动条：内容比视口宽 {table.horizontalScrollBar().maximum()}px"
    )

    header = table.horizontalHeader()
    column = list(TASK_COLUMNS).index("进度")
    need = header.fontMetrics().horizontalAdvance("进度")
    assert header.sectionSize(column) >= need, (
        f"「进度」列只有 {header.sectionSize(column)}px < 文字 {need}px，表头会被省略成「进」"
    )

    # 页签区：单栏下也不许出现横向滚动条
    problems: list[str] = []
    for index in range(downloader.tabs.count()):
        downloader.tabs.setCurrentIndex(index)
        qtbot.wait(30)
        area = downloader.tabs.widget(index)
        if area.horizontalScrollBar().isVisible():
            problems.append(f"页签「{downloader.tabs.tabText(index)}」")
    assert problems == [], f"1040 单栏下这些页签仍有横向滚动条：{problems}"


# ---- 2. 自动收窄（页面不重建）--------------------------------------------
def test_narrow_window_auto_collapses_without_rebuilding(window: MainWindow, qtbot) -> None:
    """宽度 < NARROW_WIDTH 自动单栏；页面对象身份不变（不重建、不重父）。"""
    page = _workbench(window)
    player, downloader = window.player_page, window.downloader_page
    player_id, downloader_id = id(player), id(downloader)

    for width in COLLAPSING_WINDOWS:
        window.resize(width, 820)
        qtbot.wait(SETTLE_MS)

        assert page.width() < NARROW_WIDTH
        assert page.mode == MODE_PLAYER, f"{width} 首次自动收窄应落到默认的播放器单栏"
        assert page.auto_collapsed is True, "自动收窄必须打上 _auto_collapsed 标记"
        assert page.visible_panel_names() == ["player"]

        # 页面没被重建：同一对象、仍挂在同一个 splitter 槽位
        assert id(page.player_page) == player_id
        assert id(page.downloader_page) == downloader_id
        assert page.splitter.widget(0) is player
        assert page.splitter.widget(1) is downloader
        assert page.splitter.count() == 2


def test_widening_restores_two_panes(window: MainWindow, qtbot) -> None:
    """收窄之后变宽：自动回到双栏，标记复位。"""
    page = _workbench(window)
    window.resize(900, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_PLAYER and page.auto_collapsed is True

    window.resize(1320, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_BOTH, "变宽后必须自动恢复双栏"
    assert page.auto_collapsed is False
    assert page.visible_panel_names() == ["player", "downloader"]
    sizes = _splitter_sizes(page)
    assert sizes[0] > 0 and sizes[1] > 0


# ---- 3. 手动优先 ----------------------------------------------------------
def test_manual_selection_outranks_resize(window: MainWindow, qtbot) -> None:
    """窄窗口里手动选单栏后：变宽不抢回双栏，再缩窄也不改用户的选择。"""
    page = _workbench(window)

    window.resize(1000, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_PLAYER and page.auto_collapsed is True

    page.set_focus_mode(MODE_DOWNLOADER)  # 用户手动选"下载"
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_DOWNLOADER
    assert page.auto_collapsed is False, "手动选择必须清掉自动收窄标记"

    window.resize(1320, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_DOWNLOADER, "手动选的单栏不被 resize 拉回双栏"

    window.resize(900, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_DOWNLOADER, "再次缩窄也不该改掉用户手动选的面板"
    assert page.visible_panel_names() == ["downloader"]


def test_auto_collapse_returns_to_last_active_panel(window: MainWindow, qtbot) -> None:
    """自动收窄回到"最后活跃的那个"面板，而不是永远播放器。"""
    page = _workbench(window)

    page.set_focus_mode(MODE_DOWNLOADER)  # 在宽窗口里用过下载中心
    qtbot.wait(SETTLE_MS)
    page.set_focus_mode(MODE_BOTH)
    qtbot.wait(SETTLE_MS)

    window.resize(900, 820)
    qtbot.wait(SETTLE_MS)
    assert page.mode == MODE_DOWNLOADER, "应回到最后一次活跃的下载器，而不是默认播放器"
    assert page.auto_collapsed is True


# ---- 4. 隐藏 ≠ 销毁 -------------------------------------------------------
def test_narrow_hides_one_panel_without_destroying_it(window: MainWindow, qtbot) -> None:
    """窄窗口下两个面板都还在 splitter 里，只是其中一个 isHidden()。"""
    page = _workbench(window)
    window.resize(900, 820)
    qtbot.wait(SETTLE_MS)

    player, downloader = page.player_page, page.downloader_page
    assert page.splitter.count() == 2
    assert player.parentWidget() is page.splitter
    assert downloader.parentWidget() is page.splitter

    # 可见侧：既 isVisible 又不 isHidden
    assert player.isVisible() is True
    assert player.isHidden() is False
    # 收起侧：isVisible 为 False，且**确实被 hide**（不是"父窗口没显示"造成的假 False）
    assert downloader.isVisible() is False
    assert downloader.isHidden() is True

    # 被收起的页面内部结构完好（没被销毁/重建）
    assert downloader.tabs.count() == 5
    assert downloader.task_table is not None


# ---- 5. 切回入口：页头三段切换器 ------------------------------------------
def test_focus_switcher_buttons_switch_modes(window: MainWindow, qtbot) -> None:
    """三段切换器可点、选中态与 mode 一致。"""
    page = _workbench(window)
    window.resize(1320, 820)
    qtbot.wait(SETTLE_MS)

    buttons = page._switcher_buttons  # 测试直接读控件表，避免再造一套公开 API
    assert set(buttons) == {MODE_BOTH, MODE_PLAYER, MODE_DOWNLOADER}

    buttons[MODE_PLAYER].click()
    qtbot.wait(60)
    assert page.mode == MODE_PLAYER
    assert buttons[MODE_PLAYER].isChecked() and not buttons[MODE_BOTH].isChecked()

    buttons[MODE_DOWNLOADER].click()
    qtbot.wait(60)
    assert page.mode == MODE_DOWNLOADER
    assert buttons[MODE_DOWNLOADER].isChecked()

    buttons[MODE_BOTH].click()
    qtbot.wait(60)
    assert page.mode == MODE_BOTH
    assert page.visible_panel_names() == ["player", "downloader"]
    assert buttons[MODE_BOTH].isChecked()


def test_both_segment_disabled_at_narrow_width_and_hint_visible(
    window: MainWindow, qtbot
) -> None:
    """窄窗口下"双栏"段置灰并说明原因；副标题必须告诉用户怎么切回去。"""
    page = _workbench(window)
    window.resize(900, 820)
    qtbot.wait(SETTLE_MS)

    both = page._switcher_buttons[MODE_BOTH]
    assert both.isEnabled() is False, "窄窗口下双栏不可用，必须置灰而不是静默压扁"
    assert str(NARROW_WIDTH) in both.toolTip(), "置灰必须给出可解释的门槛"

    subtitle = page.header.subtitle_label.text()
    assert "自动收窄" in subtitle and "放大窗口" in subtitle, (
        f"副标题要说明怎么切回去，实际 {subtitle!r}"
    )

    window.resize(1320, 820)
    qtbot.wait(SETTLE_MS)
    assert both.isEnabled() is True


def test_focus_switcher_does_not_grow_header_height(window: MainWindow, qtbot) -> None:
    """切换器放在页头同一行：页头高度必须与"没有切换器的同文案页头"一致。"""
    page = _workbench(window)
    window.resize(1320, 820)
    qtbot.wait(SETTLE_MS)

    plain = SectionHeader("工作台", page.header.subtitle_label.text())
    qtbot.addWidget(plain)
    plain.show()
    qtbot.wait(30)

    assert page.header.sizeHint().height() == plain.sizeHint().height(), (
        f"页头被切换器撑高了：sizeHint {page.header.sizeHint().height()} "
        f"vs 纯文字页头 {plain.sizeHint().height()}"
    )
    assert page._switcher.height() <= page.header.height(), "切换器不得高于页头"
    plain.close()


# ---- 6. 下载中心：窄宽度无横向溢出 ----------------------------------------
@pytest.mark.parametrize("width", NARROW_WINDOWS)
def test_downloader_has_no_horizontal_overflow(window: MainWindow, qtbot, width: int) -> None:
    """900/1000/1100 三档：每个页签内容都放得下（无横向滚动条）。"""
    window.resize(width, 820)
    window.navigate("downloader")
    qtbot.wait(SETTLE_MS)

    page = window.downloader_page
    assert page.isVisible()
    assert page.minimumSizeHint().width() <= page.width(), (
        f"{width} 窗口下下载页最小宽 {page.minimumSizeHint().width()} > 实际 {page.width()}"
    )

    problems: list[str] = []
    for index in range(page.tabs.count()):
        page.tabs.setCurrentIndex(index)
        qtbot.wait(40)
        area = page.tabs.widget(index)
        inner = area.widget()
        name = page.tabs.tabText(index)
        if inner is None:
            problems.append(f"页签「{name}」没有内容控件")
            continue
        if area.horizontalScrollBar().isVisible():
            problems.append(
                f"页签「{name}」出现横向滚动条：内容 {inner.width()} > 视口 {area.viewport().width()}"
            )
        if inner.minimumSizeHint().width() > area.viewport().width():
            problems.append(
                f"页签「{name}」内容最小宽 {inner.minimumSizeHint().width()} > 视口 "
                f"{area.viewport().width()}"
            )

    assert problems == [], f"{width} 窗口：" + "；".join(problems)
