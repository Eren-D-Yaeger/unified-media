"""播放中心页面（V2 完整实现）。

职责：**只做界面与输入**，所有播放行为委托给 :class:`PlayerService`。
页面对象在进程内唯一（工作台左侧与"播放中心"共享同一实例），
因此切换导航不重建视频面、不中断播放。

结构：

    SectionHeader（打开视频…）
    ┌──────────────── QSplitter ────────────────┐
    │ VideoWidget（libmpv wid 渲染面）            │ 播放列表 + 最近播放
    └───────────────────────────────────────────┘
    控制条：打开 ⏮ ▶ ⏭ ■ | 进度 时间 | 倍速 音量 静音 全屏
    字幕条：字幕轨循环 加载字幕 ±0.1s A-/A+ | 生成字幕 翻译字幕

快捷键：空格 播放/暂停、←/→ 5s、↑/↓ 音量、[ ] 倍速、F 全屏、Esc 退出、M 静音、Ctrl+O 打开。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QRect,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QScrollArea,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.services.player.ai_subtitle import AsrResult, SubprocessAsrBackend, subtitle_output_path
from app.services.player.player_service import PlayerService
from app.ui.pages.player.fullscreen import (
    OVERLAY_HIDE_MS,
    ControlOverlay,
    FullscreenSnapshot,
    screen_for_window,
)
from app.ui.pages.player.video_widget import VideoWidget
from app.ui.widgets.empty_state import EmptyState
from app.ui.widgets.section_header import SectionHeader

TICK_INTERVAL_MS: int = 200
#: 边译边挂的落盘 + ``sub-reload`` 节流间隔（E2 实测单次 reload ≤16ms、可重复，
#: 每窗口都刷新会白烧 CPU；600ms 对用户是"几乎实时"，对播放零影响）。
PARTIAL_FLUSH_MS: int = 600
SPEED_CHOICES: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0)
MEDIA_FILTER = (
    "媒体文件 (*.mp4 *.mkv *.avi *.mov *.flv *.wmv *.webm *.m4v *.ts *.mp3 *.flac *.wav *.m4a);;所有文件 (*.*)"
)


def format_time(seconds: float) -> str:
    """秒 → ``mm:ss`` / ``h:mm:ss``。"""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class _AiThread(QThread):
    """后台线程跑 ASR；进度与结果通过信号回到 UI 线程。"""

    progress = Signal(float, str)
    completed = Signal(object)

    def __init__(self, backend, video: str, output: str, model_size: str, language: str, task: str, parent=None) -> None:
        super().__init__(parent)
        self._backend = backend
        self._video = video
        self._output = output
        self._model_size = model_size
        self._language = language
        self._task = task

    def run(self) -> None:
        try:
            result = self._backend.generate(
                self._video,
                self._output,
                model_size=self._model_size,
                language=self._language,
                task=self._task,
                progress=lambda percent, message: self.progress.emit(float(percent), message or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 线程里绝不能吞掉异常导致信号丢失
            result = AsrResult(ok=False, error=f"AI 字幕线程异常：{exc}")
        self.completed.emit(result)


class _HardSubtitleThread(QThread):
    """后台跑硬字幕 OCR（外层 videocr-cli.exe）；进度与结果经信号回 UI 线程。"""

    progress = Signal(float, str)
    completed = Signal(object)

    def __init__(self, service, video: str, output: str, language: str = "ch", parent=None) -> None:
        super().__init__(parent)
        self._service = service
        self._video = video
        self._output = output
        self._language = language

    def run(self) -> None:
        try:
            result = self._service.extract(
                self._video,
                self._output,
                lang=self._language,
                on_progress=lambda percent, message: self.progress.emit(float(percent), message or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 线程里丢异常等于信号丢失，UI 永久卡住
            from app.services.player.hard_subtitle_service import OcrResult

            result = OcrResult(ok=False, error=f"OCR 线程异常：{exc}")
        self.completed.emit(result)


class _ClickableLabel(QLabel):
    """可点击的 QLabel（字幕状态标签 → 弹出进度菜单）。

    为什么不装事件过滤器：字幕条上装了多个过滤器（手势/全屏），再插一个会互相
    抢事件；现在只在需要"可点"的这一个标签上重写 ``mousePressEvent``。
    """

    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _TranslateThread(QThread):
    """后台跑 ``TranslationService.translate_cues``（**不用面板**）。

    线程里只做"翻译"这一件事，所有 Qt 操作（写文件除外）都通过信号回 UI 线程：
    ``on_progress`` → 字数进度、``on_partial`` → 边译边挂、终态三选一
    （``done`` / ``failed`` / ``cancelled``）。

    取消是**协作式**的：``request_stop()`` 置位后由 ``should_stop`` 传给服务层，
    服务层在窗口边界退出，已译部分仍然返回（所以"取消"也能保留成果）。
    """

    progress = Signal(int, int)
    partial = Signal(object, int, int)
    done = Signal(object)
    failed = Signal(str)
    cancelled = Signal(object)

    def __init__(self, service, cues, *, src: str, dst: str, parent=None) -> None:
        super().__init__(parent)
        self._service = service
        self._cues = list(cues)
        self._src = src
        self._dst = dst
        self._stop = threading.Event()

    # ---- 取消 -----------------------------------------------------------
    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    # ---- 线程体 ---------------------------------------------------------
    def run(self) -> None:
        try:
            result = self._service.translate_cues(
                self._cues,
                src=self._src,
                dst=self._dst,
                on_progress=lambda done, total: self.progress.emit(int(done), int(total)),
                on_partial=lambda cues, done, total: self.partial.emit(list(cues), int(done), int(total)),
                should_stop=self._stop.is_set,
            )
        except Exception as exc:  # noqa: BLE001 - 线程里绝不能吞异常导致信号丢失
            self.failed.emit(str(exc) or exc.__class__.__name__)
            return
        if self._stop.is_set():
            self.cancelled.emit(result)
        else:
            self.done.emit(result)


class _VideoGestureFilter(QObject):
    """只装在视频控件/视频容器上的手势过滤器：双击 → 切全屏。

    为什么单独一个过滤器对象：全屏期间 :class:`PlayerPage` 自身会被装到
    ``QApplication`` 上（用于"任意按键唤出控制条"），同一个双击事件会被控件级
    与 App 级各投递一次 —— 若两处都处理，双击会连切两次（全屏后又立刻退出，
    用户看到的是"双击没反应"）。拆成独立对象后双击只在一个地方处理。
    """

    def __init__(self, page: "PlayerPage") -> None:
        super().__init__(page)
        self._page = page
        self._handled: QEvent | None = None

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802 (Qt 命名)
        try:
            if event.type() == QEvent.Type.MouseButtonDblClick:
                # 子控件忽略事件时 Qt 会把它再投递给父控件（视频控件 → 视频容器），
                # 同一个事件对象会进本过滤器两次。按对象身份去重 —— 只切一次，
                # 同时**不 accept**（避免吃掉其它交互）。
                if self._handled is not event:
                    self._handled = event
                    self._page.toggle_fullscreen()
        except Exception:  # noqa: BLE001 - 手势过滤失败不能影响其它交互
            self._page._logger.debug("双击手势处理失败", exc_info=True)
        return False  # 永不吃事件


#: 控制条时间码的模板串（按它算"完整显示"需要的宽度，见 ``_sync_time_label_width``）
TIME_TEXT_TEMPLATE: str = "00:00 / 00:00"

#: 播放列表 / 最近播放两个列表的最小高（2 行）。QListWidget 默认按 4~5 行报
#: ``minimumSizeHint``（≈90px），会把播放列表面板的总最小高顶到 344px，
#: 而 1040×660 下面板只有 310px —— 见 ``_build_side_panel`` 的说明。
PLAYLIST_LIST_MIN_HEIGHT: int = 40


class _TransportBar(QFrame):
    """播放器底部控制条：**宽度不够时把次级控件折到第二行**。

    为什么不再靠横向滚动"不裁切"（1.6.0 的写法）：滚动区是
    ``widgetResizable(False)``，内层控件按 ``sizeHint`` 定宽，而 ``QScrollArea``
    **只在视口变宽时把它撑大、从不缩回**。真机 + offscreen 三档实测内层宽度都停在
    **1040px**（视口分别是 582 / 804 / 664），于是每一档都要横向滚动才能看到右端：
    时间码被切成 ``00:00 / 00:0``，音量与全屏按钮整只落在视口外。

    规则（顺序即布局顺序，优先级靠左）：
    1. 主行：打开 / 上一个 / 播放 / 下一个 / 停止 / 进度条（吃满剩余宽）/ 时间码；
    2. 次行：倍速 / 音量 / 静音 / 全屏；
    3. 宽度 ≥ 单行最小宽 → 全部放主行（与宽窗口现状一致）；
       否则次行显示，主行的进度条让出宽度后仍然完整可见。
    """

    #: 单行时的滚动区高度（与 1.6.0 的 60 保持一致）
    SINGLE_HEIGHT: int = 60
    #: 折行时的高度：两行（27+4+27）+ 上下内边距 16 + 余量
    WRAPPED_HEIGHT: int = 82
    #: 单行模式下进度条至少要有这么宽 —— 更窄的进度条没法拖，宁可折行
    MIN_SLIDER_WIDTH: int = 120

    layout_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ContentPanel")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(4)
        self._outer = outer

        self.primary_row = QWidget(self)
        self.primary_layout = QHBoxLayout(self.primary_row)
        self.primary_layout.setContentsMargins(0, 0, 0, 0)
        self.primary_layout.setSpacing(6)

        self.secondary_row = QWidget(self)
        self.secondary_layout = QHBoxLayout(self.secondary_row)
        self.secondary_layout.setContentsMargins(0, 0, 0, 0)
        self.secondary_layout.setSpacing(6)

        outer.addWidget(self.primary_row)
        outer.addWidget(self.secondary_row)
        self.secondary_row.setVisible(False)

        self._primary: list[QWidget] = []
        self._secondary: list[QWidget] = []
        self._stretch: QWidget | None = None
        self._wrapped = False
        self._reflowing = False

    # ---- 配置 -----------------------------------------------------------
    def set_rows(
        self,
        primary: list[QWidget],
        secondary: list[QWidget],
        *,
        stretch: QWidget | None = None,
    ) -> None:
        """登记两段控件（``stretch`` = 在主行里吃满剩余宽的那个）。"""
        self._primary = list(primary)
        self._secondary = list(secondary)
        self._stretch = stretch
        self._apply(wrapped=False)

    @property
    def wrapped(self) -> bool:
        return self._wrapped

    def single_row_width(self) -> int:
        """单行放下全部控件所需的宽（与当前是否折行无关）。

        口径：按钮/时间码/倍速按**自然宽**（不压缩，文字完整），两个滑块按
        "能用的下限"—— 进度条 ``MIN_SLIDER_WIDTH``（32px 的进度条没法拖），
        音量条按自身 ``minimumWidth``。这样判断出来的是"这一行是否**不需要**压
        任何控件就能放下"，而不是"压到极限能不能塞进去"。
        """
        items = self._primary + self._secondary
        if not items:
            return 0
        margins = self._outer.contentsMargins()
        total = 0
        for widget in items:
            if isinstance(widget, QSlider):
                total += (
                    max(self.MIN_SLIDER_WIDTH, widget.minimumWidth())
                    if widget is self._stretch
                    else max(0, widget.minimumWidth())
                )
            else:
                total += max(widget.sizeHint().width(), widget.minimumSizeHint().width())
        return (
            total
            + margins.left()
            + margins.right()
            + self.primary_layout.spacing() * (len(items) - 1)
        )

    # ---- 布局 -----------------------------------------------------------
    def _apply(self, *, wrapped: bool) -> None:
        for layout in (self.primary_layout, self.secondary_layout):
            while layout.count():
                layout.takeAt(0)
        if wrapped:
            self._fill(self.primary_layout, self._primary)
            self.secondary_layout.addStretch(1)
            self._fill(self.secondary_layout, self._secondary)
        else:
            self._fill(self.primary_layout, self._primary + self._secondary)
        self.secondary_row.setVisible(wrapped)
        self._wrapped = wrapped
        self.updateGeometry()

    def _fill(self, layout: QHBoxLayout, widgets: list[QWidget]) -> None:
        for widget in widgets:
            layout.addWidget(widget, 1 if widget is self._stretch else 0)

    def refresh_layout(self) -> None:
        """按当前宽度决定是否折行（幂等；宽度未变时什么也不做）。"""
        if self._reflowing or not self._primary:
            return
        width = self.width()
        if width <= 0:
            return
        want = width < self.single_row_width()
        if want == self._wrapped:
            return
        self._reflowing = True
        try:
            self._apply(wrapped=want)
        finally:
            self._reflowing = False
        self.layout_changed.emit(want)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self.refresh_layout()


class _PlaylistButtonRow(QWidget):
    """播放列表底部按钮行：**放不下完整文字就整行换成紧凑图标**，绝不出现残字。

    背景（真机 150% DPI + offscreen 四档实测）：``＋文件 / ＋目录 / － / ↑ / ↓``
    五个按钮的自然宽总和 361px（QSS 的 ``padding: 6px 14px`` 让每个按钮至少 43px），
    而面板常态只有 169~235px。原来用 ``QHBoxLayout`` + ``setMinimumWidth(26)`` +
    ``setMaximumWidth(52)``：布局把它们一路压到 26~45px，文字只剩「文 / 目 / ≡ / | / |」。

    做法（三条都是实测踩出来的）：
    1. **单行、不折行**：播放列表面板在 900×620 下只有 248px 高，已经塞满了标题 /
       列表 / 空状态 / 按钮行 / 最近播放。折成两行需要 58px，会把空状态顶到按钮
       下面重叠（实测 y=132 压住 y=88..194 的空状态）。所以宁可让按钮变窄也不加高。
    2. **图标模式用专用 QSS padding**（``#PlaylistTool``，4px 2px）：通用按钮的
       14px 水平内边距在 13px 字形上等于 28px 的空白，那是「五个按钮放不下」的根因。
       紧凑后单个图标按钮 ≈19px，五个一行 111px，面板最窄时也放得下。
    3. **文字模式不改 padding**（仍用通用按钮样式）：面板够宽时呈现 ``＋文件``。
    两种模式互斥、整行同时切换 —— 不会出现"一半文字一半图标"。

    判据只用**本控件当前宽度**与文字模式的固有宽度比大小，与当前模式无关（不自我确认）。
    """

    #: 按钮间距
    SPACING: int = 4
    #: 通用按钮样式的水平 chrome：``padding: 6px 14px`` 的 28 + 上下边框 2
    BUTTON_CHROME: int = 30
    #: 紧凑图标按钮的 objectName（QSS 里把水平 padding 收到 2px）
    ICON_OBJECT_NAME: str = "PlaylistTool"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[tuple[QPushButton, str, str, str]] = []
        self._icon_mode = False
        self._mode_applied = False
        self._switching = False
        self.setMinimumWidth(0)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(self.SPACING)
        self._layout = layout

    # ---- 组装 -----------------------------------------------------------
    def add_entry(
        self, button: QPushButton, text: str, icon: str, tip: str
    ) -> None:
        button.setToolTip(tip)
        # 尾部留一个 stretch（先把上一个挪走）：按钮保持自然宽、**左对齐**，不被拉开变形
        if self._layout.count():
            self._layout.takeAt(self._layout.count() - 1)
        self._layout.addWidget(button, 0)
        self._layout.addStretch(1)
        self._entries.append((button, text, icon, tip))

    @property
    def buttons(self) -> list[QPushButton]:
        return [entry[0] for entry in self._entries]

    @property
    def icon_mode(self) -> bool:
        return self._icon_mode

    # ---- 尺寸 -----------------------------------------------------------
    def _needed_width(self, button: QPushButton, text: str, chrome: int) -> int:
        return max(26, button.fontMetrics().horizontalAdvance(text) + chrome)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt 命名)
        """最小宽 = **一个**紧凑图标按钮：面板可以窄到只放一个，不被这行顶宽。"""
        if not self._entries:
            return super().minimumSizeHint()
        narrowest = max(
            self._needed_width(button, icon, 6)
            for button, _text, icon, _tip in self._entries
        )
        return QSize(narrowest, max(0, self._row_height()))

    def _row_height(self) -> int:
        if not self._entries:
            return 0
        return max(entry[0].sizeHint().height() for entry in self._entries)

    def _text_single_row_width(self) -> int:
        widths = [
            self._needed_width(button, text, self.BUTTON_CHROME)
            for button, text, _icon, _tip in self._entries
        ]
        if not widths:
            return 0
        return sum(widths) + self.SPACING * (len(widths) - 1)

    # ---- 模式 -----------------------------------------------------------
    def reflow(self) -> None:
        """按当前宽度决定"完整文字 / 紧凑图标"（幂等）。"""
        if self._switching or not self._entries:
            return
        width = self.width()
        if width <= 0:
            return
        icon_mode = width < self._text_single_row_width()
        if self._mode_applied and icon_mode == self._icon_mode:
            return
        self._switching = True
        try:
            self._icon_mode = icon_mode
            self._mode_applied = True
            name = self.ICON_OBJECT_NAME if icon_mode else ""
            for button, text, icon, tip in self._entries:
                button.setText(icon if icon_mode else text)
                button.setToolTip(tip)
                if button.objectName() != name:
                    button.setObjectName(name)
                    # objectName 参与 QSS 选择器：必须重新 polish 才会换 padding
                    style = button.style()
                    style.unpolish(button)
                    style.polish(button)
                    button.updateGeometry()
            self.updateGeometry()
        finally:
            self._switching = False

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self.reflow()


class PlayerPage(QWidget):
    """播放中心页面。"""

    def __init__(
        self,
        player: PlayerService | None = None,
        parent: QWidget | None = None,
        *,
        glossary_path: str | Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PlayerPage")
        self._logger = logging.getLogger("unifiedmedia.ui.player")
        self.player = player
        self._ai_thread: _AiThread | None = None
        #: 硬字幕 OCR 线程（None = 没有任务）
        self._ocr_thread: _HardSubtitleThread | None = None
        self._suppress_slider = False
        self._duration_for_slider = 0.0
        #: 翻译面板（单例，不重复创建；关闭后置空）
        self._translation_panel: Any | None = None
        # ---- 一键后台翻译的状态（任务归播放页所有，不归面板）------------
        #: 后台翻译线程（None = 没有任务）
        self._translate_thread: _TranslateThread | None = None
        #: 用户的原始 SRT（**只读**，任何情况下都不写它）
        self._translate_source = ""
        #: 边译边挂用的副本 ``<stem>.<dst>.translating.srt``
        self._translate_copy = ""
        #: 全部译完后写出的最终文件 ``<stem>.<dst>.srt``
        self._translate_final = ""
        self._translate_dst = ""
        self._translate_total = 0
        #: 最新一次 ``on_partial`` 的快照（尚未落盘的）
        self._translate_pending: list | None = None
        self._translate_last_flush = 0.0
        #: 进度菜单 / 错误提示框（保持引用，避免被 GC 掉）
        self._translate_menu: Any | None = None
        self._translate_error_box: Any | None = None
        #: 术语词典 JSON 落盘位置（None = 只在面板内存里）
        self._glossary_path = glossary_path
        # 全屏（真全屏）状态：快照存在 = 当前处于全屏
        self._fs_snapshot: FullscreenSnapshot | None = None
        self._fs_transport_moved = False
        self._app_filter_installed = False
        self._gesture_filter = _VideoGestureFilter(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        self._root_layout = root

        self.header = SectionHeader("播放中心", "本地视频播放 · 倍速 · 字幕 · 播放列表 · 断点续播", self)
        self.btn_open_header = QPushButton("打开视频…", self)
        self.btn_open_header.setObjectName("PrimaryButton")
        self.btn_open_header.clicked.connect(self.open_file_dialog)
        self.header.add_trailing(self.btn_open_header)
        root.addWidget(self.header)

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.main_splitter.setObjectName("PlayerSplitter")
        self.main_splitter.setChildrenCollapsible(False)
        self.video_placeholder = self._build_video_area()
        self.playlist_panel = self._build_side_panel()
        # 分隔条拖动会改子面板宽度（不改本页宽度），空状态的高度要跟着重算。
        self.playlist_panel.installEventFilter(self)
        self.main_splitter.addWidget(self.video_placeholder)
        self.main_splitter.addWidget(self.playlist_panel)
        self.main_splitter.setStretchFactor(0, 4)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setSizes([720, 300])
        root.addWidget(self.main_splitter, 1)

        # 控制条：**不再**靠横向滚动"不裁切"。1.6.0 用 ``widgetResizable(False)``
        # 的内层控件（只增不减）实测在 1320/1040/900 三档都停在 1040px，右端
        # （时间码结尾、音量、全屏）永远在视口外。现在内层跟随视口铺满，
        # 宽度不够时由 ``_TransportBar`` 折成两行（见该类文档）。
        self.transport_scroll = QScrollArea(self)
        self.transport_scroll.setObjectName("TransportScroll")
        self.transport_scroll.setWidgetResizable(True)
        self.transport_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.transport_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.transport_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.transport_scroll.setFixedHeight(_TransportBar.SINGLE_HEIGHT)
        self.transport_bar = self._build_transport_bar()
        self.transport_scroll.setWidget(self.transport_bar)
        self.transport_bar.layout_changed.connect(self._on_transport_bar_reflow)
        root.addWidget(self.transport_scroll, 0)
        # S2：字幕条控件多，窄窗口下会顶穿最小宽度 —— 放进横向滚动区，页面可缩到 ≤470px
        self.subtitle_scroll = QScrollArea(self)
        self.subtitle_scroll.setObjectName("SubtitleScroll")
        self.subtitle_scroll.setWidgetResizable(False)
        self.subtitle_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.subtitle_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.subtitle_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.subtitle_scroll.setFixedHeight(52)
        self.subtitle_scroll.setWidget(self._build_subtitle_bar())
        root.addWidget(self.subtitle_scroll, 0)

        self._install_shortcuts()
        self._install_quit_guard()
        self._bind_service()
        self._start_timer()
        # 构造期宽度不可信（布局还没跑），先按"一行"的最小高兜一次；
        # 真实值由首次 resize/show 和分隔条拖动后的回调补齐。
        self._sync_empty_state_heights()

    # ---- 尺寸变化：空状态的换行高度随宽度重算 -------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self._sync_empty_state_heights()
        self._refresh_narrow_layouts()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().showEvent(event)
        self._sync_empty_state_heights()
        self._refresh_narrow_layouts()

    def _refresh_narrow_layouts(self) -> None:
        """窄宽布局重算：时间码宽度 / 控制条折行 / 播放列表按钮分列。

        QSS 是在 ``MainWindow.__init__`` 末尾才 apply 的，构造期算出来的
        ``fontMetrics`` 与 ``minimumSizeHint`` 都还是"没有样式"的值，所以这里
        （以及每次 resize/show）都重算一次；三个方法都幂等。
        """
        self._sync_time_label_width()
        self.transport_bar.refresh_layout()
        self.playlist_button_row.reflow()

    # ---- 子区块 ---------------------------------------------------------
    def _build_video_area(self) -> QWidget:
        frame = QFrame(self)
        frame.setObjectName("PanelPlaceholder")
        #: 视频容器（悬浮控制条的宿主；也是"双击视频画面"的事件接收者）
        self.video_container = frame
        # ★ 缺陷 4（窗口最小高度）：视频区必须能被压小。240px 的硬最小值会把
        #   整窗最小高度顶到 1080p@150% 的工作区之外（实测 1084 > 1019），
        #   导致窗口放不下、下载中心页签被挤成几行。默认窗口 1320×820 下视频区
        #   仍会拿到全部剩余空间，这里只限制"最小"。
        frame.setMinimumHeight(170)
        frame.setMinimumWidth(180)
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)

        self.video_widget = VideoWidget(frame)
        self.video_widget.setMinimumHeight(140)
        layout.addWidget(self.video_widget, 1)

        self.video_empty_state = EmptyState(
            "尚未打开视频",
            "点「打开视频…」或双击播放列表条目。",
            "",
            glyph="▶",
            parent=frame,
        )
        # ★ 1.6.0 修（实测）：这里原来是 ``allow_shrink()`` + ``setMaximumHeight(96)``。
        #   前者把四个标签的宽度策略设成 ``Ignored``，而 EmptyState 内部布局是
        #   ``AlignCenter``（项按 sizeHint 摆放）—— 实测 1320/1040/1600 三档
        #   **标签宽度全部是 0**，整段文字不可见，比它要治的"长文案顶宽"更糟；
        #   后者把上限压在 96，而布局最小高是 107 —— 上限比下限还小，
        #   控件天然不可能不裁切（和下载中心那条同源）。
        #   现在按下载页的既有做法：只放开最小宽，高度由 ``fit_wrapped_heights()``
        #   按实测换行需求量回填（见 ``_sync_empty_state_heights``）。
        self._configure_empty_state(self.video_empty_state)
        #: 空状态"该不该显示"（没有画面 = True）。**是否真的可见**还要看视频区
        #: 够不够高 —— 见 ``_sync_video_empty_visibility``：900×620（真机 150% DPI）
        #: 下视频区只有 230px，而空状态要 140px + 画面最小高 140px = 280px，
        #: 硬塞进去就是末行文字被切（实测溢出 28 逻辑 px）。宁可收起这块纯引导
        #: 占位（只留黑底），也不许把文字压到裁切。
        self._video_empty_wanted = True
        layout.addWidget(self.video_empty_state, 0)

        # --- 悬浮控制条覆盖层（真全屏时才装载控制条）----------------------
        # 只能是视频容器的子控件：独立顶层窗口会抢焦点，导致 mpv 失焦后
        # 键盘快捷键失效（且 Windows 上还会闪一下独立窗口）。
        self.control_overlay = ControlOverlay(frame)
        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.setInterval(OVERLAY_HIDE_MS)
        self._auto_hide_timer.timeout.connect(self._hide_overlay_controls)

        # 鼠标移动唤出控制条、双击切换全屏（不吃事件，其它交互照旧）
        for target in (frame, self.video_widget):
            target.setMouseTracking(True)
            target.installEventFilter(self)  # 悬停唤醒 / 尺寸变化
        # 双击手势**只装在视频容器上**：视频控件忽略事件时 Qt 会把事件转发给父控件，
        # 装在两层会各触发一次（双击 → 连切两次 → 看起来"没反应"）。
        frame.installEventFilter(self._gesture_filter)
        self.control_overlay.setMouseTracking(True)
        self.control_overlay.installEventFilter(self)
        return frame

    def _build_side_panel(self) -> QWidget:
        panel = QFrame(self)
        panel.setObjectName("ContentPanel")
        panel.setMinimumWidth(150)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)

        title_row = QHBoxLayout()
        title = QLabel("播放列表", panel)
        title.setObjectName("SectionTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.btn_mode = QPushButton("顺序", panel)
        self.btn_mode.setToolTip("切换播放模式：顺序 → 单曲循环 → 随机")
        self.btn_mode.setFixedWidth(64)
        self.btn_mode.clicked.connect(self.cycle_play_mode)
        title_row.addWidget(self.btn_mode)
        layout.addLayout(title_row)

        self.playlist_list = QListWidget(panel)
        self.playlist_list.setObjectName("PlaylistView")
        # ★ 两个列表的"最小高"按 2 行钉住（QListWidget 默认的 minimumSizeHint 是
        # 4~5 行 ≈ 90px）。不钉的话，播放列表面板在 1040×660（310px 高）里
        # 总最小高 344px > 面板实际 310px，Qt 只能压空状态；空状态有硬最小高，
        # 于是被钳回真实高度、**压在下面那排按钮上**（实测空状态 110..217、
        # 按钮行 187，重叠 30px）。钉成 40 后总最小高 294 ≤ 310，冲突消失。
        self.playlist_list.setMinimumHeight(PLAYLIST_LIST_MIN_HEIGHT)
        self.playlist_list.itemDoubleClicked.connect(self._on_playlist_activated)
        layout.addWidget(self.playlist_list, 1)

        self.playlist_empty_state = EmptyState("列表为空", "用下方按钮加入。", "", glyph="≡", parent=panel)
        #: 占位"该不该显示"（列表为空 = True）；是否真的可见还要看面板够不够高
        self._playlist_empty_wanted = True
        self._playlist_empty_timer = QTimer(self)
        self._playlist_empty_timer.setSingleShot(True)
        self._playlist_empty_timer.setInterval(0)
        self._playlist_empty_timer.timeout.connect(self._sync_playlist_empty_visibility)
        # 与视频区同源：不再 ``allow_shrink()``（标签宽度会变成 0）+ 不再把
        # 上限钉在 80（布局最小高 107）。只放开最小宽，高度实测回填。
        self._configure_empty_state(self.playlist_empty_state)
        layout.addWidget(self.playlist_empty_state, 0)

        # ★ 1.6.0 真机 150% DPI 实测（缺陷 B）：这五个按钮原来是
        # ``QHBoxLayout`` + ``setMinimumWidth(26)`` + ``setMaximumWidth(52)``，
        # 而面板常态只有 169~235px、五个按钮自然宽总和 361px —— 布局把它们一路压到
        # 26~45px，文字只剩「文 / 目 / ≡ / | / |」（残字）。
        # 现在交给 ``_PlaylistButtonRow``：一行放得下用完整文字，放不下退成图标 +
        # tooltip，并按可用宽自动分列（面板最小宽仍只有一个按钮，不会被顶大）。
        self.playlist_button_row = _PlaylistButtonRow(panel)
        for text, icon, tip, slot in (
            ("＋文件", "＋", "加入文件", self.add_files_dialog),
            ("＋目录", "⊞", "把目录内媒体加入列表", self.add_folder_dialog),
            ("－", "－", "移除选中项", self.remove_selected),
            ("↑", "↑", "上移", lambda: self._move(-1)),
            ("↓", "↓", "下移", lambda: self._move(1)),
        ):
            button = QPushButton(text, panel)
            button.clicked.connect(slot)
            self.playlist_button_row.add_entry(button, text, icon, tip)
        layout.addWidget(self.playlist_button_row, 0)

        recent_title = QLabel("最近播放", panel)
        recent_title.setObjectName("SectionTitle")
        layout.addWidget(recent_title)

        self.recent_list = QListWidget(panel)
        self.recent_list.setObjectName("RecentView")
        self.recent_list.setMaximumHeight(120)
        self.recent_list.setMinimumHeight(PLAYLIST_LIST_MIN_HEIGHT)
        # ★ 1.6.0 修（缺陷：列表底部那条 1px 深色线）：这里是**文件名列表**，
        # 条目本来就用 ``ElideRight`` 显示（QAbstractItemView 的默认），
        # 横向滚到「…」之外没有任何意义 —— 它的横向滚动条纯粹是那条 artifact。
        # 关掉；文字仍按省略号显示完整可见性由 tooltip/双击打开保证。
        self.recent_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.recent_list.itemDoubleClicked.connect(self._on_recent_activated)
        layout.addWidget(self.recent_list, 0)
        return panel

    # ---- 空状态：宽度放开、高度按实测回填（与下载中心同一套做法）------------
    @staticmethod
    def _configure_empty_state(state: EmptyState) -> None:
        """只放开**最小宽**，不碰宽度策略；高度交给 :meth:`_sync_empty_state_heights`。

        为什么不用 ``EmptyState.allow_shrink()``：它把标签的宽度策略设成
        ``Ignored``，而 EmptyState 内部布局是 ``AlignCenter``（项按 ``sizeHint``
        摆放）—— 实测标签宽度直接变成 **0**，文字整段不可见。下载中心已弃用它，
        本页两个空状态同步过来（同一处根因，见 ``downloader_page.py`` 的同款注释）。
        """
        state.setMinimumWidth(0)
        for label in (
            state.glyph_label,
            state.title_label,
            state.description_label,
            state.hint_label,
        ):
            label.setMinimumWidth(0)
        state.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )

    @staticmethod
    def _empty_state_width(state: EmptyState) -> int:
        """空状态**将要**占的宽（父容器宽 - 父布局边距），与它当前几何无关。"""
        parent = state.parentWidget()
        if parent is None:
            return state.width()
        layout = parent.layout()
        if layout is None:
            return state.width()
        margins = layout.contentsMargins()
        return max(0, parent.width() - margins.left() - margins.right())

    def _sync_empty_state_heights(self) -> None:
        """空状态最小高 = 它按当前宽度**真正**需要的高度（说明文字会换行）。

        ``QLabel(wordWrap=True)`` 的 ``minimumSizeHint().height()`` 只按一行报，
        而 EmptyState 的布局是 ``AlignCenter``（不吃 ``heightForWidth``）——
        不把换行后的实际高度钉成最小高，窄栏里末行会被截掉。
        """
        for state in (
            getattr(self, "video_empty_state", None),
            getattr(self, "playlist_empty_state", None),
        ):
            if state is None:
                continue
            # ★ 宽度**算出来**再问，不读控件当前几何：隐藏态 / 布局中间态下
            # ``label.width()`` 停在早期窄值（实测 900 档 148，真实 462），
            # 按它量换行会得到"需要两行" → 最小高 107 涨到 122 → 把自己判成"装不下"
            # → 藏起来 → 宽度更不更新（自激，永远回不去）。
            # ``EmptyState.minimum_height_for()`` 只问"给你这么宽你要多高"，幂等。
            width = self._empty_state_width(state)
            if width <= 0:
                continue
            need = state.minimum_height_for(width)
            if state.isVisible():
                # 可见时才回填标签自身的最小高（AlignCenter 不吃 heightForWidth，
                # 不钉的话窄栏里末行会被截掉）。
                state.fit_wrapped_heights()
            if state.minimumHeight() != need:
                state.setMinimumHeight(need)
                # ★ 实测（1040×660 / 900×620）：``setMinimumHeight`` 是在**父布局已经
                # 摆完**之后生效的 —— 父布局仍按旧（更矮）的高度排下一个控件，而
                # 控件被 ``minimumHeight`` 钳回真实高度 → 空状态压到按钮行上
                # （实测空状态 110..217、按钮行 187，重叠 30px）。
                # 这里显式把父布局重跑一遍，让兄弟控件按新的最小高重新分配。
                parent = state.parentWidget()
                parent_layout = parent.layout() if parent is not None else None
                if parent_layout is not None:
                    parent_layout.invalidate()
                    parent_layout.activate()
        # 显隐判断**延后一拍**：``resizeEvent`` 里兄弟控件还是旧几何，当场 setVisible
        # 会让它带着上一次的位置显示出来（实测空状态停在 y=90、压住按钮行）。
        timer = getattr(self, "_playlist_empty_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._sync_playlist_empty_visibility()
        # 视频区同源：装不下就收起来（见该方法文档）
        self._sync_video_empty_visibility()

    def _sync_video_empty_visibility(self) -> None:
        """视频区装不下「尚未打开视频」占位时收起它，只留黑底。

        为什么是"收起"而不是"压缩"（1.6.0 真机 150% DPI，900×620 单栏）：
        实测视频区 **230px**，而空状态最小高 **140px**（glyph 40 + 标题 20
        + 说明两行 26 + 间距/边距）且 ``y=118`` —— ``118 + 140 = 258 > 230``，
        溢出 **28px**，用户看到的就是「点「打开视频…」或双击播放列表条目。」
        最后一行只露上半截。

        压缩这条路走不通：字号不许改、文字不许截断，而行数与宽度绑定 ——
        在 230px 里无论如何塞不下"完整的一行标题 + 两行说明 + 图标"。
        所以按本页既有做法（``_sync_playlist_empty_visibility`` 同款）：
        装不下就收起。空状态是**纯引导文案，不承载任何功能** ——
        「打开视频…」在控制条上始终可用（``btn_open``），播放列表侧栏也有自己的引导，
        用户并不会失去任何入口。

        判据用"视频画面最小高 + 空状态最小高"：两者都要在视频容器里各占一份，
        给不下就说明这一档窗口只能二选一 —— 画面优先（黑底也仍然是画布）。
        """
        state = getattr(self, "video_empty_state", None)
        holder = getattr(self, "video_container", None)
        if state is None or holder is None:
            return
        if getattr(self, "_fs_snapshot", None) is not None:
            # 全屏由 ``enter_fullscreen`` 自己管显隐（视频要铺满 90% 以上）。
            # 这里必须让位：否则一进全屏就被这套"够高就显示"的逻辑把占位翻回来，
            # 107px 直接吃掉画面（实测 800×800 屏画面只剩 85.4%，门槛是 90%）。
            state.setVisible(False)
            return
        if not getattr(self, "_video_empty_wanted", True):
            state.setVisible(False)
            return
        available = holder.height()
        if available <= 0:
            # 还没参与布局（构造期 / 隐藏页签）：先按"该显示"处理，等真实几何再判
            return
        need = state.minimumHeight() + self.video_widget.minimumHeight()
        state.setVisible(available >= need)

    def _sync_playlist_empty_visibility(self) -> None:
        """面板装不下「列表为空」占位时收起它（纯引导文案，不承载任何功能）。

        实测 900×620（= 应用允许的最小窗口）：播放列表面板只有 248px，而"标题行 27
        + 两个列表（各 40 最小）+ 空状态 107（硬最小高）+ 按钮行 23 + 最近播放标题 20
        + 间距 36 + 边距 20 = 313px" —— 差 65px。Qt 只能压空状态，空状态又被
        ``minimumHeight`` 钳回真实高度，于是**压在按钮行上**（重叠 65px）。
        与其让两块控件叠在一起，不如把这块纯装饰的占位收起来。

        判据用"**假如它可见**时的总最小高"，与它当前是否可见无关 ——
        否则会自激振荡（藏着时算得下、显示时又算不下）。
        """
        state = getattr(self, "playlist_empty_state", None)
        panel = getattr(self, "playlist_panel", None)
        if state is None or panel is None:
            return
        if not getattr(self, "_playlist_empty_wanted", True):
            state.setVisible(False)
            return
        layout = panel.layout()
        if layout is None:
            state.setVisible(True)
            return
        layout.invalidate()
        needed = layout.minimumSize().height()
        if not state.isVisible():
            needed += state.minimumHeight() + layout.spacing()
        state.setVisible(panel.height() >= needed)

    def _build_transport_bar(self) -> QWidget:
        bar = _TransportBar(self)

        self.btn_open = QPushButton("打开", bar)
        self.btn_open.setToolTip("打开本地视频（Ctrl+O）")
        self.btn_open.setMinimumWidth(36)
        self.btn_open.clicked.connect(self.open_file_dialog)

        self.btn_prev = QPushButton("⏮", bar)
        self.btn_prev.setToolTip("上一个")
        self.btn_prev.setMinimumWidth(26)
        self.btn_prev.clicked.connect(self.play_previous)

        self.btn_play = QPushButton("▶", bar)
        self.btn_play.setToolTip("播放 / 暂停（空格）")
        self.btn_play.setMinimumWidth(26)
        self.btn_play.clicked.connect(self.toggle_play)

        self.btn_next = QPushButton("⏭", bar)
        self.btn_next.setToolTip("下一个")
        self.btn_next.setMinimumWidth(26)
        self.btn_next.clicked.connect(self.play_next)

        self.btn_stop = QPushButton("■", bar)
        self.btn_stop.setToolTip("停止")
        self.btn_stop.setMinimumWidth(26)
        self.btn_stop.clicked.connect(self.stop_playback)

        self.position_slider = QSlider(Qt.Orientation.Horizontal, bar)
        self.position_slider.setRange(0, 1000)
        self.position_slider.setMinimumWidth(32)
        self.position_slider.setToolTip("进度（拖动跳转）")
        self.position_slider.sliderPressed.connect(self._on_slider_pressed)
        self.position_slider.sliderReleased.connect(self._on_slider_released)
        self.position_slider.sliderMoved.connect(self._on_slider_moved)

        self.time_label = QLabel(TIME_TEXT_TEMPLATE, bar)
        self.time_label.setObjectName("PlaceholderHint")
        # 52 写死不够：''00:00 / 00:00'' 在 150% DPI 实测要 ~104px，被压到 52 就会
        # 显示成 ''00:00 / 00:0''。宽度按 fontMetrics 现算（QSS 生效后再算一次）。
        self.time_label.setMinimumWidth(52)

        self.speed_combo = QComboBox(bar)
        for value in SPEED_CHOICES:
            self.speed_combo.addItem(f"{value:g}x", value)
        self.speed_combo.setCurrentIndex(SPEED_CHOICES.index(1.0))
        self.speed_combo.setMinimumWidth(48)
        self.speed_combo.setMaximumWidth(80)
        self.speed_combo.setToolTip("倍速（[ / ]）")
        self.speed_combo.currentIndexChanged.connect(self._on_speed_changed)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal, bar)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(100)
        self.volume_slider.setMinimumWidth(28)
        self.volume_slider.setMaximumWidth(80)
        self.volume_slider.setToolTip("音量（↑ / ↓）")
        self.volume_slider.valueChanged.connect(self._on_volume_changed)

        self.btn_mute = QPushButton("🔊", bar)
        self.btn_mute.setToolTip("静音（M）")
        self.btn_mute.setMinimumWidth(26)
        self.btn_mute.clicked.connect(self.toggle_mute)

        self.btn_fullscreen = QPushButton("⛶", bar)
        self.btn_fullscreen.setToolTip("全屏（F，Esc 退出）")
        self.btn_fullscreen.setMinimumWidth(26)
        self.btn_fullscreen.clicked.connect(self.toggle_fullscreen)

        # 主行放"必须始终完整可见"的控件（播放/暂停、进度、时间码），
        # 次行放可折叠项（倍速 / 音量 / 静音 / 全屏）。
        bar.set_rows(
            [
                self.btn_open,
                self.btn_prev,
                self.btn_play,
                self.btn_next,
                self.btn_stop,
                self.position_slider,
                self.time_label,
            ],
            [
                self.speed_combo,
                self.volume_slider,
                self.btn_mute,
                self.btn_fullscreen,
            ],
            stretch=self.position_slider,
        )
        self._sync_time_label_width()
        return bar

    def _sync_time_label_width(self) -> None:
        """时间码最小宽 = 模板串（或当前串）的实测宽 + 4px 余量。"""
        metrics = self.time_label.fontMetrics()
        need = max(
            metrics.horizontalAdvance(TIME_TEXT_TEMPLATE),
            metrics.horizontalAdvance(self.time_label.text()),
        ) + 4
        if self.time_label.minimumWidth() != need:
            self.time_label.setMinimumWidth(need)

    def _set_time_label_text(self, text: str) -> None:
        """写时间码并保证宽度够显示它（长片切到 ``h:mm:ss`` 时会变宽）。"""
        self.time_label.setText(text)
        self._sync_time_label_width()

    def _on_transport_bar_reflow(self, wrapped: bool) -> None:
        """控制条折行后给滚动区换高度（不然第二行被裁掉）。"""
        height = (
            _TransportBar.WRAPPED_HEIGHT if wrapped else _TransportBar.SINGLE_HEIGHT
        )
        if self.transport_scroll.height() != height:
            self.transport_scroll.setFixedHeight(height)

    def _build_subtitle_bar(self) -> QWidget:
        bar = QFrame(self)
        bar.setObjectName("ContentPanel")
        bar.setFixedHeight(44)

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(6)

        self.btn_subtitle = QPushButton("字幕", bar)
        self.btn_subtitle.setToolTip("循环切换字幕轨（无 → 轨1 → … → 关闭）")
        self.btn_subtitle.clicked.connect(self.cycle_subtitle)
        layout.addWidget(self.btn_subtitle)

        self.btn_subtitle_load = QPushButton("加载字幕", bar)
        self.btn_subtitle_load.setToolTip("手动选择 .srt/.ass/.vtt")
        self.btn_subtitle_load.clicked.connect(self.load_subtitle_dialog)
        layout.addWidget(self.btn_subtitle_load)

        self.btn_subtitle_edit = QPushButton("编辑字幕", bar)
        self.btn_subtitle_edit.setToolTip("编辑当前外挂 SRT 的文本与时间轴，保存后立即生效")
        self.btn_subtitle_edit.clicked.connect(self.edit_subtitle_dialog)
        layout.addWidget(self.btn_subtitle_edit)

        self.btn_translate_quick = QPushButton("翻译", bar)
        self.btn_translate_quick.setObjectName("btn_translate_quick")
        self.btn_translate_quick.setToolTip(
            "一键后台翻译当前字幕（不弹框）：进度显示在右侧状态里，点击状态可取消。\n"
            "翻译方式按 设置 → AI 字幕 → 翻译方式 决定：高精度（文本）走上下文+术语+校验，\n"
            "语音级（whisper）直接对音频做翻译。"
        )
        self.btn_translate_quick.clicked.connect(self.translate_now)
        layout.addWidget(self.btn_translate_quick)

        self.btn_translate = QPushButton("翻译…", bar)
        self.btn_translate.setToolTip("打开字幕翻译面板：上下文窗口 / 术语词典 / 校验 / 双语 / 导出")
        self.btn_translate.clicked.connect(self.open_translation_panel)
        layout.addWidget(self.btn_translate)

        for text, tip, slot in (
            ("-0.1s", "字幕延后 0.1s", lambda: self.adjust_subtitle_delay(-0.1)),
            ("+0.1s", "字幕提前 0.1s", lambda: self.adjust_subtitle_delay(0.1)),
            ("A-", "字幕字号减小", lambda: self.adjust_subtitle_scale(-0.1)),
            ("A+", "字幕字号增大", lambda: self.adjust_subtitle_scale(0.1)),
        ):
            button = QPushButton(text, bar)
            button.setToolTip(tip)
            button.setMinimumWidth(36)
            button.clicked.connect(slot)
            layout.addWidget(button)

        self.subtitle_label = _ClickableLabel("无字幕", bar)
        self.subtitle_label.setObjectName("PlaceholderHint")
        # 翻译期间这里是「翻译中 x/y」+ 取消入口（K56/K57 教训：进度与取消必须可见）
        self.subtitle_label.setToolTip("字幕状态；翻译进行中时点击可取消或打开详细面板")
        self.subtitle_label.clicked.connect(self._open_translate_menu)
        layout.addWidget(self.subtitle_label)

        layout.addStretch(1)

        self.ai_bar = QProgressBar(bar)
        self.ai_bar.setRange(0, 100)
        self.ai_bar.setValue(0)
        self.ai_bar.setFixedWidth(120)
        self.ai_bar.setTextVisible(False)
        self.ai_bar.setVisible(False)
        layout.addWidget(self.ai_bar)

        self.btn_ai_generate = QPushButton("AI 生成", bar)
        self.btn_ai_generate.setToolTip("用本地 whisper 模型生成中文字幕")
        self.btn_ai_generate.clicked.connect(lambda: self.generate_ai_subtitles(task="transcribe"))
        layout.addWidget(self.btn_ai_generate)

        self.btn_ai_translate = QPushButton("AI 翻译", bar)
        self.btn_ai_translate.setToolTip(
            "已合并进左侧「翻译」一键入口（按 设置→AI 字幕→翻译方式 路由：\n"
            "· 高精度翻译：走上下文+术语+校验（需已有 SRT）\n"
            "· 语音级翻译：whisper 内置，质量有限）"
        )
        self.btn_ai_translate.clicked.connect(lambda: self.generate_ai_subtitles(task="translate"))
        layout.addWidget(self.btn_ai_translate)
        # 1.3.0：whisper 语音级翻译**合并进「翻译」一键入口**（按钮对象保留，
        # 因为旧测试/外部脚本仍通过它检查"字幕任务是否在跑"，也方便回滚），
        # 但不再单独占位 —— 界面上只留一个"翻译"，避免两个入口给出不同结果。
        self.btn_ai_translate.setVisible(False)

        # 「OCR 字幕」：从**画面**里识别硬字幕（烧进视频的字）。
        # 和「AI 生成」是两条不同的路：whisper 听音轨，读不到画面上的字。
        self.btn_ocr_subtitles = QPushButton("OCR 字幕", bar)
        self.btn_ocr_subtitles.setToolTip(
            "从画面里识别硬字幕（烧进视频的字），生成 SRT。\n"
            "需要可选的 videocr 组件（解压约 1.26 GB），放在程序目录的 videocr\\ 下。\n"
            "与「AI 生成」的区别：AI 生成听音轨，读不到画面里的字。"
        )
        self.btn_ocr_subtitles.clicked.connect(self.generate_hard_subtitles)
        layout.addWidget(self.btn_ocr_subtitles)

        # 紧凑约束：这些按钮的最小宽度直接决定播放页能否在窄窗口里被压缩，
        # 否则工作台分隔条会被顶死（见 KNOWN_ISSUES K7 同类问题）。
        self.btn_subtitle.setMinimumWidth(52)
        self.btn_subtitle_load.setMinimumWidth(76)
        self.btn_subtitle_edit.setMinimumWidth(76)
        self.btn_translate_quick.setMinimumWidth(52)
        self.btn_translate.setMinimumWidth(64)
        self.btn_ai_generate.setMinimumWidth(62)
        self.btn_ai_translate.setMinimumWidth(62)
        self.btn_ocr_subtitles.setMinimumWidth(68)
        self.subtitle_label.setMinimumWidth(40)
        return bar

    # ---- 服务绑定 -------------------------------------------------------
    def _bind_service(self) -> None:
        enabled = self.player is not None
        for widget in (
            self.btn_open, self.btn_open_header, self.btn_prev, self.btn_play, self.btn_next,
            self.btn_stop, self.position_slider, self.speed_combo, self.volume_slider,
            self.btn_mute, self.btn_fullscreen, self.btn_mode,
        ):
            widget.setEnabled(enabled)
        if not enabled:
            return
        assert self.player is not None
        self.player.on_state_changed = self._on_state_snapshot
        self.player.on_position = self._on_position
        self.player.on_eof = self._on_eof
        self.player.on_opened = self._on_opened
        self._refresh_playlist_view()
        self._refresh_recent_view()
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(self.player.volume)
        self.volume_slider.blockSignals(False)
        self._refresh_subtitle_label()

    def _start_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_INTERVAL_MS)
        self._timer.timeout.connect(self._on_tick)
        if self.player is not None:
            self._timer.start()

    # ---- 轮询 -----------------------------------------------------------
    def _on_tick(self) -> None:
        if self.player is None:
            return
        try:
            snapshot = self.player.tick()
        except Exception:  # noqa: BLE001 - 轮询异常不能让界面崩
            self._logger.exception("播放轮询失败")
            return

        self._set_time_label_text(f"{format_time(snapshot.position)} / {format_time(snapshot.duration)}")
        self.btn_play.setText("⏸" if snapshot.paused else "▶")
        if snapshot.duration > 0:
            self._duration_for_slider = snapshot.duration
            if not self.position_slider.isSliderDown():
                self._suppress_slider = True
                self.position_slider.setValue(int(snapshot.position / snapshot.duration * 1000))
                self._suppress_slider = False
        if snapshot.path and getattr(self, "_video_empty_wanted", True):
            # 用"该不该显示"的意愿位判断，而不是 ``isVisible()``：空间不足时
            # 空状态本来就已经被收起（见 ``_sync_video_empty_visibility``），
            # 按 isVisible 判会让"画面已就绪"这条状态永远置不上。
            self._video_empty_wanted = False
            self.video_empty_state.setVisible(False)
            self.video_widget.show_video_ready(True)

    # ---- 服务回调 -------------------------------------------------------
    def _on_state_snapshot(self, snapshot: Any) -> None:
        self.btn_play.setText("⏸" if getattr(snapshot, "paused", False) else "▶")

    def _on_position(self, position: float, duration: float) -> None:
        self._set_time_label_text(f"{format_time(position)} / {format_time(duration)}")

    def _on_eof(self) -> None:
        self.play_next()

    def _on_opened(self, path: str) -> None:
        self._video_empty_wanted = False
        self.video_empty_state.setVisible(False)
        self.video_widget.show_video_ready(True)
        self.header.set_subtitle(f"正在播放：{Path(path).name}")
        self._refresh_subtitle_label()

    # ---- 播放操作 -------------------------------------------------------
    def open_file_dialog(self) -> None:
        if self.player is None:
            self._notify("播放内核未初始化")
            return
        path, _filter = QFileDialog.getOpenFileName(self, "打开视频", "", MEDIA_FILTER)
        if path:
            self.open_path(path)

    def open_path(self, path: str, *, add_to_playlist: bool = True) -> bool:
        if self.player is None:
            return False
        if not self._ensure_engine():
            return False
        if add_to_playlist and self.player.playlist is not None:
            self.player.playlist.add(path, select=True)
            self._refresh_playlist_view()
        ok = self.player.open(path)
        if ok:
            self._refresh_recent_view()
        return ok

    def _ensure_engine(self) -> bool:
        """首次播放前初始化 libmpv（把 QWidget 的 winId 交给 mpv ``wid``）。

        延迟到这里做：构造页面时不需要 DLL/显示环境，
        无 libmpv 时给出可读中文错误而不是让整个窗口起不来。
        """
        if self.player is None:
            return False
        if self.player.engine is not None:
            return True
        try:
            self.player.initialize(self.video_widget.window_handle())
            return True
        except Exception as exc:  # noqa: BLE001
            self._logger.exception("libmpv 初始化失败")
            self._notify(f"播放内核不可用：{exc}")
            return False

    def toggle_play(self) -> None:
        if self.player is not None:
            self.player.toggle_pause()

    def stop_playback(self) -> None:
        if self.player is not None:
            self.player.stop()

    def play_next(self) -> None:
        if self.player is None or self.player.playlist is None:
            return
        next_path = self.player.playlist.next_path()
        if next_path:
            self.player.open(next_path)
            self._refresh_playlist_view()

    def play_previous(self) -> None:
        if self.player is None or self.player.playlist is None:
            return
        previous = self.player.playlist.previous_path()
        if previous:
            self.player.open(previous)
            self._refresh_playlist_view()

    def cycle_play_mode(self) -> None:
        if self.player is None or self.player.playlist is None:
            return
        mode = self.player.playlist.cycle_mode()
        labels = {"sequential": "顺序", "repeat_one": "单曲", "shuffle": "随机"}
        self.btn_mode.setText(labels.get(mode, mode))

    def toggle_mute(self) -> None:
        if self.player is None:
            return
        muted = self.player.toggle_mute()
        self.btn_mute.setText("🔇" if muted else "🔊")

    # ---- 真全屏 ---------------------------------------------------------
    # 核心约束（否则会黑屏/打断播放）：**绝不 reparent 视频控件**。mpv 的 ``wid``
    # 在实例存活期间不可更改，控件一换父窗口 ``winId()`` 就变，mpv 会继续往旧句柄
    # 渲染。所以这里只改"可见性 + 布局 stretch + 窗口状态"。
    @property
    def is_fullscreen(self) -> bool:
        """当前是否处于本页管理的真全屏（以快照存在为准）。"""
        return self._fs_snapshot is not None

    def toggle_fullscreen(self) -> None:
        """F / ⛶ / 双击视频画面：在真全屏与工作台布局之间切换。"""
        if self.is_fullscreen:
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def enter_fullscreen(self) -> None:
        """进入真全屏：视频区铺满窗口所在那块屏，播放不中断。

        步骤：
        1. 拍快照（splitter 尺寸 / 各控件可见性 / 窗口状态与几何 / 页面边距）；
        2. 隐藏播放页非视频面板（标题栏、播放列表、最近播放、字幕条、空状态）；
        3. 让主窗口进入精简模式（导航 / 顶栏 / 状态栏 / 工作台标题 / 下载区）；
        4. 控制条搬进悬浮覆盖层（半透明 + raise_ + 2s 自动隐藏）；
        5. ``showFullScreen()``（Qt 用窗口当前所在屏幕，多显示器下正确）。
        """
        if self._fs_snapshot is not None:
            return
        window = self.window()

        margins = self._root_layout.contentsMargins()
        widgets = [
            self.header,
            self.playlist_panel,
            self.playlist_list,
            self.recent_list,
            self.subtitle_scroll,
            self.video_empty_state,
        ]
        splitters = [self.main_splitter]
        workbench_splitter = self._workbench_splitter()
        if workbench_splitter is not None:
            splitters.append(workbench_splitter)
        self._fs_snapshot = FullscreenSnapshot.capture(
            window=window,
            widgets=widgets,
            splitters=splitters,
            margins=(margins.left(), margins.top(), margins.right(), margins.bottom()),
            layout=self._root_layout,
        )

        for widget in widgets:
            widget.setVisible(False)
        # 边距清零：16/12 的页边距在 800×800 屏上就是 12% 的画面损失
        self._root_layout.setContentsMargins(0, 0, 0, 0)

        set_chrome_visible = getattr(window, "set_chrome_visible", None)
        if callable(set_chrome_visible):
            set_chrome_visible(False)

        self._move_transport_to_overlay()

        screen = screen_for_window(window)
        handle = window.windowHandle()
        if screen is not None and handle is not None:
            try:
                handle.setScreen(screen)  # 多显示器：全屏在窗口所在的那块屏
            except Exception:  # noqa: BLE001 - 屏幕切换失败不影响全屏本身
                self._logger.debug("切换窗口屏幕失败", exc_info=True)
        window.showFullScreen()

        self._install_activity_filter()
        self._show_overlay_controls()
        self._restore_focus()
        screen_name = screen.name() if screen is not None else "-"
        self._logger.info("进入真全屏（屏幕 %s）", screen_name)

    def exit_fullscreen(self) -> None:
        """退出真全屏并**精确还原**进入前的界面（含播放状态不受影响）。"""
        window = self.window()
        self._auto_hide_timer.stop()
        self.control_overlay.conceal()
        self._set_pointer_cursor(blank=False)

        snapshot = self._fs_snapshot
        self._fs_snapshot = None
        self._move_transport_back()
        self._uninstall_activity_filter()

        set_chrome_visible = getattr(window, "set_chrome_visible", None)
        if callable(set_chrome_visible):
            set_chrome_visible(True)
        if window.isFullScreen():
            window.showNormal()

        if snapshot is not None:
            snapshot.restore()
            # 布局可能在 showNormal 之后重算一次：下一轮事件循环再落一次尺寸
            QTimer.singleShot(0, snapshot.reapply_splitter_sizes)
        self._restore_focus()
        self._logger.info("退出真全屏")

    # ---- 全屏内部工具 ---------------------------------------------------
    def _workbench_splitter(self) -> QSplitter | None:
        """主窗口工作台的分栏（独立页面 / 非主窗口时为 None）。"""
        window = self.window()
        workbench = getattr(window, "workbench_page", None)
        splitter = getattr(workbench, "splitter", None)
        return splitter if isinstance(splitter, QSplitter) else None

    def _move_transport_to_overlay(self) -> None:
        """把控制条（连同它的滚动区）挂到悬浮覆盖层上。

        只重父 ``QScrollArea``（不是按钮本身）：滚动区仍持有自己的控件，
        不会出现"控件被两个父级争抢"的所有权问题。
        """
        if self._fs_transport_moved:
            return
        self.transport_scroll.setParent(self.control_overlay)
        self.control_overlay.adopt(self.transport_scroll)
        self._fs_transport_moved = True

    def _move_transport_back(self) -> None:
        """控制条回到页面根布局（索引 2：标题 → 分栏 → 控制条 → 字幕条）。"""
        if not self._fs_transport_moved:
            return
        self.control_overlay.release()
        self.transport_scroll.setParent(self)
        self._root_layout.insertWidget(2, self.transport_scroll, 0)
        self.transport_scroll.setFixedHeight(60)
        self.transport_scroll.show()
        self._fs_transport_moved = False

    def _show_overlay_controls(self) -> None:
        if self._fs_snapshot is None:
            return
        self.control_overlay.reveal()
        self._set_pointer_cursor(blank=False)
        self._auto_hide_timer.start()

    def _hide_overlay_controls(self) -> None:
        """鼠标静止 2s：隐藏控制条并把光标藏起来（真全屏的影院感）。"""
        if self._fs_snapshot is None:
            return
        self.control_overlay.conceal()
        self._set_pointer_cursor(blank=True)

    def _set_pointer_cursor(self, *, blank: bool) -> None:
        shape = Qt.CursorShape.BlankCursor if blank else Qt.CursorShape.ArrowCursor
        for widget in (self.video_container, self.video_widget):
            try:
                widget.setCursor(shape)
            except RuntimeError:  # pragma: no cover - 控件已销毁
                self._logger.debug("设置光标失败", exc_info=True)

    def _on_pointer_activity(self) -> None:
        """鼠标移动 / 任意按键：唤出控制条并重置 2s 计时。"""
        if self._fs_snapshot is None:
            return
        self._show_overlay_controls()

    def _install_activity_filter(self) -> None:
        """全屏期间接管 App 级事件：任意按键都能唤出控制条（不吞事件）。"""
        if self._app_filter_installed:
            return
        app = QApplication.instance()
        if app is None:
            return
        app.installEventFilter(self)
        self._app_filter_installed = True

    def _uninstall_activity_filter(self) -> None:
        if not self._app_filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._app_filter_installed = False

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802 (Qt 命名)
        """视频面上的鼠标活动/双击；全屏期间任意按键唤出控制条。

        注意：**永远返回 False**（不吃事件），否则会顶掉拖拽、右键菜单等交互。
        """
        try:
            event_type = event.type()
        except Exception:  # noqa: BLE001 - 非 QEvent 一律交回 Qt
            return super().eventFilter(watched, event)

        is_video = watched in (self.video_container, self.video_widget)
        if event_type == QEvent.Type.MouseMove and self._fs_snapshot is not None:
            if is_video or watched is self.control_overlay:
                self._on_pointer_activity()
        elif event_type == QEvent.Type.KeyPress and self._fs_snapshot is not None:
            self._on_pointer_activity()
        elif event_type == QEvent.Type.Resize and watched is self.video_container:
            if self.control_overlay.isVisible():
                self.control_overlay.place_over_parent()
            self._sync_empty_state_heights()
        elif event_type == QEvent.Type.Resize and watched is getattr(
            self, "playlist_panel", None
        ):
            self._sync_empty_state_heights()
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        if self._fs_snapshot is not None:
            self._on_pointer_activity()
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        """页面销毁前摘掉 App 级事件过滤器（避免悬空回调）。"""
        self._uninstall_activity_filter()
        super().closeEvent(event)

    def _restore_focus(self) -> None:
        try:
            from app.adapters.localspeedplayer.win_focus import force_focus_to_window

            force_focus_to_window(int(self.window().winId()))
        except Exception:  # noqa: BLE001
            self._logger.debug("抢焦点失败", exc_info=True)

    # ---- 进度条 ---------------------------------------------------------
    def _on_slider_pressed(self) -> None:
        self._suppress_slider = True

    def _on_slider_moved(self, value: int) -> None:
        if self._duration_for_slider > 0:
            seconds = self._duration_for_slider * value / 1000.0
            self._set_time_label_text(f"{format_time(seconds)} / {format_time(self._duration_for_slider)}")

    def _on_slider_released(self) -> None:
        self._suppress_slider = False
        if self.player is not None and self._duration_for_slider > 0:
            self.player.seek(self._duration_for_slider * self.position_slider.value() / 1000.0)

    def _on_speed_changed(self, index: int) -> None:
        if self.player is None:
            return
        value = self.speed_combo.itemData(index)
        self.player.set_speed(float(value if value is not None else 1.0))

    def _on_volume_changed(self, value: int) -> None:
        if self.player is not None:
            self.player.set_volume(int(value))

    # ---- 播放列表 -------------------------------------------------------
    def _refresh_playlist_view(self) -> None:
        self.playlist_list.clear()
        items: list[str] = []
        current = ""
        if self.player is not None and self.player.playlist is not None:
            items = self.player.playlist.items()
            current = self.player.playlist.current or ""
        for path in items:
            item = QListWidgetItem(Path(path).name)
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.playlist_list.addItem(item)
            if path == current:
                self.playlist_list.setCurrentItem(item)
        # 「列表为空」占位是否**该**显示：为空显示、有内容隐藏。
        # 真正落不落可见还要看面板高度够不够（见 _sync_playlist_empty_visibility）。
        self._playlist_empty_wanted = not items
        # 显示状态变了 → 它参与布局的最小高也要按当前宽度重算一次。
        self._sync_empty_state_heights()

    def _refresh_recent_view(self) -> None:
        self.recent_list.clear()
        if self.player is None or self.player.history is None:
            return
        for path in self.player.history.recent_files()[:20]:
            item = QListWidgetItem(Path(path).name)
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.recent_list.addItem(item)

    def add_files_dialog(self) -> None:
        if self.player is None or self.player.playlist is None:
            self._notify("播放列表服务未初始化")
            return
        paths, _filter = QFileDialog.getOpenFileNames(self, "加入播放列表", "", "所有文件 (*.*)")
        if paths:
            self.player.playlist.add_paths(paths)
            self._refresh_playlist_view()

    def add_folder_dialog(self) -> None:
        if self.player is None or self.player.playlist is None:
            self._notify("播放列表服务未初始化")
            return
        folder = QFileDialog.getExistingDirectory(self, "选择目录")
        if folder:
            added = self.player.playlist.add_folder(folder)
            self._refresh_playlist_view()
            if added == 0:
                self._notify("该目录没有可加入的媒体文件")

    def remove_selected(self) -> None:
        if self.player is None or self.player.playlist is None:
            return
        row = self.playlist_list.currentRow()
        if row >= 0:
            self.player.playlist.remove(row)
            self._refresh_playlist_view()

    def _move(self, direction: int) -> None:
        if self.player is None or self.player.playlist is None:
            return
        row = self.playlist_list.currentRow()
        if row < 0:
            return
        moved = self.player.playlist.move_up(row) if direction < 0 else self.player.playlist.move_down(row)
        self._refresh_playlist_view()
        if 0 <= moved < self.playlist_list.count():
            self.playlist_list.setCurrentRow(moved)

    def _on_playlist_activated(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if path and self.player is not None:
            if self.player.playlist is not None:
                self.player.playlist.set_current(str(path))
            self.player.open(str(path))

    def _on_recent_activated(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            self.open_path(str(path))

    # ---- 字幕 -----------------------------------------------------------
    def _refresh_subtitle_label(self) -> None:
        if self.player is None or self.player.subtitles is None:
            self.subtitle_label.setText("无字幕")
            return
        self.subtitle_label.setText(self.player.subtitles.status_text())

    def cycle_subtitle(self) -> None:
        if self.player is None or self.player.subtitles is None:
            self._notify("字幕服务未初始化")
            return
        self.player.subtitles.cycle(1)
        self._refresh_subtitle_label()

    def load_subtitle_dialog(self) -> None:
        if self.player is None or self.player.engine is None:
            self._notify("字幕服务未初始化")
            return
        path, _filter = QFileDialog.getOpenFileName(self, "选择字幕", "", "字幕 (*.srt *.ass *.ssa *.vtt *.sub)")
        if not path:
            return
        try:
            from app.adapters.localspeedplayer.subtitle import guess_language, prepare_for_mpv

            prepared = prepare_for_mpv(path)
            self.player.engine.add_subtitle(
                prepared, select=True, title=Path(prepared).stem, lang=guess_language(Path(path).name)
            )
            self._refresh_subtitle_label()
        except Exception as exc:  # noqa: BLE001
            self._notify(f"加载字幕失败：{exc}")

    def edit_subtitle_dialog(self) -> None:
        """打开字幕编辑窗口（P10）：改文本/时间轴 → 保存 → 重新加载生效。"""
        from app.ui.pages.player.subtitle_edit_dialog import SubtitleEditDialog

        current = self.player.subtitles.current() if (self.player and self.player.subtitles) else None
        target = current.filename if current is not None else ""
        if not target or not str(target).lower().endswith(".srt"):
            self._notify("当前没有可编辑的 SRT 字幕（只支持 .srt；.ass/.vtt 请先转换）")
            return

        dialog = SubtitleEditDialog(str(target), on_saved=self._reload_subtitle_after_edit, parent=self)
        dialog.show()

    def open_translation_panel(self) -> None:
        """打开字幕翻译面板（上下文窗口 + 术语词典 + 校验 + 双语 + 导出）。

        面板只做编排，翻译流水线在 :mod:`app.services.player.translation_service`
        （零 Qt）；这里负责把当前 SRT 交给它，并把结果重新挂回播放器。
        """
        if self._translation_panel is not None:
            self._translation_panel.show()
            self._translation_panel.raise_()
            return

        source = self._current_srt_path()
        panel = self._ensure_translation_panel(source)
        if panel is None:
            return
        if not source:
            self._notify("当前没有外挂 SRT 字幕：可以先加载字幕，或在面板里改完词表后翻译")
        panel.show()

    def _on_translation_panel_closed(self, *_args: Any) -> None:
        self._translation_panel = None

    def _current_srt_path(self) -> str:
        """当前选中的外挂字幕（只接受 .srt）。"""
        current = self.player.subtitles.current() if (self.player and self.player.subtitles) else None
        target = str(getattr(current, "filename", "") or "")
        return target if target.lower().endswith(".srt") else ""

    # ---- 一键后台翻译（不弹框）-----------------------------------------
    def translate_now(self) -> None:
        """一键翻译：**全程不弹任何对话框**，进度与取消就在字幕条上。

        路由（沿用 ``translate_mode``，不新增按钮）：
        ``voice`` → whisper 语音级翻译（``generate_ai_subtitles(task="translate")``）；
        ``text``  → 上下文文本翻译（本方法下面的后台任务）。

        护栏（这条最重要）：**绝不写用户的原始 SRT**。原文只被"读"，边译边挂
        全部落在同目录的副本 ``<stem>.<dst>.translating.srt`` 上，最终结果另写
        ``<stem>.<dst>.srt``；任何路径（失败/取消/中途崩溃）都不会动源文件。
        """
        if self.player is None or not self.player.path:
            self._notify("请先打开一个视频")
            return
        if self._translate_thread is not None and self._translate_thread.isRunning():
            self._notify("翻译任务正在进行中")
            return
        if self._ai_thread is not None and self._ai_thread.isRunning():
            self._notify("AI 字幕任务正在进行中，请等它结束再翻译")
            return
        # 语音级（whisper）翻译合并进本入口：仍然走原来的 whisper 分支
        if self._translate_mode() == "voice":
            self.generate_ai_subtitles(task="translate")
            return
        source = self._current_srt_path()
        if not source:
            self._notify("当前没有字幕：请先用「AI 生成」或「加载字幕」，再翻译")
            return
        self._start_translate_task(source)

    def _setting_str(self, key: str, default: str = "") -> str:
        """读设置里的字符串项（设置不可读时用默认值，绝不抛）。"""
        settings = getattr(self.player, "settings", None) if self.player is not None else None
        if settings is None:
            return default
        try:
            value = str(settings.get(key, default) or "").strip()
        except Exception:  # noqa: BLE001 - 设置读不出来不该让翻译按钮炸掉
            return default
        return value or default

    def _start_translate_task(self, source: str) -> None:
        """建服务 → 准备副本 → 起后台线程（失败就地恢复，不进"翻译中"状态）。"""
        dst = self._setting_str("translate_dst", "zh")
        src = self._setting_str("translate_src", "auto")
        quality = self._setting_str("translate_quality", "standard")
        try:
            from app.adapters.localspeedplayer.subtitle import read_subtitle_text
            from app.services.player.translation_service import (
                Glossary,
                TranslationOptions,
                TranslationService,
                TranslateUnavailable,
                build_srt,
                parse_srt,
                write_text_atomic,
            )
        except Exception as exc:  # noqa: BLE001
            self._notify(f"翻译服务不可用：{exc}")
            return

        glossary = None
        glossary_path = self._setting_str("glossary_path", "") or str(self._glossary_path or "")
        if glossary_path:
            try:
                table = Glossary()
                if table.load(glossary_path):
                    glossary = table
            except Exception:  # noqa: BLE001 - 词表坏了不该阻断翻译
                self._logger.exception("术语词典加载失败：%s", glossary_path)

        try:
            service = TranslationService.create(
                backend="auto",
                config=getattr(self.player, "settings", None),
                glossary=glossary,
                options=TranslationOptions.for_quality(quality),
                src=src,
                dst=dst,
            )
        except TranslateUnavailable as exc:
            # 文案直接用异常文本（服务层已经把"缺什么/怎么修"写清楚了）
            self._show_translate_error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            self._show_translate_error(f"翻译服务创建失败：{exc}")
            return

        # 源字幕只读：非 UTF-8（GBK 等）也要能读，所以用 read_subtitle_text 而不是
        # cues_from_srt_file（后者只认 UTF-8，遇到 GBK 会返回空列表）。
        try:
            text, _encoding = read_subtitle_text(source)
        except OSError as exc:
            self._notify(f"读取字幕失败：{exc}")
            return
        cues = parse_srt(text)
        if not cues:
            self._notify("当前字幕里没有可翻译的条目（.srt 解析为空）")
            return

        src_path = Path(source)
        self._translate_source = source
        self._translate_dst = dst
        self._translate_copy = str(src_path.with_name(f"{src_path.stem}.{dst}.translating.srt"))
        self._translate_final = str(src_path.with_name(f"{src_path.stem}.{dst}.srt"))
        self._translate_total = len(cues)
        self._translate_pending = None
        self._translate_last_flush = 0.0

        try:
            # 副本统一写成 UTF-8：prepare_for_mpv() 对非 UTF-8 会另存到缓存目录，
            # 那样 mpv 盯的是缓存文件而不是我们的副本，"原地刷新"就直接失效。
            write_text_atomic(self._translate_copy, build_srt(cues))
        except OSError as exc:
            self._notify(f"创建翻译副本失败：{exc}")
            return

        if not self._attach_translating_track():
            self._cleanup_translating_copy()
            return

        # 进入"翻译中"：按钮禁用 + 进度条 + 状态文字（K56/K57：必须看得见）
        self.btn_translate_quick.setEnabled(False)
        self.ai_bar.setVisible(True)
        self.ai_bar.setValue(0)
        self.subtitle_label.setText(f"翻译中 0/{self._translate_total}")

        thread = _TranslateThread(service, cues, src=src, dst=dst, parent=self)
        thread.progress.connect(self._on_translate_progress)
        thread.partial.connect(self._on_translate_partial)
        thread.done.connect(self._on_translate_done)
        thread.failed.connect(self._on_translate_failed)
        thread.cancelled.connect(self._on_translate_cancelled)
        thread.finished.connect(self._on_translate_thread_finished)
        self._translate_thread = thread
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 - 起线程失败也必须恢复界面
            self._logger.exception("启动翻译线程失败")
            self._finish_translate_ui()
            self._notify(f"启动翻译失败：{exc}")

    def _attach_translating_track(self) -> bool:
        """把"翻译中"副本挂成当前字幕轨：用户立刻能看到原文（时间轴没变）。"""
        engine = getattr(self.player, "engine", None) if self.player is not None else None
        if engine is None:
            self._notify("播放内核不可用，无法挂载翻译字幕")
            return False
        try:
            from app.adapters.localspeedplayer.subtitle import prepare_for_mpv

            engine.add_subtitle(
                prepare_for_mpv(self._translate_copy),
                select=True,
                title="翻译中",
                lang=self._translate_dst,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._logger.exception("挂载翻译副本失败")
            self._notify(f"挂载翻译副本失败：{exc}")
            return False

    def _reload_subtitles(self) -> bool:
        """让 mpv 原地重读当前字幕文件（``sub-reload``，E1/E2 已验证）。"""
        engine = getattr(self.player, "engine", None) if self.player is not None else None
        reloader = getattr(engine, "reload_subtitles", None)
        if not callable(reloader):
            self._logger.debug("播放引擎不支持 reload_subtitles，跳过重载")
            return False
        try:
            return bool(reloader())
        except Exception:  # noqa: BLE001 - 重载失败不该打断翻译
            self._logger.exception("字幕重载失败")
            return False

    def _subtitle_builder(self):
        """按设置返回 SRT 渲染函数：开了双语用 ``build_bilingual_srt``，否则只出译文。

        为什么放在这里而不是写死：一键翻译和"边译边挂"的中间快照必须用同一套渲染规则，
        否则会出现"中间态只有一行、最终产物两行"的跳变。
        """
        from app.services.player.translation_service import build_bilingual_srt, build_srt

        bilingual = True
        settings = getattr(self.player, "settings", None)
        if settings is not None:
            try:
                bilingual = bool(settings.get("translate_bilingual", True))
            except Exception:  # noqa: BLE001 - 读不到设置就按默认（双语）
                bilingual = True
        return build_bilingual_srt if bilingual else build_srt

    def _flush_translating_copy(self, *, force: bool = False) -> bool:
        """把最新快照写进副本并重载。节流 600ms；``force=True`` 用于收尾必刷。"""
        cues = self._translate_pending
        if not cues or not self._translate_copy:
            return False
        now = time.monotonic()
        if not force and (now - self._translate_last_flush) * 1000.0 < PARTIAL_FLUSH_MS:
            return False
        try:
            from app.services.player.translation_service import write_text_atomic

            # 原子写：先 .tmp 再 replace，mpv 永远读不到"写了一半"的文件
            write_text_atomic(self._translate_copy, self._subtitle_builder()(cues))
        except Exception:  # noqa: BLE001
            self._logger.exception("写入翻译副本失败：%s", self._translate_copy)
            return False
        self._translate_last_flush = now
        self._translate_pending = None
        self._reload_subtitles()
        return True

    def _cleanup_translating_copy(self) -> None:
        """删掉 ``.translating.srt`` 副本（尽力而为：被 mpv 占用时删不掉属正常）。"""
        if not self._translate_copy:
            return
        try:
            os.unlink(self._translate_copy)
        except OSError as exc:
            self._logger.debug("删除翻译副本失败（可能仍被播放器占用）：%s", exc)

    # ---- 翻译进度 / 终态 ------------------------------------------------
    def _on_translate_progress(self, done: int, total: int) -> None:
        if total > 0:
            self._translate_total = total
            self.ai_bar.setValue(int(max(0, min(100, round(done * 100.0 / total)))))
        self.subtitle_label.setText(f"翻译中 {done}/{total}")

    def _on_translate_partial(self, cues: object, done: int, total: int) -> None:
        """边译边挂：每个窗口一次快照 → 节流落盘 + ``sub-reload``。"""
        if isinstance(cues, (list, tuple)):
            self._translate_pending = list(cues)
        self.subtitle_label.setText(f"翻译中 {done}/{total}")
        self._flush_translating_copy()

    def _on_translate_done(self, result: object) -> None:
        """完成：写最终文件 + 挂新轨 + 重载一次 + 报告统计（含降级条数）。"""
        try:
            stats = getattr(result, "stats", None)
            translated = int(getattr(stats, "translated", 0) or 0)
            total = int(getattr(stats, "total", 0) or 0) or self._translate_total
            skipped = int(getattr(stats, "skipped", 0) or 0)
            backend = str(getattr(result, "backend", "") or "") or "?"
            attached = self._write_final_and_attach(result)
            if attached:
                # 挂上新轨之后才删副本：挂轨失败的极端情况下，屏幕上那条轨还得在
                self._cleanup_translating_copy()
            if total and translated == 0 and skipped >= total:
                # 源语言 == 目标语言（服务层直接跳过）：这不是"翻译完成 0 条"，
                # 说清楚比给一个 0/N 的正常文案诚实
                reason = (tuple(getattr(result, "warnings", ()) or ()) or ("",))[0]
                message = f"无需翻译（源语言与目标语言相同）{translated}/{total}"
                if reason:
                    message += f"：{reason}"
            else:
                message = f"翻译完成 {translated}/{total}（引擎:{backend}）"
                fallback = dict(getattr(stats, "fallback_used", {}) or {})
                if fallback:
                    detail = "、".join(f"{count} 条降级到 {name}" for name, count in fallback.items())
                    message += f"，其中 {detail}"
            self.subtitle_label.setText(message)
        except Exception as exc:  # noqa: BLE001 - 收尾出错也必须恢复按钮
            self._logger.exception("翻译收尾失败")
            self.subtitle_label.setText("翻译完成（保存结果时出错）")
            self._notify(f"翻译结果保存失败：{exc}")
        finally:
            self._finish_translate_ui()

    def _write_final_and_attach(self, result: object) -> bool:
        """写 ``<stem>.<dst>.srt`` 并把它挂成当前轨（**不碰源文件**）。"""
        from app.adapters.localspeedplayer.subtitle import prepare_for_mpv
        from app.services.player.translation_service import write_text_atomic

        to_srt = getattr(result, "to_srt", None)
        bilingual_srt = getattr(result, "bilingual_srt", None)
        # 双语开启且结果支持 → 出"原文在上、译文在下"的两行字幕；否则只出译文。
        if self._subtitle_builder().__name__ == "build_bilingual_srt" and callable(bilingual_srt):
            final_text = bilingual_srt(renumber=True)
        else:
            final_text = to_srt(renumber=True) if callable(to_srt) else ""
        if not final_text:
            raise ValueError("翻译结果为空，未写出任何文件")
        write_text_atomic(self._translate_final, final_text)
        # 副本也写成最终内容：即便下面"挂新轨"失败，屏幕上那条轨也已经是译文
        if self._translate_copy:
            write_text_atomic(self._translate_copy, final_text)
        engine = getattr(self.player, "engine", None) if self.player is not None else None
        attached = False
        if engine is not None:
            try:
                engine.add_subtitle(
                    prepare_for_mpv(self._translate_final),
                    select=True,
                    title=f"译文 {self._translate_dst}".strip(),
                    lang=self._translate_dst,
                )
                attached = True
            except Exception:  # noqa: BLE001 - 挂轨失败不影响文件已落盘
                self._logger.exception("挂载最终译文字幕失败")
        self._reload_subtitles()
        return attached

    def _on_translate_failed(self, message: str) -> None:
        try:
            self.subtitle_label.setText("翻译失败")
            self._notify(f"翻译失败：{message}")
        finally:
            self._finish_translate_ui()

    def _on_translate_cancelled(self, result: object) -> None:
        """取消**不算失败**：已译部分保留在当前这条副本轨上。"""
        try:
            translated_cues = getattr(result, "translated_cues", None)
            if callable(translated_cues):
                path_cues = list(translated_cues() or ())
                if path_cues:
                    self._translate_pending = path_cues
                    self._flush_translating_copy(force=True)  # 最后一次必刷
            stats = getattr(result, "stats", None)
            done = int(getattr(stats, "translated", 0) or 0)
            total = int(getattr(stats, "total", 0) or 0) or self._translate_total
            self.subtitle_label.setText(f"已取消，已译部分已保留（{done}/{total}）")
            self._notify("已取消，已译部分已保留")
        except Exception:  # noqa: BLE001
            self._logger.exception("取消翻译收尾失败")
        finally:
            self._finish_translate_ui()

    def _on_translate_thread_finished(self) -> None:
        """线程真正结束（信号队列走完）后再松引用，避免"Destroyed while running"。"""
        self._translate_thread = None

    def _finish_translate_ui(self) -> None:
        """成功/失败/取消**都必须**走到这里：按钮恢复、进度隐藏。"""
        self.btn_translate_quick.setEnabled(True)
        self.ai_bar.setValue(0)
        self.ai_bar.setVisible(False)
        self._translate_pending = None
        self._translate_thread = None

    def _request_translate_cancel(self) -> None:
        """协作式取消：置位后服务层在当前窗口结束处退出。"""
        thread = self._translate_thread
        if thread is None or not thread.isRunning():
            self._notify("当前没有正在进行的翻译")
            return
        thread.request_stop()
        self.subtitle_label.setText("正在取消翻译…（当前窗口译完即停）")

    def _open_translate_menu(self) -> None:
        """字幕状态标签的菜单：取消翻译 / 打开详细面板。

        翻译期间按要求**不弹框**，但取消必须够得着 —— 把状态文字本身做成菜单，
        既不额外占宽度，也不会遮住画面。
        """
        menu = QMenu(self)
        running = self._translate_thread is not None and self._translate_thread.isRunning()
        cancel_action = menu.addAction("取消翻译")
        cancel_action.setEnabled(running)
        cancel_action.triggered.connect(self._request_translate_cancel)
        detail_action = menu.addAction("打开详细面板")
        detail_action.triggered.connect(self.open_translation_panel)
        self._translate_menu = menu
        anchor = self.subtitle_label.mapToGlobal(self.subtitle_label.rect().bottomLeft())
        menu.popup(anchor)  # 非模态：不阻塞事件循环

    def _show_translate_error(self, message: str) -> None:
        """翻译不可用：只提示一次（非模态对话框 + 「去设置」），绝不假装在翻译。"""
        self._notify(message)
        self.subtitle_label.setText("翻译不可用")
        try:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("翻译不可用")
            box.setText(message)
            goto = box.addButton("去设置", QMessageBox.ButtonRole.ActionRole)
            box.addButton("知道了", QMessageBox.ButtonRole.RejectRole)
            box.setWindowModality(Qt.WindowModality.NonModal)

            def _on_clicked(button: object) -> None:
                if button is goto:
                    self._open_settings_page()

            box.buttonClicked.connect(_on_clicked)
            box.show()
            self._translate_error_box = box
        except Exception:  # noqa: BLE001 - 提示框失败也不能影响主流程
            self._logger.exception("显示翻译错误提示失败")

    def _open_settings_page(self) -> None:
        navigate = getattr(self.window(), "navigate", None)
        if callable(navigate):
            try:
                navigate("settings")
                return
            except Exception:  # noqa: BLE001
                self._logger.exception("跳转设置页失败")
        self._notify("请打开 设置 → AI 字幕 调整翻译配置")

    def _load_bilingual_subtitle(self, path: object) -> None:
        """把双语字幕（原文+译文两行）挂到播放器；``None`` = 取消，不动现在这条轨。"""
        if not path or self.player is None or self.player.engine is None:
            return
        try:
            from app.adapters.localspeedplayer.subtitle import prepare_for_mpv

            engine = self.player.engine
            engine.add_subtitle(prepare_for_mpv(str(path)), select=True, title="双语字幕", lang="")
            self._refresh_subtitle_label()
        except Exception:  # noqa: BLE001
            self._logger.exception("挂载双语字幕失败")

    def _reload_subtitle_after_edit(self, path) -> None:
        """保存后重新挂载：先撤旧轨再 add，等价于 mpv 的 sub-reload。"""
        if self.player is None or self.player.engine is None:
            return
        try:
            engine = self.player.engine
            for track in engine.get_subtitle_tracks():
                if str(track.get("filename") or "").lower() == str(path).lower():
                    engine.set_subtitle_track(None)
                    break
            from app.adapters.localspeedplayer.subtitle import prepare_for_mpv

            engine.add_subtitle(prepare_for_mpv(path), select=True, title="已编辑", lang="")
            self._refresh_subtitle_label()
        except Exception:  # noqa: BLE001
            self._logger.exception("重新加载字幕失败")

    def adjust_subtitle_delay(self, delta: float) -> None:
        if self.player is not None and self.player.subtitles is not None:
            value = self.player.subtitles.adjust_delay(delta)
            self.subtitle_label.setText(f"{self.player.subtitles.status_text()} · 延迟 {value:+.1f}s")

    def adjust_subtitle_scale(self, delta: float) -> None:
        if self.player is not None and self.player.subtitles is not None:
            scale = self.player.subtitles.set_scale(self.player.subtitles.get_scale() + delta)
            self.subtitle_label.setText(f"{self.player.subtitles.status_text()} · 字号 {scale:.1f}x")

    # ---- AI 字幕 --------------------------------------------------------
    def generate_ai_subtitles(self, *, task: str = "transcribe") -> None:
        """生成/翻译字幕（后台线程）。不可用时给出原因，绝不假装成功。

        两条路径（由 设置 → AI 字幕 → 翻译方式 决定，**不再只写不读**）：

        - ``task="translate"`` 且模式为 ``text``（高精度）：
          走 1.1.0 的上下文翻译服务（窗口 + 术语 + 校验），质量远好于语音级。
          **没有 SRT 时提示"先生成或加载字幕"，不自动串联转写**（方案 A）。
        - ``task="translate"`` 且模式为 ``voice``，或 ``task="transcribe"``：
          走 whisper 子进程（``--task translate`` / ``--task transcribe``）。
        """
        if self.player is None or not self.player.path:
            self._notify("请先打开一个视频")
            return
        if self._ai_thread is not None and self._ai_thread.isRunning():
            self._notify("字幕任务正在进行中")
            return
        if self._translate_thread is not None and self._translate_thread.isRunning():
            self._notify("翻译任务正在进行中")
            return

        if task == "translate" and self._translate_mode() == "text":
            if self._start_text_translation():
                return
            # 落到这里说明条件不满足，_start_text_translation 已给出具体提示
            return

        backend = SubprocessAsrBackend()
        env = backend.probe_fast()
        if not env.available:
            self._notify(env.reason())
            return

        language = "zh" if task == "transcribe" else "en"
        output = subtitle_output_path(self.player.path, language=language, kind="ai")
        model_size = "small" if "small" in env.available_sizes else env.available_sizes[0]

        self.ai_bar.setVisible(True)
        self.ai_bar.setValue(0)
        self.btn_ai_generate.setEnabled(False)
        self.btn_ai_translate.setEnabled(False)

        thread = _AiThread(backend, self.player.path, str(output), model_size, language, task, self)
        thread.progress.connect(self._on_ai_progress)
        thread.completed.connect(self._on_ai_completed)
        self._ai_thread = thread
        thread.start()

    def _translate_mode(self) -> str:
        """读设置里的翻译方式：``text``（高精度，需装模型）/ ``voice``（语音级）。

        以前这个设置**只写不读**（重启后总回到"语音级"），用户选了高精度也不生效。
        """
        try:
            stored = str(self.player.settings.get("translate_mode", "") or "").strip().lower()
        except Exception:  # noqa: BLE001 - 设置不可读时按语音级（保守）
            return "voice"
        if stored in ("text", "voice"):
            return stored
        # 未设置过：有文本模型就默认高精度，否则语音级
        try:
            from app.services.player.translate_backend import find_translate_models_dir

            return "text" if find_translate_models_dir() is not None else "voice"
        except Exception:  # noqa: BLE001
            return "voice"

    def _start_text_translation(self) -> bool:
        """高精度路径：走上下文翻译服务。返回是否真的启动了。

        方案 A：**没有 SRT 就提示先生成/加载，不自动串联转写**（避免一个按钮
        静默跑十几分钟、失败点更多）。
        """
        source = self._current_srt_path()
        if not source:
            self._notify("当前没有 SRT 字幕：请先用「AI 生成」或「加载字幕」，再翻译")
            return False

        try:
            from app.services.player.translation_service import (
                TranslationService,
                TranslateUnavailable,
            )
        except Exception as exc:  # noqa: BLE001
            self._notify(f"翻译服务不可用：{exc}")
            return False

        try:
            service = TranslationService.create(backend="auto", src="zh", dst="en")
        except TranslateUnavailable as exc:
            # 明确说清"高精度不可用"和怎么修，**不静默回退**到语音级
            self._notify(
                f"高精度翻译不可用：{exc}。可在 设置 → AI 字幕 把翻译方式改为「语音级翻译」"
            )
            return False

        panel = self._ensure_translation_panel(source)
        if panel is None:
            return False
        panel.show()
        panel.raise_()
        if panel.start_translation():
            self.subtitle_label.setText("高精度翻译中…")
            return True
        return False

    def _ensure_translation_panel(self, source: str) -> Any | None:
        """复用同一个翻译面板，避免重复创建。"""
        from app.ui.pages.player.translation_panel import TranslationPanel

        if self._translation_panel is not None:
            return self._translation_panel
        panel = TranslationPanel(
            source,
            glossary_path=self._glossary_path,
            settings=getattr(self.player, "settings", None) if self.player else None,
            on_saved=self._reload_subtitle_after_edit,
            parent=self,
        )
        panel.bilingual_changed.connect(self._load_bilingual_subtitle)
        panel.finished.connect(self._on_translation_panel_closed)
        self._translation_panel = panel
        return panel

    def _on_ai_progress(self, percent: float, message: str) -> None:
        # 负百分比表示"仅阶段文字，无进度值"（ai_worker 的 info 事件），此时不动进度条
        if percent >= 0:
            self.ai_bar.setValue(int(max(0, min(100, percent))))
        if message:
            self.subtitle_label.setText(message)

    def _on_ai_completed(self, result: object) -> None:
        # ★ 按钮状态必须无条件恢复：过去若 generate() 抛异常或信号丢失，
        #   两个按钮会永久禁用、进度条永久可见 —— 用户看到的就是"点了没反应"。
        try:
            asr = result if isinstance(result, AsrResult) else None
            if asr is None or not asr.ok:
                reason = asr.error if asr is not None else "未知错误"
                self.subtitle_label.setText("AI 字幕失败")
                self._notify(f"AI 字幕失败：{reason}")
                return

            self.subtitle_label.setText(
                f"AI 字幕完成：{asr.segments} 段（{asr.model}/{asr.device}，{asr.elapsed_sec}s）"
            )
            if self.player is not None and asr.srt_path:
                try:
                    from app.adapters.localspeedplayer.subtitle import prepare_for_mpv

                    prepared = prepare_for_mpv(asr.srt_path)
                    if self.player.engine is not None:
                        self.player.engine.add_subtitle(prepared, select=True, title="AI 字幕", lang=asr.language)
                    self._refresh_subtitle_label()
                except Exception:  # noqa: BLE001
                    self._logger.exception("加载 AI 字幕失败")
        finally:
            self.btn_ai_generate.setEnabled(True)
            self.btn_ai_translate.setEnabled(True)
            self.ai_bar.setVisible(False)
            self._ai_thread = None

    # ---- 硬字幕 OCR（从画面认字，不是听音轨）-----------------------------
    def generate_hard_subtitles(self) -> None:
        """OCR 提取硬字幕：烧进画面的字只能"看"，不能"听"。

        与 :meth:`generate_ai_subtitles` 是两条路：whisper 走音轨，画面里的
        字幕对它完全透明；抖音这类视频的字幕是烧进画面的，必须走 OCR。
        """
        if self.player is None or not self.player.path:
            self._notify("请先打开一个视频")
            return
        if self._ocr_thread is not None and self._ocr_thread.isRunning():
            self._notify("OCR 任务正在进行中")
            return
        if self._ai_thread is not None and self._ai_thread.isRunning():
            self._notify("字幕任务正在进行中")
            return
        if self._translate_thread is not None and self._translate_thread.isRunning():
            self._notify("翻译任务正在进行中")
            return

        from app.services.player.hard_subtitle_service import (
            HardSubtitleService,
            find_videocr_exe,
        )

        # ★ 只用 find（纯文件查找，微秒级）；**不要**在这里调 probe()：
        #   它会启动 videocr-cli.exe --help 校验二进制（实测 655 ms）并扫 1.26 GB
        #   组件目录算体积，在 UI 线程里调等于点一下按钮卡半秒。
        #   exe 真损坏时，线程里的 extract 会把错误带回来，照样能看到。
        exe = find_videocr_exe()
        if exe is None:
            self._notify(
                "未找到 videocr-cli.exe：把 videocr 组件解压到程序目录的 videocr\\ 下"
                "（约 1.26 GB），或设环境变量 UNIFIEDMEDIA_VIDEOCR 指向它"
            )
            return
        service = HardSubtitleService(exe=exe)

        output = subtitle_output_path(self.player.path, language="zh", kind="ocr")
        self.ai_bar.setVisible(True)
        self.ai_bar.setValue(0)
        self.btn_ocr_subtitles.setEnabled(False)
        self.btn_ai_generate.setEnabled(False)

        thread = _HardSubtitleThread(service, self.player.path, str(output), "ch", self)
        # 签名一致（percent, message），直接复用 AI 字幕的进度回调
        thread.progress.connect(self._on_ai_progress)
        thread.completed.connect(self._on_hard_completed)
        self._ocr_thread = thread
        thread.start()

    def _on_hard_completed(self, result: object) -> None:
        # 按钮状态必须无条件恢复（同 _on_ai_completed 的教训：信号丢了会永久禁用）
        try:
            from app.services.player.hard_subtitle_service import OcrResult

            ocr = result if isinstance(result, OcrResult) else None
            if ocr is None or not ocr.ok:
                reason = ocr.error if ocr is not None else "未知错误"
                self.subtitle_label.setText("硬字幕识别失败")
                self._notify(f"硬字幕识别失败：{reason}")
                return
            self.subtitle_label.setText(f"OCR 字幕完成：{ocr.segments} 段（{ocr.elapsed_s:.0f}s）")
            if self.player is not None and ocr.srt_path:
                try:
                    from app.adapters.localspeedplayer.subtitle import prepare_for_mpv

                    prepared = prepare_for_mpv(ocr.srt_path)
                    if self.player.engine is not None:
                        self.player.engine.add_subtitle(
                            prepared, select=True, title="OCR 字幕", lang="zh"
                        )
                    self._refresh_subtitle_label()
                except Exception:  # noqa: BLE001
                    self._logger.exception("加载 OCR 字幕失败")
        finally:
            self.btn_ocr_subtitles.setEnabled(True)
            self.btn_ai_generate.setEnabled(True)
            self.ai_bar.setVisible(False)
            self._ocr_thread = None

    # ---- 退出保护 -------------------------------------------------------
    def _install_quit_guard(self) -> None:
        """退出前先停下翻译线程。

        为什么必须有：``QThread`` 还在跑时被销毁，Qt 会**直接崩进程**（不是异常，
        是 access violation）。翻译线程是页面对象的子对象，退出时正好会撞上。
        用 weakref 闭包连接，避免这条全局信号把页面永久钉在内存里。
        """
        app = QApplication.instance()
        if app is None:
            return
        reference = weakref.ref(self)

        def _stop_on_quit() -> None:
            page = reference()
            if page is not None:
                page._stop_translate_on_quit()

        try:
            app.aboutToQuit.connect(_stop_on_quit)
        except Exception:  # noqa: BLE001 - 连不上退出信号也不致命
            self._logger.debug("绑定退出前停止翻译失败", exc_info=True)

    def _stop_translate_on_quit(self) -> None:
        thread = self._translate_thread
        if thread is None:
            return
        try:
            thread.request_stop()
            thread.wait(3000)
        except RuntimeError:  # 线程对象已随页面销毁
            pass

    # ---- 快捷键 ---------------------------------------------------------
    def _install_shortcuts(self) -> None:
        bindings = (
            ("Space", self.toggle_play),
            ("Left", lambda: self._player_call("step_backward")),
            ("Right", lambda: self._player_call("step_forward")),
            ("Up", lambda: self._player_call("step_volume", 5)),
            ("Down", lambda: self._player_call("step_volume", -5)),
            ("F", self.toggle_fullscreen),
            ("Esc", self.exit_fullscreen),
            ("[", lambda: self._player_call("step_speed", -1)),
            ("]", lambda: self._player_call("step_speed", 1)),
            ("M", self.toggle_mute),
            ("Ctrl+O", self.open_file_dialog),
        )
        self._shortcuts: list[QShortcut] = []
        for sequence, slot in bindings:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(slot)
            self._shortcuts.append(shortcut)

    def _player_call(self, method: str, *args: Any) -> None:
        if self.player is None:
            return
        func = getattr(self.player, method, None)
        if callable(func):
            func(*args)
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(self.player.volume)
            self.volume_slider.blockSignals(False)

    # ---- 提示 -----------------------------------------------------------
    def _notify(self, message: str) -> None:
        """统一提示：走 EventBus → Toast（不阻塞界面）。"""
        if self.player is not None and self.player.bus is not None:
            self.player.bus.publish("ui.toast", {"text": message, "level": "warning"})
        else:
            self.subtitle_label.setText(message)

    # ---- 状态 -----------------------------------------------------------
    def status_summary(self) -> str:
        if self.player is None:
            return "播放器骨架就绪（未注入 PlayerService）"
        snapshot = self.player.snapshot()
        return f"{snapshot.state} {format_time(snapshot.position)} / {format_time(snapshot.duration)}"
