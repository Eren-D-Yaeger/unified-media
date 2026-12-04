"""工作台页面：播放器与下载器**并列同屏**，可拖动分隔。

关键设计（V1 验收核心）：
- 左右面板是**同一批 Page 对象**，不是副本；切到"播放中心/下载中心"时通过
  ``set_focus_mode`` 只显示一侧，而不是重建页面或搬动控件（搬动控件会打断
  V2 的 mpv ``wid`` 渲染面）；
- 因此播放/下载在任何导航切换下都不会中断。

模式：
- ``both``      工作台：左右并列
- ``player``    播放中心：仅播放器
- ``downloader`` 下载中心：仅下载器

响应式收窄（1.6.0）：
- 窗口变窄时**自动**从 ``both`` 切到单栏，变宽后自动回到 ``both``；依据是
  ``NARROW_WIDTH``（见常量注释）；
- 只认"自动收窄"状态（``_auto_collapsed``）：用户在窄窗口里手动选过模式后，
  resize 不再抢回去，也不会因为变宽被强行拉回双栏；
- 页头右侧常驻三段切换器（双栏 / 播放 / 下载），窄窗口下"双栏"置灰并给出原因
  —— 收窄之后用户一眼能看到怎么切回去。
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from PySide6.QtCore import Qt

from app.ui.widgets.section_header import SectionHeader

MODE_BOTH: str = "both"
MODE_PLAYER: str = "player"
MODE_DOWNLOADER: str = "downloader"

#: 自动收窄断点：取"工作台页面自身宽度"（不是窗口宽度）。
#:
#: 为什么是 900（= 窗口 1080）：
#: 1. 双栏的物理下限 = 播放器最小 360 + 下载器最小 320 + 分隔条 6 = **686**。
#: 工作台页面宽度 = 窗口宽度 - 左侧导航 180，页面内还留 12+12 边距。
#: 2. **1040 窗口（工作台 860）的双栏实测不可用**：下载器只剩 **371px** ——
#: 表头「进度」被省略成「进」、任务表出现横向滚动条、任务面板被日志面板的
#: 140px 下限挤到只剩 193px。此时分隔器总量 836，离物理下限 686 只有 150px
#: 余量，"两栏都在"不等于"两栏都能用"。所以断点必须抬到 1040 之上。
#: 3. 取 900：1040 窗口（860）< 900 → 自动单栏，下载中心拿到整幅 860；
#: 1080 窗口（900）不小于 900 → 保持双栏（这是宽窗口行为的起点）。
#: 4. 900 而不是更激进的 1260：1320×820 / 1600×900 的既有布局承诺
#: （``tests/gui/test_workbench_responsive.py`` 的宽窗口回归锁）要求双栏、
#: 比例 0.553、下载栏 ≥ 450px —— 900 之下这几条全部不受影响。
#: 所以：窗口 < 1080 自动单栏；窗口 ≥ 1080 的双栏行为与之前完全一致。
NARROW_WIDTH: int = 900

#: 页头三段切换器单个按钮的高度（px）。必须 ≤ 页头文字列高度（标题 17 + 副标题 12
#: + 间距 2），否则会把页头撑高——页头高度由 tests/gui/test_workbench_responsive.py 锁定。
SEGMENT_HEIGHT: int = 26

_CURSOR_POINTING = Qt.CursorShape.PointingHandCursor

MODE_LABELS: dict[str, str] = {
    MODE_BOTH: "双栏",
    MODE_PLAYER: "播放",
    MODE_DOWNLOADER: "下载",
}

_MODE_SUBTITLES: dict[str, str] = {
    MODE_BOTH: "左：播放器 · 右：下载器（可拖动中间分隔条调整比例）",
    MODE_PLAYER: "播放器独占视图 —— 与工作台左侧是同一个页面实例，播放不会中断",
    MODE_DOWNLOADER: "下载器独占视图 —— 与工作台右侧是同一个页面实例，任务不会中断",
}

#: 自动收窄时用这一组**短**副标题替换原文案：用户必须一眼看到"怎么切回去"，
#: 又不能把页头撑高（副标题是 ``wordWrap=True`` 的，长一点就换行 → 页头 39 → 53px）。
_AUTO_COLLAPSED_SUBTITLES: dict[str, str] = {
    MODE_PLAYER: "播放器独占视图 · 窗口较窄已自动收窄，放大窗口恢复双栏",
    MODE_DOWNLOADER: "下载器独占视图 · 窗口较窄已自动收窄，放大窗口恢复双栏",
}


class WorkbenchPage(QWidget):
    """工作台：播放器 + 下载器并列。

    Args:
        player_page: 播放中心页面实例（由路由统一创建，保证全局唯一）。
        downloader_page: 下载中心页面实例。
        parent: 父控件。
    """

    def __init__(
        self,
        player_page: QWidget,
        downloader_page: QWidget,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PageRoot")

        self.player_page = player_page
        self.downloader_page = downloader_page
        self._mode: str = MODE_BOTH
        #: 当前单栏是"自动收窄"来的（True）还是"用户手动选的"（False）。
        #: 只有 True 才允许在变宽时自动恢复双栏 —— 这就是"手动选择优先"。
        self._auto_collapsed: bool = False
        #: 最后一次单栏模式：自动收窄优先回到"最后活跃的那个"，首次默认播放器。
        self._last_single_mode: str = MODE_PLAYER

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        self.header = SectionHeader("工作台", _MODE_SUBTITLES[MODE_BOTH], self)
        self._switcher = self._build_switcher()
        self.header.add_trailing(self._switcher)
        root.addWidget(self.header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("WorkbenchSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)

        # 显式给出可收缩的最小宽度（QA S2）：不要让子控件自然撑大把窗口顶死。
        # 真实限制见 docs/KNOWN_ISSUES.md K17（窗口最小 1040×660，1024×768 屏幕放不下）。
        player_page.setMinimumWidth(360)
        downloader_page.setMinimumWidth(320)

        self.splitter.addWidget(player_page)
        self.splitter.addWidget(downloader_page)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        # 初始比例按"两侧最小宽度"给，避免窄窗口下右侧被压到最小宽以下（S2）
        self.splitter.setSizes([520, 420])
        root.addWidget(self.splitter, 1)

        self._sync_switcher()

    # ---- 页头切换器 -----------------------------------------------------
    def _build_switcher(self) -> QWidget:
        """页头右侧的三段切换器（双栏 / 播放 / 下载）。

        放在 ``SectionHeader`` 的 trailing 区（与标题同一行），不额外占高度；
        复用通用 ``QPushButton`` 的外观（QSS 见 ``#FocusSegment``），不新造控件风格。
        """
        box = QWidget(self)
        box.setObjectName("FocusSwitcher")
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self._switcher_group = QButtonGroup(box)
        self._switcher_group.setExclusive(True)
        self._switcher_buttons: dict[str, QPushButton] = {}
        for mode in (MODE_BOTH, MODE_PLAYER, MODE_DOWNLOADER):
            button = QPushButton(MODE_LABELS[mode], box)
            button.setObjectName("FocusSegment")
            button.setCheckable(True)
            button.setCursor(_CURSOR_POINTING)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setFixedHeight(SEGMENT_HEIGHT)
            button.setToolTip(f"切到{MODE_LABELS[mode]}视图")
            # 默认参数固定 mode（避免闭包里拿到循环最后一个值）
            button.clicked.connect(lambda _checked=False, m=mode: self.set_focus_mode(m))
            layout.addWidget(button, 0)
            self._switcher_group.addButton(button)
            self._switcher_buttons[mode] = button
        return box

    def _sync_switcher(self) -> None:
        """把切换器的选中态与"双栏是否可用"同步到当前宽度。"""
        narrow = self._is_narrow()
        both = self._switcher_buttons[MODE_BOTH]
        both.setEnabled(not narrow)
        both.setToolTip(
            f"窗口太窄：双栏需要工作台宽度 ≥ {NARROW_WIDTH}px（当前 {self.width()}px）；"
            "放大窗口后自动恢复"
            if narrow
            else "播放器与下载器并列（工作台默认视图）"
        )
        for mode, button in self._switcher_buttons.items():
            button.setChecked(mode == self._mode)

    # ---- 模式 -----------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def auto_collapsed(self) -> bool:
        """当前单栏是否由"自动收窄"产生（False = 用户手动选的）。"""
        return self._auto_collapsed

    def _is_narrow(self) -> bool:
        """是否需要收窄：以**自身宽度**为准，且只在真正显示时判断。"""
        return self.isVisible() and 0 < self.width() < NARROW_WIDTH

    def set_focus_mode(self, mode: str, *, auto: bool = False) -> None:
        """切换三态视图；只改可见性与比例，**不重建、不重父**任何页面。

        Args:
            mode: ``both`` / ``player`` / ``downloader``。
            auto: 内部标记——由 :meth:`resizeEvent` / :meth:`showEvent` 触发的
                自动收窄/恢复传 ``True``，用户或路由的显式选择传 ``False``。
                显式选择会清掉 ``_auto_collapsed``，从此 resize 不再抢回控制权。
        """
        if mode not in _MODE_SUBTITLES:
            mode = MODE_BOTH

        if mode == MODE_BOTH and not auto and self._is_narrow():
            # 窄窗口里"双栏"物理上放不下（见 NARROW_WIDTH）：按自动收窄处理，
            # 否则等于把用户又塞回挤成一团的老样子。
            self._apply_auto_collapse()
            return

        if not auto:
            self._auto_collapsed = False
        if mode in (MODE_PLAYER, MODE_DOWNLOADER):
            self._last_single_mode = mode
        self._apply_mode(mode)
        self._sync_switcher()

    def _apply_auto_collapse(self) -> None:
        """收窄：回到最后一次活跃的单栏模式，并打上"自动"标记。"""
        self._auto_collapsed = True
        self._apply_mode(self._last_single_mode)
        self._sync_switcher()

    def _apply_mode(self, mode: str) -> None:
        """真正落地三态：只管可见性、分隔比例与副标题。"""
        self._mode = mode

        show_player = mode in (MODE_BOTH, MODE_PLAYER)
        show_downloader = mode in (MODE_BOTH, MODE_DOWNLOADER)

        self.player_page.setVisible(show_player)
        self.downloader_page.setVisible(show_downloader)

        if mode == MODE_BOTH:
            self.splitter.setSizes([520, 420])
        elif mode == MODE_PLAYER:
            self.splitter.setSizes([1000, 0])
        else:
            self.splitter.setSizes([0, 1000])

        subtitle = _MODE_SUBTITLES[mode]
        if self._auto_collapsed and mode != MODE_BOTH:
            subtitle = _AUTO_COLLAPSED_SUBTITLES[mode]
        self.header.set_subtitle(subtitle)

    # ---- 自动收窄 / 恢复 ------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self._auto_apply_for_width()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        """首次显示时也判一次：构造期宽度不可信（布局还没跑）。"""
        super().showEvent(event)
        self._auto_apply_for_width()

    def _auto_apply_for_width(self) -> None:
        """按当前宽度自动收窄或恢复；**只**处理自动收窄状态。"""
        if not self.isVisible() or self.width() <= 0:
            return

        if self.width() < NARROW_WIDTH:
            if self._mode == MODE_BOTH:
                self._apply_auto_collapse()
            else:
                self._sync_switcher()
            return

        if self._auto_collapsed:
            # 只有"自动收窄"来的才自动恢复；用户手动选的单栏保持不动。
            self._auto_collapsed = False
            self._apply_mode(MODE_BOTH)
        self._sync_switcher()

    # ---- 供测试断言 -----------------------------------------------------
    def visible_panel_names(self) -> list[str]:
        names: list[str] = []
        if self.player_page.isVisible():
            names.append("player")
        if self.downloader_page.isVisible():
            names.append("downloader")
        return names


__all__ = [
    "MODE_BOTH",
    "MODE_DOWNLOADER",
    "MODE_PLAYER",
    "NARROW_WIDTH",
    "WorkbenchPage",
]
