"""主窗口（V1 完整外壳）。

结构：

    ┌──────────────────────────────────────────────┐
    │ TopBar：标题 / 搜索占位 / 主题切换            │
    ├──────────┬───────────────────────────────────┤
    │ SideNav  │  QStackedWidget（懒创建页面）      │
    │ 工作台   │   工作台 = 播放器 + 下载器 分栏     │
    │ 播放中心 │   媒体库 / 设置                    │
    │ 下载中心 │                                   │
    │ 媒体库   │                                   │
    │ 设置     │                                   │
    ├──────────┴───────────────────────────────────┤
    │ StatusBar：状态文本 / 进度 / 版本号           │
    └──────────────────────────────────────────────┘

关键约束：
- 懒创建 + 单实例（见 ``router.py``），导航切换不重建页面、不中断播放/下载；
- 播放中心/下载中心是工作台的"独占视图"，复用同一批页面对象；
- 错误提示唯一入口：``EventBridge.error_raised`` → Toast + 错误对话框。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QProgressBar,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app import APP_DISPLAY_NAME, __version__
from app.bootstrap.context import AppContext, create_context
from app.models.errors import LEVEL_ERROR, LEVEL_INFO, ErrorReport
from app.services.events.event_bus import EventBus
from app.services.settings.settings_service import SettingsService
from app.ui.pages.downloader.downloader_page import DownloaderPage
from app.ui.pages.library.library_page import LibraryPage
from app.services.player.history_service import HistoryService
from app.services.player.player_service import PlayerService
from app.services.downloader.download_service import TOPIC_DOWNLOAD_COMPLETED, DownloaderService
from app.services.downloader.media_compat import probe_media
from app.services.downloader.yt_toolchain import detect_toolchain
from app.services.downloader.profile_batch import ProfileBatchManager
from app.services.downloader.xiaoe_service import XiaoeService, netscape_cookie_header
from app.services.library.media_library import MediaLibraryService
from app.services.player.playlist_service import PlaylistService
from app.ui.pages.player.player_page import PlayerPage
from app.ui.pages.settings.settings_page import SettingsPage
from app.ui.pages.workbench.workbench_page import (
    MODE_BOTH,
    MODE_DOWNLOADER,
    MODE_PLAYER,
    WorkbenchPage,
)
from app.ui.shell.event_bridge import EventBridge
from app.ui.shell.navigation import SideNav
from app.ui.shell.router import PageRouter, Route
from app.ui.shell.theme import THEME_DARK, THEME_LIGHT, ThemeManager
from app.ui.widgets.error_dialog import ErrorDialog
from app.ui.widgets.toast import Toast

#: 导航项：(路由键, 显示名, 前缀符号)
NAV_ENTRIES: tuple[tuple[str, str, str], ...] = (
    ("workbench", "工作台", "▦"),
    ("player", "播放中心", "▶"),
    ("downloader", "下载中心", "⬇"),
    ("library", "媒体库", "▤"),
    ("settings", "设置", "⚙"),
)

DEFAULT_ROUTE: str = "workbench"

#: 窗口最小尺寸（逻辑像素）。实测依据：
#: 各页面真实最小尺寸 workbench 710×515 / library 690×245 / settings 175×151 /
#: downloader 260×383 / player 368×448 → 窗口 ``minimumSizeHint`` = 890×593。
#: 取 900×620 留 10×27 余量；已实测 900×620 / 1280×720 / 1920×1080 三档零裁切。
#: 若改这个值，必须同步复跑 ``tests/gui/test_downloader_layout.py`` 与
#: ``tests/gui/test_player_width.py``（它们按旧值断言）。
WINDOW_MIN_SIZE: tuple[int, int] = (900, 620)


def _log_youtube_toolchain(logger: logging.Logger) -> None:
    """启动时检测 Deno / PO Token 插件并记一条 INFO（缺失才提，齐全不啰嗦）。

    **纯本地查找**（``shutil.which`` + ``importlib.util.find_spec``）：不联网、
    不起子进程、不 import 插件本体；整体微秒级，放在 ``__init__`` 里不会拖慢启动。
    结果也用于下载失败时的提示文案（见 ``DownloaderService._explain_failure``）。
    """
    try:
        status = detect_toolchain()
    except Exception as exc:  # noqa: BLE001 - 检测失败不许挡住窗口
        logger.info("YouTube 组件检测失败（已忽略）：%s", type(exc).__name__)
        return
    if status.complete:
        logger.info("YouTube 组件齐备：deno + PO Token 插件，高码率格式可直接下载")
        return
    logger.info(
        "YouTube 组件缺失：%s（不影响其它站点；YouTube 高码率格式会自动降级到可用格式）",
        "、".join(status.missing()),
    )


class MainWindow(QMainWindow):
    """统一主窗口。"""

    def __init__(
        self,
        *,
        context: AppContext | None = None,
        paths: "object | None" = None,
        event_bus: EventBus | None = None,
        settings: SettingsService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._logger = logging.getLogger("unifiedmedia.ui.main_window")

        # --- 上下文（兼容 main.py 直接传 paths/event_bus 的旧签名）---
        if context is None:
            context = create_context(None)
            if paths is not None:
                context = create_context(getattr(paths, "home", None))
            if event_bus is not None:
                context.event_bus = event_bus
            if settings is not None:
                context.settings = settings
        self.context = context
        self.paths = context.paths
        self.settings = context.settings
        self.event_bus = context.event_bus

        self.setObjectName("MainWindow")
        self.setWindowTitle(f"{APP_DISPLAY_NAME} {__version__}")
        self.resize(1320, 820)
        # 最小窗口尺寸：取"各页面真实最小尺寸 + 侧栏/顶栏/状态栏"的实测下限。
        # 实测（2026-11-06，本机 150% DPI）：
        #   workbench 710×515 / library 690×245 / settings 175×151 /
        #   downloader 260×383 / player 368×448 → 窗口 minimumSizeHint = 890×593。
        # 取 900×620 留 10×27 余量，已实测 900×620 / 1280×720 / 1920×1080 三档零裁切。
        # 为什么不是 1040×660：那是早期值，比真实下限高 150×67，导致
        # 1080p@150% 缩放（物理下限约 1350×930）与 1024×768 老屏都放不下。
        self.setMinimumSize(*WINDOW_MIN_SIZE)

        # --- 精简模式（真全屏用）：进入前的可见性/边距快照 ----------------
        # 全屏退出必须精确恢复，所以只存内存快照，不写配置。
        self._chrome_snapshot: list[tuple[QWidget, bool]] | None = None
        self._chrome_margins: tuple[int, int, int, int] | None = None

        # --- 主题 ---
        from PySide6.QtWidgets import QApplication

        self.theme_manager = ThemeManager(app=QApplication.instance(), theme=THEME_DARK, parent=self)
        self.theme_manager.theme_changed.connect(self._on_theme_changed)

        # --- 媒体库（SQLite，零 Qt；下载线程写、UI 线程读）---
        self.library_service = MediaLibraryService(self.paths.library_dir / "library.db")
        self.library_page = None

        self._build_ui()
        self._build_status_bar()
        self._build_routes()

        # 下载完成 → 入库（final_path 已由服务层做存在性校验）
        self.event_bus.subscribe(TOPIC_DOWNLOAD_COMPLETED, self._on_download_completed)

        # --- 事件桥接 ---
        self.event_bridge = EventBridge(self.event_bus, parent=self)
        self.event_bridge.error_raised.connect(self._on_error_report)
        self.event_bridge.toast_requested.connect(self.show_toast)
        self.event_bridge.status_changed.connect(self.set_status_text)
        self.event_bridge.progress_changed.connect(self.set_progress)
        self.event_bridge.connect_bus()

        # 播放进度回写媒体库（节流 10s；暂停/关闭时立即回写）
        self._last_library_write = 0.0
        self.player_service.on_position = self._on_player_position

        # S1：媒体库损坏自动重建后，必须让用户看见（否则会以为数据凭空消失）
        recovery = getattr(self.library_service, "recovery_note", None)
        if recovery:
            self._logger.warning("媒体库降级：%s", recovery)
            QTimer.singleShot(300, lambda: self.show_toast(recovery, level="warning"))

        self.theme_manager.apply(str(self.settings.get("theme", THEME_DARK)))
        self.navigate(DEFAULT_ROUTE)
        self._logger.info("主窗口初始化完成（路由 %s 项）", len(NAV_ENTRIES))

    # ---- UI 构建 --------------------------------------------------------
    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("AppRoot")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.top_bar = self._build_top_bar(root)
        outer.addWidget(self.top_bar, 0)
        body = QWidget(root)
        body.setObjectName("AppRoot")
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self.side_nav = SideNav(body)
        self.side_nav.set_routes([(key, title, glyph) for key, title, glyph in NAV_ENTRIES])
        self.side_nav.route_selected.connect(self.navigate)
        body_layout.addWidget(self.side_nav, 0)

        self.stack = QStackedWidget(body)
        self.stack.setObjectName("PageStack")
        body_layout.addWidget(self.stack, 1)

        outer.addWidget(body, 1)
        self.setCentralWidget(root)

    def _build_top_bar(self, parent: QWidget) -> QWidget:
        bar = QFrame(parent)
        bar.setObjectName("TopBar")
        bar.setFixedHeight(56)

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(12)

        title_column = QVBoxLayout()
        title_column.setContentsMargins(0, 0, 0, 0)
        title_column.setSpacing(0)

        self.title_label = QLabel(APP_DISPLAY_NAME, bar)
        self.title_label.setObjectName("AppTitle")
        title_column.addWidget(self.title_label)

        self.subtitle_label = QLabel("统一媒体工作站 · 本地播放 + 批量下载", bar)
        self.subtitle_label.setObjectName("AppSubtitle")
        title_column.addWidget(self.subtitle_label)

        layout.addLayout(title_column, 0)

        self.search_box = QLineEdit(bar)
        self.search_box.setObjectName("SearchBox")
        self.search_box.setPlaceholderText("搜索媒体（V5 接入媒体库后可用）")
        self.search_box.setEnabled(False)
        self.search_box.setMaximumWidth(420)
        layout.addWidget(self.search_box, 1)

        self.theme_button = QToolButton(bar)
        self.theme_button.setObjectName("ThemeToggle")
        self.theme_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_button.setText("☀ 亮色")
        self.theme_button.setToolTip("切换亮色 / 暗色主题（即时生效）")
        self.theme_button.clicked.connect(self._on_theme_button_clicked)
        layout.addWidget(self.theme_button, 0)

        return bar

    def _build_status_bar(self) -> None:
        status = self.statusBar()
        status.setSizeGripEnabled(True)

        self.status_label = QLabel("就绪", self)
        self.status_label.setObjectName("StatusText")
        status.addWidget(self.status_label, 1)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("StatusProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(False)
        status.addPermanentWidget(self.progress_bar)

        self.version_label = QLabel(f"v{__version__}", self)
        self.version_label.setObjectName("VersionLabel")
        status.addPermanentWidget(self.version_label)

    # ---- 页面与路由 -----------------------------------------------------
    def _create_settings_page(self) -> QWidget:
        """懒创建设置页（需要 paths 用于"打开日志目录"）。"""
        self.settings_page = SettingsPage(self.settings, paths=self.paths)
        return self.settings_page

    def _create_library_page(self) -> QWidget:
        """懒创建媒体库页面（首次导航到"媒体库"时才建）。"""
        self.library_page = LibraryPage(self.library_service, on_play=self._play_from_library)
        return self.library_page

    def _play_from_library(self, path: str) -> None:
        """媒体库双击 → 切到播放视图并打开文件（不重建播放页）。"""
        self.navigate("workbench")
        if self.workbench_page is not None:
            self.workbench_page.set_focus_mode("player")
        self.player_page.open_path(path)

    def _on_download_completed(self, topic: str, payload: object) -> None:
        """下载完成后入库（此时 final_path 已通过存在性校验），并刷新媒体库。"""
        if not isinstance(payload, dict):
            return
        item = self.library_service.on_download_completed(payload)
        if item is not None:
            self._logger.info("已入库：%s", item.path)
            page = getattr(self, "library_page", None)
            if page is not None:
                page.refresh()

    def _xiaoe_cookie_header(self) -> str:
        """课程站点 Cookie：**只从本机 Netscape 文件读**，绝不写日志。

        ``xiaoe_cookie_domain`` 可选：按域名后缀过滤，避免把别的站点 Cookie 送出去。
        """
        cookie_file = str(self.settings.get("cookie_file") or "").strip()
        if not cookie_file:
            return ""
        domain = str(self.settings.get("xiaoe_cookie_domain") or "").strip()
        return netscape_cookie_header(cookie_file, domain_suffix=domain)

    def _build_routes(self) -> None:
        """注册五条路由；播放器/下载器页面在此**一次性**创建供工作台复用。"""
        # --- 播放器服务（零 Qt）：历史/断点、播放列表、事件总线、设置 ---
        settings_history_file = self.paths.history_dir / "play_history.json"
        self.player_service = PlayerService(
            history=HistoryService(
                settings_history_file,
                remember_position=bool(self.settings.get("remember_position", True)),
            ).load(),
            playlist=PlaylistService(self.paths.history_dir / "playlist.json").load(),
            event_bus=self.event_bus,
            settings=self.settings,
        )
        # 引擎（libmpv）延迟到第一次真正打开文件时初始化：
        # 无显示环境/无 DLL 时窗口仍可正常打开，只是播放报可读错误。
        self.player_page = PlayerPage(
            self.player_service,
            # 术语词典落在用户配置目录（每个用户一份，随设置一起备份）
            glossary_path=self.paths.config_dir / "translation_glossary.json",
        )
        # --- 下载服务（零 Qt）：队列/并发/取消/最终路径四重保险 ---
        # compat_prober：下完用随包 ffprobe 检查"PR 能不能直接导入"，不兼容就写中文
        # 提示 + 建议动作（默认**不**自动转换；自动修复要走 auto_convert_incompatible）。
        # 库层默认不探测，真实应用在这里显式注入。
        self.downloader_service = DownloaderService(
            event_bus=self.event_bus, compat_prober=probe_media
        )
        # YouTube 外部组件（Deno / PO Token 插件）：启动时查一次并记 INFO。
        # 只影响提示文案——缺组件不改下载参数，也不阻止任何下载。
        _log_youtube_toolchain(self._logger)
        # ★ G5：生产必须显式注入批次管理器与课程服务（以前 DownloaderPage 只能自建，
        #   课程页拿不到库/历史/配置，等于能力缺一半）。
        self.batch_manager = ProfileBatchManager(self.downloader_service)
        self.xiaoe_service = XiaoeService(
            downloader=self.downloader_service,
            library=self.library_service,
            cookie_provider=self._xiaoe_cookie_header,
            history_path=self.paths.history_dir / "xiaoe_history.json",
            event_bus=self.event_bus,
            default_app_id=str(self.settings.get("xiaoe_app_id") or ""),
        )
        self.downloader_page = DownloaderPage(
            self.downloader_service,
            batch_manager=self.batch_manager,
            course_service=self.xiaoe_service,
        )
        self.downloader_page.configure(
            download_dir=str(self.settings.get("download_dir") or ""),
            concurrency=int(self.settings.get("concurrency", 3) or 3),
            proxy=str(self.settings.get("proxy") or ""),
            cookie_file=str(self.settings.get("cookie_file") or ""),
            # 链接框草稿：页面自己持有 settings，提交/关窗时都会落盘（见 _persist）。
            settings=self.settings,
            video_urls=str(self.settings.get("video_urls_draft") or ""),
        )
        self.player_page.setObjectName("PlayerPage")
        self.downloader_page.setObjectName("DownloaderPage")

        self.router = PageRouter(self.stack, self)
        self.router.page_changed.connect(self._on_route_changed)
        self.router.register_all(
            [
                Route(
                    key="workbench",
                    title="工作台",
                    glyph="▦",
                    description="播放器与下载器并列",
                    factory=lambda: WorkbenchPage(self.player_page, self.downloader_page),
                    mode=MODE_BOTH,
                ),
                Route(
                    key="player",
                    title="播放中心",
                    glyph="▶",
                    description="播放器独占视图",
                    target="workbench",
                    mode=MODE_PLAYER,
                ),
                Route(
                    key="downloader",
                    title="下载中心",
                    glyph="⬇",
                    description="下载器独占视图",
                    target="workbench",
                    mode=MODE_DOWNLOADER,
                ),
                Route(key="library", title="媒体库", glyph="▤", factory=self._create_library_page),
                Route(
                    key="settings",
                    title="设置",
                    glyph="⚙",
                    factory=self._create_settings_page,
                ),
            ]
        )

    def navigate(self, key: str) -> None:
        """切换页面（导航点击、路由调用、测试都走这里）。"""
        try:
            self.router.navigate(key)
        except KeyError as exc:
            self._logger.warning("导航失败：%s", exc)
            self.show_toast(f"页面不存在：{key}", level="warning")
            return
        self.side_nav.select_key(key)
        self.set_status_text(f"当前页面：{self.router.route(key).title}")

    @property
    def workbench_page(self) -> WorkbenchPage | None:
        page = self.router.page("workbench")
        return page if isinstance(page, WorkbenchPage) else None

    # ---- 槽 -------------------------------------------------------------
    def _on_route_changed(self, key: str) -> None:
        self._logger.debug("路由切换：%s", key)

    def _on_theme_button_clicked(self) -> None:
        new_theme = self.theme_manager.toggle()
        self.settings.set("theme", new_theme)
        try:
            self.settings.save()
        except OSError as exc:  # 保存失败不影响界面切换
            self._logger.warning("主题偏好保存失败：%s", exc)

    def _on_theme_changed(self, theme: str) -> None:
        self.theme_button.setText("☀ 亮色" if theme == THEME_DARK else "🌙 暗色")
        self._logger.info("主题已切换为 %s", theme)
        self.set_status_text(f"主题：{'暗色' if theme == THEME_DARK else '亮色'}")

    # ---- 精简模式（真全屏协作接口）---------------------------------------
    def chrome_widgets(self) -> list[QWidget]:
        """全屏时需要隐藏的"外壳"控件（顺序：父级在前）。

        导航栏 / 顶部栏 / 状态栏 / 工作台标题（页头）/ 下载区。
        视频控件**不在这里**：它由 :class:`PlayerPage` 自己管理，
        而且全程不重父（mpv 的 ``wid`` 不能变）。
        """
        widgets: list[QWidget] = [self.top_bar, self.side_nav, self.statusBar()]
        workbench = self.workbench_page
        if workbench is not None:
            widgets.append(workbench.header)
        widgets.append(self.downloader_page)
        return widgets

    def set_chrome_visible(self, visible: bool) -> None:
        """进入 / 退出精简模式（真全屏时只留视频区）。

        Args:
            visible: ``False`` = 进入全屏，隐藏外壳并把工作台边距清零；
                ``True`` = 退出全屏，按进入前记录的可见性精确还原
                （不会把"播放中心独占视图"下本就隐藏的下载区错误地显示出来）。
        """
        workbench = self.workbench_page
        workbench_layout = workbench.layout() if workbench is not None else None

        if not visible:
            if self._chrome_snapshot is None:
                self._chrome_snapshot = [
                    (widget, bool(widget.isVisible())) for widget in self.chrome_widgets()
                ]
                self._chrome_margins = (
                    (
                        workbench_layout.contentsMargins().left(),
                        workbench_layout.contentsMargins().top(),
                        workbench_layout.contentsMargins().right(),
                        workbench_layout.contentsMargins().bottom(),
                    )
                    if workbench_layout is not None
                    else None
                )
            for widget in self.chrome_widgets():
                widget.setVisible(False)
            if workbench_layout is not None:
                workbench_layout.setContentsMargins(0, 0, 0, 0)
            return

        snapshot, margins = self._chrome_snapshot, self._chrome_margins
        self._chrome_snapshot = None
        self._chrome_margins = None
        if margins is not None and workbench_layout is not None:
            workbench_layout.setContentsMargins(*margins)
        for widget, was_visible in snapshot or []:
            try:
                widget.setVisible(was_visible)
            except RuntimeError:  # pragma: no cover - 控件已销毁
                self._logger.debug("还原外壳可见性失败（控件已销毁）", exc_info=True)

    # ---- 通知 -----------------------------------------------------------
    def show_toast(self, text: str, level: str = LEVEL_INFO) -> Toast | None:
        """在窗口右上角弹出提示（错误会额外提供"查看详情"入口）。"""
        if not text:
            return None
        host = self.centralWidget() or self
        toast = Toast.show_message(host, text, level=level)
        return toast

    def set_status_text(self, text: str) -> None:
        self.status_label.setText(text or "就绪")

    def set_progress(self, percent: int, text: str = "") -> None:
        if percent <= 0 and not text:
            self.progress_bar.setVisible(False)
            return
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(max(0, min(100, percent)))
        if text:
            self.set_status_text(text)
        if percent >= 100:
            QTimer.singleShot(1200, lambda: self.progress_bar.setVisible(False))

    def _on_player_position(self, position: float, duration: float) -> None:
        """把播放进度节流回写到媒体库（≥10s 一次；暂停/关闭另行立即写）。"""
        import time as _time

        path = self.player_service.path if self.player_service is not None else ""
        if not path:
            return
        now = _time.monotonic()
        if now - getattr(self, "_last_library_write", 0.0) < 10.0:
            return
        self._last_library_write = now
        try:
            self.library_service.record_playback(path, position, duration)
        except Exception:  # noqa: BLE001 - 进度回写失败不影响播放
            self._logger.debug("媒体库进度回写失败", exc_info=True)

    def _flush_library_progress(self) -> None:
        """暂停/关闭时立即把当前位置写回媒体库。"""
        if self.player_service is None:
            return
        path = self.player_service.path
        if not path:
            return
        try:
            self.library_service.record_playback(path, self.player_service.position, self.player_service.duration)
        except Exception:  # noqa: BLE001
            self._logger.debug("媒体库进度回写失败", exc_info=True)

    def _on_error_report(self, payload: object) -> None:
        """总线来的错误：先 Toast，再按级别决定是否弹详情对话框。"""
        report = payload if isinstance(payload, ErrorReport) else None
        if report is None:
            self.show_toast(str(payload), level=LEVEL_ERROR)
            return

        self._logger.error("收到错误报告：%s（来源=%s）", report.summary, report.source or "-")
        self.show_toast(report.summary, level=str(report.level or LEVEL_ERROR))
        self.set_status_text(f"出错：{report.summary}")
        if report.level == LEVEL_ERROR:
            # 非阻塞：用户可继续操作，详情窗口独立存在
            dialog = ErrorDialog(report, self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.show()

    # ---- 生命周期 -------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        """关闭前断开总线订阅，避免窗口销毁后仍有回调打进来。"""
        try:
            self._flush_library_progress()
            # 关窗时把链接框草稿写盘。必须放在服务 shutdown **之前**、也在
            # super().closeEvent() 之前：那之后页面可能已被销毁，读不到输入框。
            # 单开一层 try：写盘失败（磁盘满/只读）不许连带跳过下面的服务 shutdown。
            page = getattr(self, "downloader_page", None)
            if page is not None:
                try:
                    self.settings.set("video_urls_draft", page.video_urls.toPlainText())
                    self.settings.save()
                except Exception:  # noqa: BLE001 - 存草稿失败不影响关窗
                    self._logger.debug("保存链接框草稿失败", exc_info=True)
            if getattr(self, "downloader_service", None) is not None:
                self.downloader_service.shutdown(timeout=3.0)
            if getattr(self, "player_service", None) is not None:
                self.player_page._timer.stop()
                self.player_service.shutdown()
        except Exception:  # noqa: BLE001 - 关闭路径不抛异常
            self._logger.exception("关闭播放器失败")
        try:
            self.event_bridge.disconnect_bus()
        except Exception:  # pragma: no cover - 关闭路径不抛异常
            self._logger.exception("断开事件桥接失败")
        Toast.clear_all()
        try:
            if getattr(self, "library_service", None) is not None:
                self.library_service.close()
        except Exception:  # noqa: BLE001
            self._logger.debug("关闭媒体库失败", exc_info=True)
        self._logger.info("主窗口关闭")
        super().closeEvent(event)


__all__ = ["DEFAULT_ROUTE", "MainWindow", "NAV_ENTRIES"]
