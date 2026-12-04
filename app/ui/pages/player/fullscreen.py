"""播放器「真全屏」的基础设施（快照 / 悬浮控制条 / 面积计算）。

为什么**不能**把视频控件搬到另一个窗口：
    mpv 的 ``wid`` 在实例存活期间不可更改。``AudioSurface.winId()`` 一旦变化，
    mpv 仍然在往旧句柄渲染 —— 表现为黑屏/无画面。所以真全屏只能"让原有控件树
    里的视频区在布局中自然铺满"：主窗口 ``showFullScreen()`` + 隐藏所有非视频
    面板，视频控件位置不变。

本模块只提供三件无副作用的小工具：

1. :class:`FullscreenSnapshot` —— 进入全屏前拍照、退出时精确还原
   （splitter 尺寸 / 各控件 ``isVisible()`` / 窗口 ``windowState`` 与 ``geometry``
   / 页面布局边距）。快照**只存在内存里**，不写配置，因此不会把"上次全屏时的
   布局"污染到下次启动。
2. :class:`ControlOverlay` —— 控制条的悬浮覆盖层：``setParent(video_container)``
   + ``raise_()`` + 半透明背景。**不做独立顶层窗口**：顶层窗口会抢焦点，
   导致 mpv 失焦后键盘快捷键失效。
3. 屏幕/面积计算的纯函数（``screen_for_window`` / ``available_area_ratio``），
   给 GUI 测试与 ``--fullscreen-selftest`` 共用同一口径。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Sequence

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QScreen
from PySide6.QtWidgets import QSplitter, QVBoxLayout, QWidget

__all__ = [
    "ControlOverlay",
    "FullscreenSnapshot",
    "OVERLAY_GAP",
    "OVERLAY_HIDE_MS",
    "available_area_ratio",
    "screen_for_window",
]

#: 鼠标静止多久后隐藏悬浮控制条（毫秒）——需求写死 2 秒
OVERLAY_HIDE_MS: int = 2000

#: 悬浮控制条与视频区底边的间距（像素）
OVERLAY_GAP: int = 12

#: 悬浮控制条左右留白（像素）
OVERLAY_SIDE_GAP: int = 8

_LOGGER = logging.getLogger("unifiedmedia.ui.player.fullscreen")


# ---------------------------------------------------------------------------
# 屏幕 / 面积
# ---------------------------------------------------------------------------
def screen_for_window(window: QWidget | None) -> QScreen | None:
    """返回窗口当前所在的屏幕（多显示器时必须用"窗口所在那块屏"）。

    取值顺序：窗口句柄报告的屏幕 → ``QWidget.screen()`` → 主屏。
    offscreen 平台同样可用（只有一个 800×800 的虚拟屏）。
    """
    if window is None:
        return None
    handle = window.windowHandle()
    if handle is not None:
        screen = handle.screen()
        if screen is not None:
            return screen
    screen = window.screen()
    if screen is not None:
        return screen
    from PySide6.QtGui import QGuiApplication

    return QGuiApplication.primaryScreen()


def available_area_ratio(widget: QWidget | None, screen: QScreen | None) -> float:
    """``widget`` 的可视矩形面积 / 屏幕**可用**区域面积。

    "可用区域"用 ``availableGeometry()``（Windows 上已扣掉任务栏），
    口径比 ``geometry()`` 更严格：全屏窗口若真的铺满，比值应接近 1.0，
    而"只把主窗口放大、侧边栏还在"的假全屏通常只有 0.55~0.75。
    """
    if widget is None or screen is None:
        return 0.0
    area = widget.rect().width() * widget.rect().height()
    usable = screen.availableGeometry()
    total = usable.width() * usable.height()
    if total <= 0:
        return 0.0
    return float(area) / float(total)


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------
@dataclass(eq=False)
class FullscreenSnapshot:
    """进入全屏前的界面状态快照（内存对象，不落盘）。

    Attributes:
        window: 目标窗口（通常是 ``MainWindow``，独立测试时是页面本身）。
        window_state: ``int(window.windowState())``（正常/最大化/全屏）。
        geometry: 进入前的窗口几何（``QRect``）。
        visibility: ``[(widget, was_visible)]``，**父控件在前**，保证还原顺序正确。
        margins: 页面根布局的 ``(左, 上, 右, 下)`` 边距。
        splitter_sizes: ``[(splitter, sizes)]``，玩家分栏与工作台分栏都要还原。
    """

    window: QWidget
    window_state: Qt.WindowState
    geometry: QRect
    visibility: list[tuple[QWidget, bool]] = field(default_factory=list)
    margins: tuple[int, int, int, int] = (0, 0, 0, 0)
    layout: QVBoxLayout | None = None
    splitter_sizes: list[tuple[QSplitter, list[int]]] = field(default_factory=list)

    # ---- 拍照 -----------------------------------------------------------
    @classmethod
    def capture(
        cls,
        *,
        window: QWidget,
        widgets: Sequence[QWidget],
        splitters: Sequence[QSplitter] = (),
        margins: tuple[int, int, int, int] = (0, 0, 0, 0),
        layout: QVBoxLayout | None = None,
    ) -> "FullscreenSnapshot":
        """记录窗口状态、控件可见性、页面边距与分栏尺寸。"""
        visibility = [(widget, bool(widget.isVisible())) for widget in widgets if widget is not None]
        sizes = [
            (splitter, list(splitter.sizes()))
            for splitter in splitters
            if splitter is not None
        ]
        return cls(
            window=window,
            window_state=window.windowState(),
            geometry=QRect(window.geometry()),
            visibility=visibility,
            margins=tuple(int(v) for v in margins),  # type: ignore[arg-type]
            layout=layout,
            splitter_sizes=sizes,
        )

    # ---- 还原 -----------------------------------------------------------
    def restore(self) -> None:
        """精确还原：窗口状态/几何 → 边距 → 可见性 → 分栏尺寸。"""
        window = self.window
        try:
            state = self.window_state
            if state & Qt.WindowState.WindowMaximized or state & Qt.WindowState.WindowFullScreen:
                window.setWindowState(state)
            else:
                window.showNormal()
            if not self.geometry.isNull() and not self.geometry.isEmpty():
                window.setGeometry(self.geometry)
        except RuntimeError:  # pragma: no cover - 窗口已销毁
            _LOGGER.debug("还原窗口状态失败（窗口可能已销毁）", exc_info=True)

        try:
            if self.layout is not None:
                self.layout.setContentsMargins(*self.margins)
        except Exception:  # noqa: BLE001 - 还原布局失败不应抛给调用方
            _LOGGER.debug("还原页面边距失败", exc_info=True)

        # 父控件先还原：否则子控件 setVisible(True) 会被隐藏的父级吞掉
        for widget, visible in self.visibility:
            try:
                widget.setVisible(visible)
            except RuntimeError:  # pragma: no cover - 控件已销毁
                _LOGGER.debug("还原控件可见性失败（控件已销毁）", exc_info=True)

        for splitter, sizes in self.splitter_sizes:
            try:
                splitter.setSizes(list(sizes))
            except RuntimeError:  # pragma: no cover - 控件已销毁
                _LOGGER.debug("还原分栏尺寸失败（分栏已销毁）", exc_info=True)

    def reapply_splitter_sizes(self) -> None:
        """再落一次分栏尺寸。

        ``showNormal()`` 之后 Qt 会重算一次布局，可能把刚设置的 sizes 顶掉；
        在下一轮事件循环补一次，保证退出全屏后的比例与进入前一致。
        """
        for splitter, sizes in self.splitter_sizes:
            try:
                if splitter.isVisible():
                    splitter.setSizes(list(sizes))
            except RuntimeError:  # pragma: no cover - 控件已销毁
                _LOGGER.debug("补设分栏尺寸失败（分栏已销毁）", exc_info=True)


# ---------------------------------------------------------------------------
# 悬浮控制条
# ---------------------------------------------------------------------------
class ControlOverlay(QWidget):
    """视频区上方的半透明控制条容器（子控件，不是顶层窗口）。

    Args:
        parent: 必须是视频容器（``PlayerPage.video_container``），这样覆盖层
            永远跟着视频区走，且不会成为独立顶层窗口抢焦点。
    """

    #: 控制条高度 = 传输条 60 + 上下留白
    HEIGHT: int = 72

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ControlOverlay")
        # 半透明背景需要 WA_StyledBackground，否则 QWidget 子类不绘制背景
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.setAutoFillBackground(False)
        self.setFixedHeight(self.HEIGHT)
        self.setStyleSheet(
            "QWidget#ControlOverlay {"
            " background-color: rgba(16, 17, 20, 200);"
            " border-radius: 10px;"
            "}"
        )
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(6, 6, 6, 6)
        self._layout.setSpacing(0)
        self.hide()

    # ---- 装载 / 卸载控制条 ---------------------------------------------
    def adopt(self, widget: QWidget) -> None:
        """把控制条控件挂进覆盖层（调用方负责 ``setParent``）。"""
        self._layout.addWidget(widget)
        widget.show()

    def release(self) -> QWidget | None:
        """把控制条控件从覆盖层摘下来（不销毁），返回它。"""
        if self._layout.count() == 0:
            return None
        item = self._layout.takeAt(0)
        return item.widget() if item is not None else None

    # ---- 位置 -----------------------------------------------------------
    def place_over_parent(self) -> None:
        """贴在父控件（视频区）底部居中。"""
        host = self.parentWidget()
        if host is None:
            return
        width = max(0, host.width() - 2 * OVERLAY_SIDE_GAP)
        top = max(0, host.height() - self.height() - OVERLAY_GAP)
        self.setGeometry(OVERLAY_SIDE_GAP, top, width, self.height())

    # ---- 语义化状态 -----------------------------------------------------
    @property
    def is_shown(self) -> bool:
        return self.isVisible()

    def reveal(self) -> None:
        self.place_over_parent()
        self.show()
        self.raise_()

    def conceal(self) -> None:
        self.hide()
