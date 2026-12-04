"""下载中心页面（V5 · 1.1.0 布局重构）：五类下载 + 统一任务表 + 日志面板。

设计要点：
- **零业务逻辑**：所有下载动作都交给 `app.services.downloader.DownloaderService`，
  本文件只做参数收集、表格渲染与按钮联动（不拼 yt-dlp 参数、不 subprocess）；
- **不阻塞主线程**：服务在自己的 worker 线程跑；服务回调 → `_ServiceBridge`（QObject 信号）
  → Qt 自动排队回 GUI 线程，因此表格刷新永远不会在工作线程里碰控件；
- **进度节流**：服务每个进度行都会回调，这里用 200ms 定时器统一刷新，避免高频重绘；
- 五个页签：视频下载 / 图片下载 / 主页批量 / 课程下载 / 格式转换。

1.1.0 布局（1.0.0 的问题：内容挤在左边、右侧大片空白、扫描结果表只有 5 行、
任务队列与日志比例失衡）：

```
DownloaderPage（QVBoxLayout）
├── SectionHeader                     页标题 + 下载目录按钮
└── splitter（QSplitter 纵向，stretch 3 : 2，可拖动）
    ├── tabs（QTabWidget，最小高 150px）
    │    每个页签 = ResponsiveScrollArea（widgetResizable=True：内容横向铺满视口）
    └── bottom_splitter（QSplitter 横向，stretch 3 : 2，可拖动）
        ├── task_panel   任务队列（AdaptiveTable 拉伸，最小高 90px）
        └── log_panel    运行日志（宽度上限 560px，高度跟随任务面板）
```

为什么日志放在任务表右侧而不是下面：纵向堆叠时"任务表 + 日志"要吃掉两份最小高度，
页签区被压到 212px（1.0.0 实测）、且日志只有 86px 高。改成左右并排后同一份高度
同时满足两张表，页签区拿到 345px，日志也有 180px —— 三者都变大了。
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pathlib import Path as _Path

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import (
    QUALITY_FORMAT_SELECTORS,
    DownloadKind,
    DownloadOptions,
    UnsafeOutputDirectory,
    assert_safe_output_dir,
)
from app.services.downloader.profile_batch import (
    ABANDON_AFTER_SECONDS,
    BatchStatus,
    BatchStore,
    ProfileBatchManager,
    find_unfinished,
    resume_plan,
)
from app.services.downloader.profile_scanner import (
    ORDER_CHOICES,
    ORDER_LABELS,
    MediaEntry,
    ScanError,
)
from app.services.downloader.instagram_scanner import (
    InstagramProfileScanner,  # noqa: F401 - 兼容旧测试/外部按此名构造扫描器
    is_instagram_profile_url,
    is_instagram_scan_target,  # noqa: F401 - 保留导出，分派实现见 scanner_factory
)
from app.services.downloader.instagram_media import (
    plan_instagram_entry,
    summarize_plans,
)
from app.services.downloader.scanner_factory import make_profile_scanner
from app.services.downloader.xiaoe_service import (
    DEFAULT_SPEED_LABEL,
    SPEED_PRESETS,
    XiaoeCatalog,
    XiaoeError,
    XiaoeErrorCode,
    XiaoeLesson,
    XiaoeOptions,
    XiaoeService,
    netscape_cookie_header,
    resolve_speed_preset,
)
from app.services.downloader.url_classifier import guess_profile_kind
from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    CONVERT_PROFILE_SHORTVIDEO,
    build_ffmpeg_convert_command,
)
from app.ui.widgets.adaptive_table import AdaptiveTable
from app.ui.widgets.empty_state import EmptyState
from app.ui.widgets.responsive_scroll import ResponsiveScrollArea
from app.ui.widgets.section_header import SectionHeader

REFRESH_INTERVAL_MS: int = 200

#: 页签区最小高度（缺陷 4）：保证 1040×660 下表单首屏可见，且窗口最小高度可控。
TABS_MIN_HEIGHT: int = 150
#: 任务表最小高度（可压缩；剩余空间由页签优先占用）
TASK_TABLE_MIN_HEIGHT: int = 90
#: 日志面板最小高度（可压缩；日志靠滚动条看历史）
LOG_VIEW_MIN_HEIGHT: int = 60
#: 页签内滚动区最小高度（可压缩；窗口再窄就靠纵向滚动条）
TAB_SCROLL_MIN_HEIGHT: int = 110

#: 页面主分隔：上（页签工作区）: 下（任务队列 + 日志）
TOP_STRETCH: tuple[int, int] = (3, 2)
#: 主分隔初始像素（比例接近 3:2，落在 720p 上给页签 345px / 下半 230px）
TOP_SIZES: tuple[int, int] = (430, 285)
#: 下半区左右分隔：任务表 : 日志（stretch 3:2；初始尺寸偏向任务表，日志不需要那么宽）
BOTTOM_STRETCH: tuple[int, int] = (3, 2)
BOTTOM_SIZES: tuple[int, int] = (760, 320)
#: 日志面板宽度上限：日志是等宽短行，再宽也只是留白，把宽度让给任务表
LOG_PANEL_MAX_WIDTH: int = 560
#: 日志面板宽度下限（再窄就没法读了；仍远小于任务表）
LOG_PANEL_MIN_WIDTH: int = 140
#: 扫描结果表至少可见的行数（随窗口高度继续拉伸）
PROFILE_TABLE_MIN_ROWS: int = 7
#: 视频 / 图片页签 URL 输入区最小高度（仍 ≥60，够看清 3 行链接）。
#: 1.1.0 修：原来 92px 让「视频下载」页签内容最小高变成 240px，而 1280×720 窗口下
#: 页签视口只有 238px —— 主操作按钮「开始下载」被顶到视口外，必须先在页签里滚动
#: 才能点（实测 1264×681 客户端，见 tests/gui/test_downloader_adaptive.py）。
#: 降到 64px 后内容最小高 ≈209px，720p 下按钮直接可见，不再依赖页签内滚动。
VIDEO_URLS_MIN_HEIGHT: int = 64
#: 视频 / 图片页签 URL 输入区的**高度上限**（宽度仍然随窗口铺满）。
#: 为什么必须封顶：QPlainTextEdit 的 sizeHint 高 ≈192px 且竖向 Expanding，于是
#: 「视频下载」页签内容的自然高度 352px；而 1280×720 窗口下页签视口只有 262px
#: （实测 tabs=292，减页签栏 24 与边框）。差 90px 全压在底部，主按钮「开始下载」
#: 直接落到视口外——像素实测：cap=160 时窗口截图里**找不到**主按钮的蓝色条带，
#: cap=120 时蓝色条带出现（y≈434..466，位于视口 210..472 内）→ 用户不滚动也能点。
#: 120px ≈ 4 行链接，够看清；大窗口下 URL 框不再无限长高，把高度让给任务队列/日志。
VIDEO_URLS_MAX_HEIGHT: int = 120
#: 从"分享文案"里抽链接。手机 App（抖音 / 快手 / 小红书 / B 站）复制出来的
#: 是 ``2.82 复制打开抖音，看看【…】… https://v.douyin.com/xxx/ 复制此链接…`` 这种
#: **整段文案**，不是裸链接；旧实现"整行当链接"会把它们全部判非法、整批拒绝。
#:
#: 为什么用显式字符集而不是 ``[!-~]+``：后者会把中文、全角标点一起吞进 URL。
#: 这里按 RFC 3986 的 URL 合法字符集收口，中文字符 / 全角标点在集合外，天然是边界。
SHARE_URL_PATTERN = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%|]+",
    re.IGNORECASE,
)
#: URL 尾部这些通常是文案标点而非链接的一部分（例如 ``见 https://x.com/a).``）。
#: **不含** ``/``：``https://v.douyin.com/xxx/`` 的尾斜杠是链接本身的一部分。
_URL_TRAILING_PUNCT: str = ".,;:!?)]}>\"'"
#: 任务面板顶部工具条高度（滚动的"取消/全取消/总进度"一行）
TASK_TOOLBAR_HEIGHT: int = 34

#: 运行日志标签的占位文案（还没开始任何任务时）。
RUN_LOG_EMPTY_TEXT: str = "暂无（任务开始时自动创建）"

TASK_COLUMNS: tuple[str, ...] = ("#", "链接 / 标题", "进度", "速度", "状态")

#: 扫描结果表列（勾选 / 标题 / 时长 / 上传者）——既有测试与批次接口依赖这 4 列
PROFILE_COLUMNS: tuple[str, ...] = ("勾选", "标题", "时长", "上传者")
#: 可选附加列（默认隐藏，勾「显示 ID/URL 列」后才加进来）
PROFILE_EXTRA_COLUMNS: tuple[str, ...] = ("ID", "URL")

#: 课程小节勾选表列（沿用旧 tkinter 版列序，见 XIAOE_MIGRATION.md §17.1）
COURSE_COLUMNS: tuple[str, ...] = ("选取", "章节", "小节", "类型", "时长", "状态")
#: 课程任务队列表列（下区，与全页任务表互不影响）
COURSE_TASK_COLUMNS: tuple[str, ...] = ("小节", "类型", "状态", "进度", "路径")
#: 课程范围下拉
COURSE_SCOPE_CHOICES: tuple[str, ...] = ("视频 + 文档", "只要视频", "只要文档")
#: 课程左/中/下三块的最小高度。
#: 三块都设 ``QSizePolicy.Ignored``（竖向）——让内部分隔器吃页签剩余高度，
#: 而不是把 intrinsic sizeHint 撑成 600+ 把下区推到滚动区外（实测 820 高窗口下
#: 全撑开会需要 822px，页签视口只有 ~410px）。
COURSE_PANE_MIN_HEIGHT: int = 130
COURSE_BOTTOM_MIN_HEIGHT: int = 110
#: 课程左栏（课程信息+目录树）与中栏（勾选表）的最小宽度
COURSE_LEFT_MIN_WIDTH: int = 240
COURSE_CENTER_MIN_WIDTH: int = 320
#: 课程下区日志的最小宽度（与任务表左右并排）
COURSE_LOG_MIN_WIDTH: int = 220
#: 主页批量「操作行」单行排布的自然最小宽（实测 995px = 统计标签 325 + 7 个操作 614
#: + 7 个 8px 间距）。低于这个宽度就把三个次要操作折到第二行——否则页签内容比视口宽，
#: 整个页签带横向滚动条（1.6.0 实测：1264×681 下内容 1019 > 视口 1014）。
#: 取 980 留 15px 余量，避免在临界宽度上反复抖动。
PROFILE_ACTIONS_SINGLE_ROW_WIDTH: int = 980
#: 课程「保存到 / 范围 / 速度 / 跳过已下载」行单行排布的自然最小宽（实测 686px =
#: 各控件最小宽 630 + 7 个 8px 间距）。900 窗口的页签视口只有 650 —— 差 36px
#: 就整页带横向滚动条，所以低于这个宽度时把后三项折到第二行。
COURSE_PARAMS_SINGLE_ROW_WIDTH: int = 686
#: 页宽 → 页签内容宽的固定内缩：页面左右边距 16×2 = 32，页签边框 + 内边距 = 14。
#: 实测 900/1000/1040/1100/1200/1264/1320 七档恒为 46px（见 tests/gui/test_workbench_responsive.py）。
#: 用它就能在 ``resizeEvent`` 里直接判断"内容还放得下吗"，不必等子控件被布局好
#: （``resizeEvent`` 触发时子控件仍是旧几何，直接量会滞后一档）。
TAB_CONTENT_INSET: int = 46


class _ServiceBridge(QObject):
    """把服务层回调（可能来自 worker 线程）转成 Qt 信号。"""

    submitted = Signal(dict)
    progressed = Signal(dict)
    completed = Signal(dict)
    failed = Signal(dict, str)
    logged = Signal(str, str)
    #: 主页扫描完成（list[MediaEntry]）/ 失败（可读错误）/ 进行中状态文字
    scan_done = Signal(list)
    scan_failed = Signal(str)
    scan_status = Signal(str)
    #: 批次状态变化（Batch.as_dict()）
    batch_changed = Signal(dict)
    # ---- 课程下载（小鹅通）：扫描与下载各自独立的事件流，语义不合并 ----
    #: {index,total,title,count}
    course_scan_chapter = Signal(dict)
    #: XiaoeCatalog
    course_scan_done = Signal(object)
    course_scan_failed = Signal(str)
    #: XiaoeLesson.as_dict()
    course_lesson_start = Signal(dict)
    #: (XiaoeLesson.as_dict(), DownloadResult)
    course_lesson_done = Signal(dict, object)
    #: 0-100 整体进度（只前进不回退）
    course_progress = Signal(float)
    #: {batch_id,total,ok,failed,skipped,stopped,details}
    course_finished = Signal(dict)


def _task_payload(task: Any) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "url": task.url,
        "title": task.title or task.url,
        "progress": float(task.progress),
        "speed": task.speed or "",
        "state": task.state.value,
        "final_path": task.final_path,
        # 图片任务落地的全部文件（视频任务为空）→ UI 显示"结果 N 张"
        "files": list(getattr(task, "files", []) or []),
        # 智能下载：``_on_failed`` 靠这两个键区分"这一轮失败马上会兜底重试"
        # 与"真的失败了"。服务层已把同样的两个键放进事件总线的 payload，
        # 但 UI 走的是自己的桥接（本函数），必须在这里一并带上，否则 UI 侧
        # 永远读不到 smart，兜底重试就还会闪红。
        "smart": bool(getattr(task, "smart", False)),
        "fallback_used": bool(getattr(task, "fallback_used", False)),
    }


SCAN_FAILED_PREFIX: str = "扫描失败"


def _scan_failure_text(message: object) -> str:
    """保证最终展示里只有一个「扫描失败：」前缀。

    服务层 ``ScanError`` 的 message 本身就是完整提示（``_fetch_payload`` 已经
    拼过 ``扫描失败：``），UI 再无条件拼一次就会出现
    ``扫描失败：扫描失败： xxx``（1.5.0 用户实测）。
    """
    text = str(message or "").strip()
    if not text:
        return f"{SCAN_FAILED_PREFIX}：未知错误"
    if text.startswith(SCAN_FAILED_PREFIX):
        return text
    return f"{SCAN_FAILED_PREFIX}：{text}"


def _looks_like_date(text: str) -> bool:
    """``YYYY-MM-DD`` / ``YYYY/MM/DD`` / ``YYYYMMDD`` 都接受（其余判非法）。"""
    from datetime import datetime

    candidate = text.strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            datetime.strptime(candidate, fmt)
            return True
        except ValueError:
            continue
    return False


def _format_total(seconds: float) -> str:
    """把秒数汇总成「1 小时 23 分」这类可读文本（0 显示 ``--``）。"""
    total = int(seconds or 0)
    if total <= 0:
        return "--"
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分"


class _TaskStack(QStackedWidget):
    """任务表 / 空状态的互斥容器。

    为什么不是裸 ``QStackedWidget``：``QStackedLayout.setGeometry`` 只给**当前页**
    摆位，非当前页停在构造默认的 100×30（``QWidgetItem::isEmpty()`` 对隐藏控件
    直接跳过）。于是隐藏期间 ``task_table.width()`` 读到的是 100 —— 自检、
    ``layout_metrics()`` 与既有布局门禁（任务表宽度占比 ≥60%）全部读到错值。
    这里在栈尺寸变化后把**每一页**都对齐到栈矩形：隐藏页的几何就是它一旦显示
    会占的位置，读数是真值，而不是回归。
    """

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        rect = self.rect()
        for index in range(self.count()):
            page = self.widget(index)
            if page is not self.currentWidget():
                page.setGeometry(rect)


class BatchPickerDialog(QDialog):
    """「恢复批次」选择对话框（PySide6 风格，取代上游 tkinter 的 ``_BatchPickerDialog``）。

    纯展示 + 选择：候选清单由服务层 :func:`~app.services.downloader.profile_batch.find_unfinished`
    算好传进来，本类不读磁盘、不做判定。心跳仍新鲜的批次会在列表里标成
    「运行中」且不可选（恢复它等于重复下载）。
    """

    def __init__(self, candidates: list[Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BatchPickerDialog")
        self.setWindowTitle("恢复未完成批次")
        self.resize(760, 360)
        self._candidates = list(candidates)
        self.chosen: Any | None = None

        layout = QVBoxLayout(self)
        hint = QLabel(
            "选择要续跑的批次：已成功的条目会自动跳过，只重新提交剩余条目。", self
        )
        hint.setWordWrap(True)
        hint.setObjectName("PlaceholderHint")
        layout.addWidget(hint)

        self.list_widget = QTreeWidget(self)
        self.list_widget.setObjectName("BatchPickerList")
        self.list_widget.setColumnCount(3)
        self.list_widget.setHeaderLabels(("批次", "续跑 / 总计", "状态说明"))
        self.list_widget.setRootIsDecorated(False)
        self.list_widget.setAlternatingRowColors(True)
        for index, item in enumerate(self._candidates):
            node = QTreeWidgetItem(
                self.list_widget,
                [
                    str(getattr(item, "title", lambda: "")()),
                    f"{item.pending_count} / {item.batch.total}",
                    str(getattr(item, "detail", lambda: "")()),
                ],
            )
            node.setData(0, Qt.ItemDataRole.UserRole, index)
            if not item.resumable:
                # 运行中 / 无剩余：置灰且不可选，避免用户误点造成重复下载
                node.setDisabled(True)
        self.list_widget.resizeColumnToContents(0)
        self.list_widget.header().setStretchLastSection(True)
        self.list_widget.itemDoubleClicked.connect(lambda *_: self.accept())
        layout.addWidget(self.list_widget, 1)

        buttons = QHBoxLayout()
        self.count_label = QLabel(
            f"{sum(1 for c in self._candidates if c.resumable)} 个可恢复 / "
            f"共 {len(self._candidates)} 个候选",
            self,
        )
        self.count_label.setObjectName("BatchPickerCount")
        buttons.addWidget(self.count_label, 1)
        self.btn_cancel = QPushButton("取消", self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_resume = QPushButton("恢复选中批次", self)
        self.btn_resume.setObjectName("PrimaryButton")
        self.btn_resume.clicked.connect(self.accept)
        self.btn_resume.setEnabled(False)
        buttons.addWidget(self.btn_cancel, 0)
        buttons.addWidget(self.btn_resume, 0)
        layout.addLayout(buttons)

        self.list_widget.currentItemChanged.connect(self._on_current_changed)
        for index in range(self.list_widget.topLevelItemCount()):
            node = self.list_widget.topLevelItem(index)
            if not node.isDisabled():
                self.list_widget.setCurrentItem(node)
                break

    def _on_current_changed(self, current: QTreeWidgetItem | None, _previous: Any) -> None:
        usable = current is not None and not current.isDisabled()
        self.btn_resume.setEnabled(usable)

    def selected_candidate(self) -> Any | None:
        node = self.list_widget.currentItem()
        if node is None or node.isDisabled():
            return None
        index = node.data(0, Qt.ItemDataRole.UserRole)
        try:
            return self._candidates[int(index)]
        except (TypeError, ValueError, IndexError):
            return None

    def accept(self) -> None:  # noqa: D102 - 与 QDialog 同签名
        candidate = self.selected_candidate()
        if candidate is None:
            return
        self.chosen = candidate
        super().accept()


class DownloaderPage(QWidget):
    """下载中心（五类下载）。"""

    def __init__(
        self,
        service: DownloaderService | None = None,
        parent: QWidget | None = None,
        *,
        batch_manager: ProfileBatchManager | None = None,
        scanner_factory: Any | None = None,
        course_service: XiaoeService | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("DownloaderPage")
        self._logger = logging.getLogger("unifiedmedia.ui.downloader")
        self.service = service
        self._rows: dict[str, int] = {}
        self._dirty = False
        #: 设置服务（由 ``configure(settings=...)`` 注入）。未注入时为 None，
        #: ``_persist`` 直接跳过——测试 / 无上下文场景不该因为"没配置"报错。
        self._settings: Any | None = None
        #: 已完成任务的产物路径（task_id → final_path）。**不能挂到表格 item 的
        #: UserRole**：``_flush_table`` 每 200ms 用新 item 整行替换第 2/3/4 列，
        #: 挂在 item 上的自定义数据会跟着被抹掉，只能存成 Python 字典。
        self._final_paths: dict[str, str] = {}
        #: 本次（或最近一次）运行的日志文件绝对路径。GUI 的入口（「打开运行日志」
        #: 按钮 + 文件名标签）只读这里，不自己拼路径——路径的唯一来源是
        #: ``RunLogger``（``%LOCALAPPDATA%\UnifiedMedia\logs\run-*.log``）。
        self._last_run_log_path: str = ""
        # 主页批量：扫描结果 / 当前批次 / 后台线程
        self._scan_entries: list[MediaEntry] = []
        self._scan_thread: threading.Thread | None = None
        self._current_batch_id: str = ""
        self._scanner_factory = scanner_factory
        self._batch_manager = batch_manager
        # 扫描忙态 / 取消（服务层没有 cancel 签名，UI 侧用"丢弃迟到结果 + runner.cancel()"）
        self._scan_running = False
        self._scan_cancelled = False
        self._active_runner: Any | None = None
        self._show_profile_extras = False
        # ---- 抖音直链（内嵌浏览器换真实地址后再下载）-----------------------
        #: 懒创建：只有真的粘了抖音链接才初始化 WebEngine，避免拖慢启动
        self._douyin_grabber: Any | None = None
        #: 待抓取的抖音链接（grabber 单实例，串行处理）
        self._douyin_queue: list[str] = []
        self._douyin_busy = False
        # ---- 课程下载（小鹅通）------------------------------------------
        self._course_service = course_service
        self._course_catalog: XiaoeCatalog | None = None
        self._course_handle: Any | None = None
        self._course_scan_thread: threading.Thread | None = None
        self._course_scan_running = False
        self._course_scan_cancelled = False
        #: 失败小节（供「重试失败」）
        self._course_failed: list[XiaoeLesson] = []
        #: 课程任务表行索引（resource_id → 行号）
        self._course_rows: dict[str, int] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        self.header = SectionHeader(
            "下载中心",
            "视频 / 图片 / 主页批量 / 课程 / 格式转换 · 全部由服务层执行",
            self,
        )
        self.btn_pick_dir = QPushButton("下载目录…", self)
        self.btn_pick_dir.clicked.connect(self.pick_download_dir)
        self.header.add_trailing(self.btn_pick_dir)

        # 「打开下载目录」：**与任务状态无关**的入口——只要下载目录存在就能点。
        # 语义上和任务工具条里的「打开所在目录」不同：那个服务"某条任务的产物"
        # （``_final_paths`` 纯内存，重启后必然变灰，见 ``_open_folder_target``），
        # 这个服务"整个下载目录"。两者互不替代，谁也不改谁的判据。
        self.btn_open_download_dir = QPushButton("打开下载目录", self)
        self.btn_open_download_dir.setToolTip(
            "在文件管理器里打开下载目录（不需要先有下载任务）"
        )
        self.btn_open_download_dir.clicked.connect(self.open_download_dir)
        self.header.add_trailing(self.btn_open_download_dir)
        self._refresh_open_download_dir_button()
        root.addWidget(self.header)

        # ---- 页面主分隔：上=页签工作区(stretch 3) / 下=任务队列+日志(stretch 2)
        self.splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.splitter.setObjectName("DownloaderSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)
        self.tabs = self._build_tabs()
        self.splitter.addWidget(self.tabs)
        self.bottom_splitter = self._build_bottom_area()
        self.splitter.addWidget(self.bottom_splitter)
        self.splitter.setStretchFactor(0, TOP_STRETCH[0])
        self.splitter.setStretchFactor(1, TOP_STRETCH[1])
        self.splitter.setSizes(list(TOP_SIZES))
        root.addWidget(self.splitter, 1)

        self._bridge = _ServiceBridge(self)
        self._bridge.submitted.connect(self._on_submitted)
        self._bridge.progressed.connect(self._on_progressed)
        self._bridge.completed.connect(self._on_completed)
        self._bridge.failed.connect(self._on_failed)
        self._bridge.logged.connect(self._on_logged)
        self._bridge.scan_done.connect(self._on_scan_done)
        self._bridge.scan_failed.connect(self._on_scan_failed)
        self._bridge.scan_status.connect(self._on_scan_status)
        self._bridge.batch_changed.connect(self._on_batch_changed)
        self._bridge.course_scan_chapter.connect(self._on_course_scan_chapter)
        self._bridge.course_scan_done.connect(self._on_course_scan_done)
        self._bridge.course_scan_failed.connect(self._on_course_scan_failed)
        self._bridge.course_lesson_start.connect(self._on_course_lesson_start)
        self._bridge.course_lesson_done.connect(self._on_course_lesson_done)
        self._bridge.course_progress.connect(self._on_course_progress)
        self._bridge.course_finished.connect(self._on_course_finished)
        self._bind_service()
        self._bind_batch_manager()
        self._bind_course_service()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self._flush_table)
        self._refresh_timer.start()

        # 主页批量 / 课程的操作行"单行↔双行"重排：延后一拍再做，因为
        # ``resizeEvent`` 里子控件还是旧几何（Qt 先给父控件 resize、再走布局）。
        self._adaptive_rows_timer = QTimer(self)
        self._adaptive_rows_timer.setSingleShot(True)
        self._adaptive_rows_timer.setInterval(0)
        self._adaptive_rows_timer.timeout.connect(self._sync_adaptive_rows)

        # 折行后"页签内容最小宽"要重算，但布局缓存有时要到下一拍才干净
        # （``addWidget`` 换父布局是即时的，``QLayout`` 的 minimumSize 缓存不是）。
        # 所以再排一次延迟重算：第一次尽力、第二次兜底，幂等。
        self._pending_min_width_tab: int = -1
        self._min_width_timer = QTimer(self)
        self._min_width_timer.setSingleShot(True)
        self._min_width_timer.setInterval(0)
        self._min_width_timer.timeout.connect(self._flush_pending_min_width)

    # ---- 布局辅助 -------------------------------------------------------
    def _tab_root(self, hint: str) -> tuple[QWidget, QVBoxLayout]:
        """页签内容根（提示行 + 后续内容）。"""
        tab = QWidget(self)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        title = QLabel(hint, tab)
        title.setObjectName("PlaceholderHint")
        title.setWordWrap(True)
        outer.addWidget(title)
        return tab, outer

    def _field_grid(self) -> QGridLayout:
        """两列表单网格：标签列按文字取自然宽，输入列吃掉全部剩余宽度。

        只做两列是有意的：多列表单里一旦给某些列 ``setMaximumWidth``，
        QGridLayout 会把剩下的横向空间补给**没有 stretch 的标签列**
        （实测 4 列表单里标签列被撑到 608px，URL 输入框只剩 61%）。
        多控件横排改用 :meth:`_control_row`。
        """
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnMinimumWidth(0, 0)
        return grid

    @staticmethod
    def _field_label(text: str, parent: QWidget | None = None) -> QLabel:
        label = QLabel(text, parent)
        label.setObjectName("FieldLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        label.setMinimumWidth(0)
        return label

    @staticmethod
    def _grow(
        widget: QWidget,
        vertical: QSizePolicy.Policy = QSizePolicy.Policy.Fixed,
        max_width: int | None = None,
    ) -> QWidget:
        """让控件横向吃掉所有可用宽度（竖向由调用方决定）。

        ``max_width``：下拉框/数值框这类"内容定长"的控件给个上限，避免被拉成一条长条。
        注意：带 ``max_width`` 的控件不要直接放进多列 ``QGridLayout`` 的靠前单元格
        （会连带撑大标签列），用 :meth:`_control_row` 包一层。
        """
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, vertical)
        widget.setMinimumWidth(0)
        if max_width is not None:
            widget.setMaximumWidth(int(max_width))
        return widget

    def _control_row(self, *widgets: QWidget, stretch_last: bool = False) -> QWidget:
        """把若干控件横排成一行（末尾留白，或让最后一个控件吃掉剩余宽度）。

        Args:
            widgets: 依序横排的控件（标签、下拉框、复选框…）。
            stretch_last: True = 最后一个控件拉伸填满（如长输入框）；
                False = 末尾加 ``stretch``，控件保持自然宽度、左对齐。
        """
        holder = QWidget(self)
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        total = len(widgets)
        for index, widget in enumerate(widgets):
            layout.addWidget(widget, 1 if (stretch_last and index == total - 1) else 0)
        if not stretch_last:
            layout.addStretch(1)
        return holder

    def _row(self, *widgets: QWidget, spacing: int = 8) -> QWidget:
        """一排控件（保留的旧辅助名，内部转到 :meth:`_control_row`）。"""
        holder = self._control_row(*widgets)
        holder.layout().setSpacing(spacing)
        return holder

    def _wrap(self, layout) -> QWidget:  # noqa: ANN001
        holder = QWidget(self)
        holder.setLayout(layout)
        return holder

    # ---- 页签工作区 -----------------------------------------------------
    def _build_tabs(self) -> QTabWidget:
        tabs = QTabWidget(self)
        tabs.setObjectName("DownloadTabs")
        tabs.setMinimumWidth(0)
        # ★ 缺陷 4：页签必须"优先拿高度"且自身可压缩（否则窄窗口下 QTabWidget
        #   只剩 ~87px，表单只露出约 4 行）。
        tabs.setMinimumHeight(TABS_MIN_HEIGHT)
        tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        for builder, title in (
            (self._build_video_tab, "视频下载"),
            (self._build_image_tab, "图片下载"),
            (self._build_profile_tab, "主页批量"),
            (self._build_course_tab, "课程下载"),
            (self._build_convert_tab, "格式转换"),
        ):
            tabs.addTab(self._wrap_tab_in_scroll(builder()), title)
        tabs.currentChanged.connect(self._on_tab_changed)
        return tabs

    def _on_tab_changed(self, index: int) -> None:
        """切到课程页签时重算三栏比例（那时控件才有真实宽度）。"""
        if 0 <= index < self.tabs.count() and self.tabs.tabText(index) == "课程下载":
            QTimer.singleShot(0, self._resize_course_panes)

    def _wrap_tab_in_scroll(self, content: QWidget) -> ResponsiveScrollArea:
        """页签内容包进"内容跟随视口铺满"的纵向滚动区（见 ResponsiveScrollArea）。"""
        area = ResponsiveScrollArea(
            self, minimum_height=TAB_SCROLL_MIN_HEIGHT, object_name="TabScroll"
        )
        area.setWidget(content)
        return area

    # ---- 页签 1：视频下载 -----------------------------------------------
    def _build_video_tab(self) -> QWidget:
        tab, outer = self._tab_root(
            "粘贴一个或多个视频链接（每行一个）——链接框会随窗口一起变宽。"
            "下载完成后会返回后处理后的真实文件路径。"
        )
        grid = self._field_grid()

        self.inline_error = QLabel("", tab)
        self.inline_error.setObjectName("InlineError")
        self.inline_error.setStyleSheet("color: #ef4444;")
        self.inline_error.setWordWrap(True)
        self.inline_error.setVisible(False)

        self.video_urls = QPlainTextEdit(tab)
        self.video_urls.setPlaceholderText("https://…  （每行一个）")
        self.video_urls.setMinimumHeight(VIDEO_URLS_MIN_HEIGHT)
        # 封顶：否则页签内容自然高度 352px > 720p 的页签视口 262px，主按钮掉到视口外
        self.video_urls.setMaximumHeight(VIDEO_URLS_MAX_HEIGHT)
        self._grow(self.video_urls, QSizePolicy.Policy.Expanding)

        self.video_quality = QComboBox(tab)
        self.video_quality.addItems(list(QUALITY_FORMAT_SELECTORS.keys()))
        self._grow(self.video_quality, max_width=260)

        self.video_concurrency = QSpinBox(tab)
        self.video_concurrency.setRange(1, 8)
        self.video_concurrency.setValue(int(self._concurrency))
        self.video_concurrency.setSuffix(" 路")
        self.video_concurrency.setToolTip("同时下载的任务数（1~8）")
        self._grow(self.video_concurrency, max_width=120)

        self.video_thumb = QCheckBox("缩略图", tab)
        self.video_meta = QCheckBox("元数据 JSON", tab)
        self.video_subs = QCheckBox("字幕文件", tab)

        self.btn_start_video = QPushButton("开始下载", tab)
        self.btn_start_video.setObjectName("PrimaryButton")
        self.btn_start_video.clicked.connect(self.start_video_downloads)

        # 「智能下载」：不用先想清楚是视频还是图片，服务层判类型、猜错自动换类型重试。
        # 样式上不跟「开始下载」抢实心蓝（PrimaryButton 是 #2563eb 填充，两个并排太重），
        # 走默认白底描边；「开始下载」保持原样。
        self.btn_smart = QPushButton("智能下载", tab)
        self.btn_smart.setToolTip("自动识别链接是视频还是图片；猜错会自动换类型重试一次")
        self.btn_smart.clicked.connect(self.start_smart_downloads)

        quality_row = self._control_row(
            self.video_quality,
            self._field_label("并发", tab),
            self.video_concurrency,
        )
        checks_row = self._control_row(self.video_thumb, self.video_meta, self.video_subs)
        # 主操作行：塞进已有的第 4 行（不新增网格行——本页签有硬高度上限，
        # 多一行就会把主按钮顶出 720p 视口，见 VIDEO_URLS_MAX_HEIGHT 的注释）。
        # stretch_last=True：让「开始下载」吃掉剩余宽度，保持它原来占满整格的观感。
        actions_row = self._control_row(
            self.btn_smart, self.btn_start_video, stretch_last=True
        )

        grid.addWidget(self._field_label("链接", tab), 0, 0)
        grid.addWidget(self.video_urls, 0, 1)
        grid.addWidget(self.inline_error, 1, 1)
        grid.addWidget(self._field_label("画质", tab), 2, 0)
        grid.addWidget(quality_row, 2, 1)
        grid.addWidget(self._field_label("附带", tab), 3, 0)
        grid.addWidget(checks_row, 3, 1)
        grid.addWidget(actions_row, 4, 1)
        grid.setRowStretch(0, 1)
        outer.addLayout(grid, 1)
        return tab

    # ---- 页签 2：图片下载 -----------------------------------------------
    def _build_image_tab(self) -> QWidget:
        tab, outer = self._tab_root(
            "图片下载：直链图片 / 图集页 / 作品页都可以（HTML 页面会自动抽图并按清晰度择优）。"
            "站点需要登录态时再配 cookies.txt。"
        )
        grid = self._field_grid()

        self.image_urls = QPlainTextEdit(tab)
        self.image_urls.setPlaceholderText("图片直链或图集 / 作品页 URL（每行一个）")
        self.image_urls.setMinimumHeight(VIDEO_URLS_MIN_HEIGHT)
        self.image_urls.setMaximumHeight(VIDEO_URLS_MAX_HEIGHT)
        self._grow(self.image_urls, QSizePolicy.Policy.Expanding)

        self.image_concurrency = QSpinBox(tab)
        self.image_concurrency.setRange(1, 16)
        self.image_concurrency.setValue(4)
        self.image_concurrency.setSuffix(" 张")
        self.image_concurrency.setToolTip("同时下载的图片张数（不是链接数）")
        self._grow(self.image_concurrency, max_width=120)

        self.image_per_folder = QCheckBox("每链接独立子目录", tab)
        self.image_per_folder.setChecked(True)

        self.image_min_size = QSpinBox(tab)
        self.image_min_size.setRange(0, 8192)
        self.image_min_size.setValue(0)
        self.image_min_size.setSingleStep(64)
        self.image_min_size.setSpecialValueText("不限")
        self.image_min_size.setSuffix(" px")
        self.image_min_size.setToolTip("宽和高都必须 >= 该值；0 表示不过滤")
        self._grow(self.image_min_size, max_width=140)

        self.image_result_label = QLabel("结果：0 张", tab)
        self.image_result_label.setObjectName("ImageResultCount")

        self.btn_start_image = QPushButton("开始下载图片", tab)
        self.btn_start_image.clicked.connect(self.start_image_downloads)

        params_row = self._control_row(
            self.image_concurrency,
            self._field_label("组织方式", tab),
            self.image_per_folder,
            self._field_label("最小尺寸", tab),
            self.image_min_size,
            self._field_label("结果", tab),
            self.image_result_label,
        )

        grid.addWidget(self._field_label("链接", tab), 0, 0)
        grid.addWidget(self.image_urls, 0, 1)
        grid.addWidget(self._field_label("参数", tab), 1, 0)
        grid.addWidget(params_row, 1, 1)
        grid.addWidget(self.btn_start_image, 2, 1)
        grid.setRowStretch(0, 1)
        outer.addLayout(grid, 1)
        return tab

    # ---- 页签 3：主页批量（重点：大表格 + 扫描统计）----------------------
    def _build_profile_tab(self) -> QWidget:
        tab, outer = self._tab_root(
            "主页/频道批量：先扫描条目，再按勾选下载（扫描走 yt-dlp --flat-playlist）。"
        )

        self.profile_url = QLineEdit(tab)
        self.profile_url.setPlaceholderText("频道 / 主页 / 合集 URL（可粘 @handle）")
        self._grow(self.profile_url)

        self.btn_scan_profile = QPushButton("扫描条目", tab)
        self.btn_scan_profile.clicked.connect(self.scan_profile)

        self.btn_cancel_scan = QPushButton("取消扫描", tab)
        self.btn_cancel_scan.setEnabled(False)
        self.btn_cancel_scan.clicked.connect(self.cancel_scan)

        self.profile_busy = QProgressBar(tab)
        self.profile_busy.setRange(0, 0)          # 忙碌态（不确定进度）
        self.profile_busy.setTextVisible(False)
        self.profile_busy.setMaximumWidth(96)
        self.profile_busy.setMinimumWidth(0)
        self.profile_busy.setVisible(False)

        self.profile_busy_label = QLabel("", tab)
        self.profile_busy_label.setObjectName("PlaceholderHint")
        self.profile_busy_label.setVisible(False)

        # 主页 URL 吃掉整行剩余宽度；扫描/取消/忙碌态保持自然宽度。
        # 注意不能加尾部 stretch：那样 URL 会和留白平分，宽度掉到视口的 ~40%。
        url_row = QWidget(tab)
        url_layout = QHBoxLayout(url_row)
        url_layout.setContentsMargins(0, 0, 0, 0)
        url_layout.setSpacing(8)
        url_layout.addWidget(self._field_label("主页", tab), 0)
        url_layout.addWidget(self.profile_url, 1)
        url_layout.addWidget(self.btn_scan_profile, 0)
        url_layout.addWidget(self.btn_cancel_scan, 0)
        url_layout.addWidget(self.profile_busy, 0)
        url_layout.addWidget(self.profile_busy_label, 0)
        outer.addWidget(url_row)

        self.profile_limit = QSpinBox(tab)
        self.profile_limit.setRange(0, 500)
        self.profile_limit.setValue(0)
        self.profile_limit.setSpecialValueText("不限")
        self._grow(self.profile_limit, max_width=120)

        self.profile_order = QComboBox(tab)
        for key in ORDER_CHOICES:
            self.profile_order.addItem(ORDER_LABELS[key], key)
        self._grow(self.profile_order, max_width=200)

        self.profile_since = QLineEdit(tab)
        self.profile_since.setPlaceholderText("YYYY-MM-DD（留空表示不限）")
        self._grow(self.profile_since, max_width=220)

        params_row = self._control_row(
            self._field_label("最多条数", tab),
            self.profile_limit,
            self._field_label("排序", tab),
            self.profile_order,
            self._field_label("起始日期", tab),
            self.profile_since,
        )
        outer.addWidget(params_row)

        self.profile_table = AdaptiveTable(
            PROFILE_COLUMNS,
            tab,
            stretch_column=1,
            min_visible_rows=PROFILE_TABLE_MIN_ROWS,
            object_name="ProfileScanTable",
        )
        self.profile_table.setMinimumWidth(0)
        self.profile_table.itemChanged.connect(self._on_profile_item_changed)
        outer.addWidget(self.profile_table, 1)

        self.profile_stats_label = QLabel("已扫描 0 条 · 已选 0 条 · 总时长 --", tab)
        self.profile_stats_label.setObjectName("ProfileScanStats")
        # 统计标签是这一行里最宽、也最"可让位"的一项：忽略它的 sizeHint 之后，
        # 窄窗口下它先让出宽度（700 窗口实测 325 → 0），操作按钮保持自然宽度不被裁切。
        self.profile_stats_label.setMinimumWidth(0)
        self.profile_stats_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.profile_select_all = QCheckBox("全选", tab)
        self.profile_select_all.setChecked(True)
        self.profile_select_all.toggled.connect(self._on_select_all_toggled)
        self.btn_invert_selection = QPushButton("反选", tab)
        self.btn_invert_selection.clicked.connect(self._invert_selection)
        self.btn_clear_selection = QPushButton("清空选择", tab)
        self.btn_clear_selection.clicked.connect(self._clear_selection)

        self.btn_start_profile = QPushButton("下载选中", tab)
        self.btn_start_profile.setObjectName("PrimaryButton")
        self.btn_start_profile.clicked.connect(self.start_profile_downloads)
        self.btn_cancel_batch = QPushButton("取消整批", tab)
        self.btn_cancel_batch.clicked.connect(self.cancel_profile_batch)
        # 恢复批次：只提交「上次没跑完的剩余条目」，已成功的一律跳过
        self.btn_resume_batch = QPushButton("恢复批次…", tab)
        self.btn_resume_batch.setObjectName("ResumeBatchButton")
        self.btn_resume_batch.setToolTip(
            "从历史批次里挑一个未跑完的，只重跑剩余条目（已成功的不重复下载）"
        )
        self.btn_resume_batch.clicked.connect(self.resume_profile_batch)
        self.profile_extra_columns = QCheckBox("显示 ID/URL 列", tab)
        self.profile_extra_columns.toggled.connect(self._set_profile_extra_columns)

        action_row = QWidget(tab)
        action_layout = QHBoxLayout(action_row)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(8)
        action_layout.addWidget(self.profile_stats_label, 1)
        for widget in (
            self.profile_select_all,
            self.btn_invert_selection,
            self.btn_clear_selection,
            self.btn_start_profile,
            self.btn_resume_batch,
            self.btn_cancel_batch,
            self.profile_extra_columns,
        ):
            action_layout.addWidget(widget, 0)
        self.profile_actions_row = action_row
        self.profile_actions_layout = action_layout

        # 窄宽度下把这三个"次要操作"折到第二行（同一批控件，只换父布局；
        # 见 ``_apply_profile_action_rows``）。宽窗口下这一行是隐藏的空行，
        # 布局与 1.5.x 完全一致。
        extra_row = QWidget(tab)
        extra_layout = QHBoxLayout(extra_row)
        extra_layout.setContentsMargins(0, 0, 0, 0)
        extra_layout.setSpacing(8)
        extra_row.setVisible(False)
        self.profile_actions_extra_row = extra_row
        self.profile_actions_extra_layout = extra_layout
        self._profile_actions_two_rows = False

        outer.addWidget(action_row)
        outer.addWidget(extra_row)

        self.profile_result = QPlainTextEdit(tab)
        self.profile_result.setReadOnly(True)
        self.profile_result.setMaximumHeight(46)
        self.profile_result.setPlainText("尚未扫描。填好主页链接后点「扫描条目」。")

        self.profile_batch_label = QLabel("批次：无", tab)
        self.profile_batch_label.setObjectName("ProfileBatchStatus")
        self.profile_batch_label.setWordWrap(True)

        status_row = QWidget(tab)
        status_layout = QHBoxLayout(status_row)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(8)
        status_layout.addWidget(self.profile_result, 3)
        status_layout.addWidget(self.profile_batch_label, 2)
        outer.addWidget(status_row)
        return tab

    # ---- 页签 4：课程下载（小鹅通，三栏：左目录 / 中勾选 / 下任务+日志）----
    def _build_course_tab(self) -> QWidget:
        tab, outer = self._tab_root(
            "课程下载（小鹅通）：先扫描目录再勾选小节；仅限本人已购、仅供离线观看。"
        )

        # ---- 顶部：课程 URL + 扫描控制 ----
        self.course_url = QLineEdit(tab)
        self.course_url.setPlaceholderText(
            "课程详情页 URL（形如 https://<机构域名>/p/course/ecourse/course_xxxx?app_id=…）"
        )
        self._grow(self.course_url)

        self.btn_course_scan = QPushButton("扫描目录", tab)
        self.btn_course_scan.setObjectName("PrimaryButton")
        self.btn_course_scan.clicked.connect(self.scan_course)

        self.btn_course_stop = QPushButton("停止扫描", tab)
        self.btn_course_stop.setEnabled(False)
        self.btn_course_stop.clicked.connect(self.cancel_course_scan)

        self.course_scan_progress = QProgressBar(tab)
        self.course_scan_progress.setRange(0, 100)
        self.course_scan_progress.setValue(0)
        self.course_scan_progress.setMaximumWidth(140)
        self.course_scan_progress.setTextVisible(True)
        self.course_scan_progress.setVisible(False)

        url_row = QWidget(tab)
        url_layout = QHBoxLayout(url_row)
        url_layout.setContentsMargins(0, 0, 0, 0)
        url_layout.setSpacing(8)
        url_layout.addWidget(self._field_label("课程", tab), 0)
        url_layout.addWidget(self.course_url, 1)
        url_layout.addWidget(self.btn_course_scan, 0)
        url_layout.addWidget(self.btn_course_stop, 0)
        url_layout.addWidget(self.course_scan_progress, 0)
        outer.addWidget(url_row)

        # ---- 保存目录 / 范围 / 速度（合并成一行，给三栏多留 30px 高度）----
        self.course_dir_label = QLabel("", tab)
        self.course_dir_label.setObjectName("PlaceholderHint")
        self.course_dir_label.setWordWrap(False)
        self.course_dir_label.setMinimumWidth(120)
        # 下载目录是**用户自定义的任意长度**路径：不能让它决定整页最小宽。
        # 实测默认目录（C:\Users\...\Downloads）已让这一行自然最小宽 686px，
        # 而 900 窗口的页签视口只有 650px → 整个「课程下载」页签出现横向滚动条。
        # 改成可收缩（保留 120px 兜底），完整路径放到 tooltip 里仍可核对。
        self.course_dir_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.btn_course_dir = QPushButton("选择目录…", tab)
        self.btn_course_dir.clicked.connect(self.pick_download_dir)

        self.course_scope = QComboBox(tab)
        self.course_scope.addItems(list(COURSE_SCOPE_CHOICES))
        self._grow(self.course_scope, max_width=180)

        self.course_speed = QComboBox(tab)
        for preset in SPEED_PRESETS:
            self.course_speed.addItem(preset.label, preset.label)
        self.course_speed.setCurrentText(DEFAULT_SPEED_LABEL)
        self._grow(self.course_speed, max_width=200)
        self.course_speed.currentIndexChanged.connect(self._update_course_speed_hint)

        self.course_skip_downloaded = QCheckBox("跳过已下载", tab)
        self.course_skip_downloaded.setChecked(True)

        # 「范围 / 速度 / 跳过已下载」拿在手里：窄宽度下它们要整组折到第二行
        # （见 ``_apply_course_param_rows``），所以标签也要有引用。
        self.course_scope_label = self._field_label("范围", tab)
        self.course_speed_label = self._field_label("速度", tab)

        params_row = QWidget(tab)
        params_layout = QHBoxLayout(params_row)
        params_layout.setContentsMargins(0, 0, 0, 0)
        params_layout.setSpacing(8)
        params_layout.addWidget(self._field_label("保存到", tab), 0)
        params_layout.addWidget(self.course_dir_label, 1)
        params_layout.addWidget(self.btn_course_dir, 0)
        params_layout.addSpacing(6)
        params_layout.addWidget(self.course_scope_label, 0)
        params_layout.addWidget(self.course_scope, 0)
        params_layout.addWidget(self.course_speed_label, 0)
        params_layout.addWidget(self.course_speed, 0)
        params_layout.addWidget(self.course_skip_downloaded, 0)
        self.course_params_row = params_row
        self.course_params_layout = params_layout
        self._course_params_two_rows = False

        # 窄宽度下的第二行（宽窗口下隐藏、零高度，布局与 1.5.x 一致）
        course_extra_row = QWidget(tab)
        course_extra_layout = QHBoxLayout(course_extra_row)
        course_extra_layout.setContentsMargins(0, 0, 0, 0)
        course_extra_layout.setSpacing(8)
        course_extra_row.setVisible(False)
        self.course_params_extra_row = course_extra_row
        self.course_params_extra_layout = course_extra_layout

        outer.addWidget(params_row)
        outer.addWidget(course_extra_row)

        self.course_speed_hint = QLabel("", tab)
        self.course_speed_hint.setObjectName("PlaceholderHint")
        self.course_speed_hint.setWordWrap(True)
        outer.addWidget(self.course_speed_hint)

        # 一次性合规确认（P6）：未勾选不允许扫描/下载；勾选后本次会话保持
        self.course_confirm = QCheckBox(
            "我确认对该课程有访问权，且仅作个人离线观看（课程产物会入库，不对外分发）", tab
        )
        outer.addWidget(self.course_confirm)

        # ---- 三栏：左（课程信息+目录）| 中（勾选表）→ 上；下（任务+日志）----
        self.course_splitter = QSplitter(Qt.Orientation.Horizontal, tab)
        self.course_splitter.setObjectName("CourseSplitter")
        self.course_splitter.setChildrenCollapsible(False)
        self.course_splitter.setHandleWidth(6)
        self.course_left_panel = self._build_course_left_panel()
        self.course_center_panel = self._build_course_center_panel()
        self.course_splitter.addWidget(self.course_left_panel)
        self.course_splitter.addWidget(self.course_center_panel)
        self.course_splitter.setStretchFactor(0, 2)
        self.course_splitter.setStretchFactor(1, 3)
        self.course_splitter.setSizes([320, 640])
        self.course_splitter.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored
        )

        self.course_bottom_panel = self._build_course_bottom_panel()
        self.course_panes = QSplitter(Qt.Orientation.Vertical, tab)
        self.course_panes.setObjectName("CoursePanes")
        self.course_panes.setChildrenCollapsible(False)
        self.course_panes.setHandleWidth(6)
        self.course_panes.setMinimumHeight(
            COURSE_PANE_MIN_HEIGHT + COURSE_BOTTOM_MIN_HEIGHT
        )
        self.course_panes.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored
        )
        self.course_panes.addWidget(self.course_splitter)
        self.course_panes.addWidget(self.course_bottom_panel)
        self.course_panes.setStretchFactor(0, 3)
        self.course_panes.setStretchFactor(1, 2)
        self.course_panes.setSizes([360, 220])
        outer.addWidget(self.course_panes, 1)

        self._update_course_dir_label()
        self._update_course_speed_hint()
        return tab

    def _build_course_left_panel(self) -> QWidget:
        """左栏：课程信息 + 目录树（只展示，不可勾选）。"""
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        frame.setMinimumWidth(COURSE_LEFT_MIN_WIDTH)
        frame.setMinimumHeight(COURSE_PANE_MIN_HEIGHT)
        frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        caption = QLabel("课程信息 / 目录", frame)
        caption.setObjectName("SectionTitle")
        self.course_info = QLabel("尚未扫描课程。", frame)
        self.course_info.setObjectName("CourseInfoLabel")
        self.course_info.setWordWrap(True)

        self.course_tree = QTreeWidget(frame)
        self.course_tree.setObjectName("CourseCatalogTree")
        self.course_tree.setHeaderLabels(["章节 / 小节"])
        self.course_tree.setMinimumWidth(0)
        self.course_tree.setAlternatingRowColors(True)

        layout.addWidget(caption)
        layout.addWidget(self.course_info)
        layout.addWidget(self.course_tree, 1)
        return frame

    def _build_course_center_panel(self) -> QWidget:
        """中栏：小节勾选表 + 选择工具条 + 提交按钮。"""
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        frame.setMinimumWidth(COURSE_CENTER_MIN_WIDTH)
        frame.setMinimumHeight(COURSE_PANE_MIN_HEIGHT)
        frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        self.course_stats = QLabel("已选 0 / 共 0 小节", frame)
        self.course_stats.setObjectName("CourseSelectionStats")
        caption = QLabel("小节（勾选要下载的内容）", frame)
        caption.setObjectName("SectionTitle")

        head_row = QWidget(frame)
        head_layout = QHBoxLayout(head_row)
        head_layout.setContentsMargins(0, 0, 0, 0)
        head_layout.setSpacing(8)
        head_layout.addWidget(caption, 0)
        head_layout.addWidget(self.course_stats, 1)

        self.btn_course_select_all = QPushButton("全选", frame)
        self.btn_course_select_all.clicked.connect(lambda: self.select_all_course(True))
        self.btn_course_select_none = QPushButton("全不选", frame)
        self.btn_course_select_none.clicked.connect(lambda: self.select_all_course(False))
        self.btn_course_invert = QPushButton("反选", frame)
        self.btn_course_invert.clicked.connect(self.invert_course_selection)
        self.btn_course_only_video = QPushButton("只选视频", frame)
        self.btn_course_only_video.clicked.connect(self.select_course_videos)
        self.btn_course_only_document = QPushButton("只选文档", frame)
        self.btn_course_only_document.clicked.connect(self.select_course_documents)
        self.btn_course_only_new = QPushButton("只选未下载", frame)
        self.btn_course_only_new.clicked.connect(self.select_course_undownloaded)

        select_row = QWidget(frame)
        select_layout = QHBoxLayout(select_row)
        select_layout.setContentsMargins(0, 0, 0, 0)
        select_layout.setSpacing(6)
        for button in (
            self.btn_course_select_all,
            self.btn_course_select_none,
            self.btn_course_invert,
            self.btn_course_only_video,
            self.btn_course_only_document,
            self.btn_course_only_new,
        ):
            select_layout.addWidget(button, 0)
        select_layout.addStretch(1)

        self.course_table = QTreeWidget(frame)
        self.course_table.setObjectName("CourseLessonTree")
        self.course_table.setHeaderLabels(list(COURSE_COLUMNS))
        self.course_table.setRootIsDecorated(False)
        self.course_table.setAlternatingRowColors(True)
        self.course_table.setMinimumWidth(0)
        self.course_table.itemChanged.connect(self._on_course_item_changed)

        self.btn_start_course = QPushButton("开始下载选中", frame)
        self.btn_start_course.setObjectName("PrimaryButton")
        self.btn_start_course.clicked.connect(self.start_course_downloads)
        self.btn_course_cancel = QPushButton("取消下载", frame)
        self.btn_course_cancel.setEnabled(False)
        self.btn_course_cancel.clicked.connect(self.cancel_course_downloads)
        self.btn_course_retry = QPushButton("重试失败", frame)
        self.btn_course_retry.setEnabled(False)
        self.btn_course_retry.clicked.connect(self.retry_course_downloads)

        action_row = QWidget(frame)
        action_layout = QHBoxLayout(action_row)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(8)
        action_layout.addWidget(self.btn_start_course, 0)
        action_layout.addWidget(self.btn_course_cancel, 0)
        action_layout.addWidget(self.btn_course_retry, 0)
        action_layout.addStretch(1)

        layout.addWidget(head_row)
        # 选择工具条包进横向滚动区：窄窗口下按钮保持自然宽度（不被压到 < minimumSizeHint）
        layout.addWidget(self._wrap_in_scroll(select_row, height=38))
        layout.addWidget(self.course_table, 1)
        layout.addWidget(action_row)
        return frame

    def _build_course_bottom_panel(self) -> QWidget:
        """下栏：整体进度 + 课程任务队列 + 逐行日志。"""
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        frame.setMinimumWidth(0)
        frame.setMinimumHeight(COURSE_BOTTOM_MIN_HEIGHT)
        frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        caption = QLabel("任务队列 / 日志", frame)
        caption.setObjectName("SectionTitle")
        self.course_counts = QLabel("成功 0 / 失败 0 / 跳过 0", frame)
        self.course_counts.setObjectName("CourseCounts")

        head_row = QWidget(frame)
        head_layout = QHBoxLayout(head_row)
        head_layout.setContentsMargins(0, 0, 0, 0)
        head_layout.setSpacing(8)
        head_layout.addWidget(caption, 0)
        head_layout.addWidget(self.course_counts, 1)

        self.course_progress = QProgressBar(frame)
        self.course_progress.setObjectName("CourseProgress")
        self.course_progress.setRange(0, 100)
        self.course_progress.setValue(0)
        self.course_progress.setTextVisible(True)

        self.course_task_table = AdaptiveTable(
            COURSE_TASK_COLUMNS,
            frame,
            stretch_column=4,
            min_visible_rows=3,
            object_name="CourseTaskTable",
        )
        self.course_task_table.setMinimumWidth(0)

        self.course_log = QPlainTextEdit(frame)
        self.course_log.setObjectName("CourseLog")
        self.course_log.setReadOnly(True)
        self.course_log.setMinimumWidth(COURSE_LOG_MIN_WIDTH)

        # 任务表与日志**左右并排**：820px 高窗口下页签只分到 ~424px，
        # 上下叠会让日志只剩 21px（一行）。并排后两者共享同一份高度。
        self.course_bottom_splitter = QSplitter(Qt.Orientation.Horizontal, frame)
        self.course_bottom_splitter.setObjectName("CourseBottomSplitter")
        self.course_bottom_splitter.setChildrenCollapsible(False)
        self.course_bottom_splitter.setHandleWidth(6)
        self.course_bottom_splitter.addWidget(self.course_task_table)
        self.course_bottom_splitter.addWidget(self.course_log)
        self.course_bottom_splitter.setStretchFactor(0, 3)
        self.course_bottom_splitter.setStretchFactor(1, 2)
        self.course_bottom_splitter.setSizes([760, 320])

        layout.addWidget(head_row)
        layout.addWidget(self.course_progress)
        layout.addWidget(self.course_bottom_splitter, 1)
        return frame

    # ---- 页签 5：格式转换 -----------------------------------------------
    def _build_convert_tab(self) -> QWidget:
        tab, outer = self._tab_root(
            "格式转换：把源文件转成 H.264 8bit + AAC-LC（兼容短视频平台上传与 PR 导入）。"
        )
        grid = self._field_grid()

        self.convert_source = QLineEdit(tab)
        self.convert_source.setPlaceholderText("源文件路径")
        self._grow(self.convert_source)

        btn_pick = QPushButton("选择文件…", tab)
        btn_pick.clicked.connect(self.pick_convert_source)

        self.convert_target = QLineEdit(tab)
        self.convert_target.setPlaceholderText("输出文件路径（默认同名 _pr.mp4）")
        self._grow(self.convert_target)

        # ★ 转换目标：默认「PR 兼容版」= 1.5.2 的老命令，逐字未改；
        # 选「短视频上传」才加 bt709 SDR 标签。以前这里是**写死 PR**、profile 参数
        # 从 UI 一路传不出去，shortvideo 分支等于不存在（N5 假 PASS 的根因）。
        self.convert_profile = QComboBox(tab)
        self.convert_profile.addItem("PR 兼容版（H.264 8bit + AAC，默认）", "pr")
        self.convert_profile.addItem("短视频上传（额外标 bt709 SDR）", "shortvideo")
        self.convert_profile.setCurrentIndex(0)
        self.convert_profile.setToolTip(
            "PR 兼容版：与旧版完全相同的命令；\n"
            "短视频上传：同样 H.264/AAC，但显式标 bt709——平台只收 SDR，"
            "源若带 HDR 元数据，不标会上传后发灰或转码失败。"
        )

        self.btn_start_convert = QPushButton("开始转换", tab)
        self.btn_start_convert.clicked.connect(self.start_convert)

        source_row = self._control_row(self.convert_source, btn_pick, stretch_last=False)
        source_row.layout().setStretch(0, 1)
        source_row.layout().setStretch(2, 0)   # 取消尾部留白，让源文件框吃掉整行

        grid.addWidget(self._field_label("源文件", tab), 0, 0)
        grid.addWidget(source_row, 0, 1)
        grid.addWidget(self._field_label("输出", tab), 1, 0)
        grid.addWidget(self.convert_target, 1, 1)
        grid.addWidget(self._field_label("转换目标", tab), 2, 0)
        grid.addWidget(self.convert_profile, 2, 1)
        grid.addWidget(self.btn_start_convert, 3, 1)
        grid.setRowStretch(4, 1)
        outer.addLayout(grid, 1)
        return tab

    # ---- 下半区：任务队列 | 运行日志 -------------------------------------
    def _build_bottom_area(self) -> QSplitter:
        """任务队列与日志**左右并排**（stretch 3:2，可拖动）。

        为什么不是上下叠：纵向叠时三块内容（页签 / 任务表 / 日志）要分同一份高度，
        1.0.0 实测页签只剩 212px、日志只剩 86px。左右并排后同一份高度同时喂饱
        任务表与日志，页签区还能多拿 130px。
        """
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setObjectName("DownloaderBottomSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(6)
        self.task_panel = self._build_task_panel()
        self.log_panel = self._build_log_panel()
        splitter.addWidget(self.task_panel)
        splitter.addWidget(self.log_panel)
        splitter.setStretchFactor(0, BOTTOM_STRETCH[0])
        splitter.setStretchFactor(1, BOTTOM_STRETCH[1])
        splitter.setSizes(list(BOTTOM_SIZES))
        return splitter

    def _build_task_panel(self) -> QWidget:
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        frame.setMinimumWidth(0)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        caption = QLabel("任务队列", frame)
        caption.setObjectName("SectionTitle")
        row.addWidget(caption)
        row.addStretch(1)
        self.task_toolbar_caption = caption

        self.overall_progress = QProgressBar(frame)
        self.overall_progress.setRange(0, 100)
        # 用"上限 + 可拉伸"而不是 setFixedWidth：固定宽会把任务面板的最小宽度顶高
        # （页面最小宽度直接进 workbench splitter 的预算，见 test_player_width）
        self.overall_progress.setMaximumWidth(96)
        self.overall_progress.setMinimumWidth(0)
        self.overall_progress.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.overall_progress.setTextVisible(False)
        self.overall_progress.setVisible(False)
        row.addWidget(self.overall_progress)

        self.btn_cancel = QPushButton("取消", frame)
        self.btn_cancel.setMinimumWidth(52)
        self.btn_cancel.clicked.connect(self.cancel_selected)
        row.addWidget(self.btn_cancel)

        self.btn_cancel_all = QPushButton("全取消", frame)
        self.btn_cancel_all.setMinimumWidth(62)
        self.btn_cancel_all.clicked.connect(self.cancel_all)
        row.addWidget(self.btn_cancel_all)

        # 「打开所在目录」：有选中行时作用于该行，没有选中行时作用于最近完成的
        # 那一个（初始禁用，判据见 ``_open_folder_target``）。
        self.btn_open_folder = QPushButton("打开所在目录", frame)
        self.btn_open_folder.setMinimumWidth(98)
        self.btn_open_folder.setToolTip(
            "打开选中任务所在的目录；没有选中任何行时，打开最近完成的那一个"
        )
        self.btn_open_folder.setEnabled(False)
        self.btn_open_folder.clicked.connect(self.open_task_folder)
        row.addWidget(self.btn_open_folder)

        # ★ 1.6.0 真机 150% DPI 实测（缺陷 C）：三个按钮的最小宽写死 52/62/98，
        # 而 QSS 的 ``padding: 6px 14px`` 让「打开所在目录」的自然宽是 108
        # （150% DPI 162）—— 布局把按钮压到最小宽以下，右边框与圆角画不出来
        # （1320 双栏、视口 415 时右缘少 15px）。两处一起修：
        # ① ``_sync_task_toolbar_buttons`` 把最小宽同步到实测自然宽（文字永远完整）；
        # ② 一行塞不下时把「打开所在目录」折到第二行（``_apply_task_toolbar_rows``），
        #    **不靠横向滚动条**——那条 1px 贯穿线就是它。
        self.task_toolbar_row = self._wrap(row)

        extra = QHBoxLayout()
        extra.setContentsMargins(0, 0, 0, 0)
        extra.setSpacing(6)
        extra.addStretch(1)
        self.task_toolbar_extra_layout = extra
        self.task_toolbar_extra_row = self._wrap(extra)
        self.task_toolbar_extra_row.setVisible(False)
        self._task_toolbar_two_rows = False

        holder = QWidget(frame)
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(4)
        holder_layout.addWidget(self.task_toolbar_row)
        holder_layout.addWidget(self.task_toolbar_extra_row)

        # 工具条包进"内容自适应宽度"的滚动区：面板很宽时按钮靠右并随宽度铺开，
        # 面板被拖窄时改为横向滚动而**不裁切**，同时把任务面板的最小宽度从
        # ~216px 压到 ~80px（否则整页最小宽度会顶穿 workbench splitter 的预算）。
        toolbar = ResponsiveScrollArea(
            frame, minimum_height=TASK_TOOLBAR_HEIGHT, object_name="TaskToolbarScroll"
        )
        toolbar.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # ★ 1.6.0 修（实测）：原来 ``setFixedHeight(TASK_TOOLBAR_HEIGHT=34)`` 把工具条钉死在
        # 34px，而它自己的 ``minimumSizeHint`` 是 58（内容行 45 + 横向滚动条 14）。
        # 面板被拖窄时横向滚动条真的会出来，再从这 34px 里吃掉 14px，视口只剩 **20px**
        # —— 「取消 / 全取消 / 打开所在目录」三个按钮（各 27px）被上下削平。
        # 现在只给下限，真实高度按 ``minimumSizeHint`` 实测同步（见 ``_sync_task_toolbar_height``）。
        toolbar.setMinimumHeight(TASK_TOOLBAR_HEIGHT)
        toolbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        toolbar.setWidget(holder)
        self.task_toolbar_scroll = toolbar
        layout.addWidget(toolbar, 0)

        self.task_table = AdaptiveTable(
            TASK_COLUMNS,
            frame,
            stretch_column=1,
            min_visible_rows=0,
            object_name="TaskTable",
        )
        # ★ 缺陷 4：任务表可压缩（Ignored = 布局不再强求它的 sizeHint 高度）
        self.task_table.setMinimumHeight(TASK_TABLE_MIN_HEIGHT)
        self.task_table.setMinimumWidth(0)
        self.task_table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        # 选中行变化即刷新按钮可用性（唯一的判定入口是
        # ``_refresh_open_folder_button``，完成回调里也调它一次，避免"选中中的
        # 那一行刚好完成"时按钮停在禁用态）。
        self.task_table.itemSelectionChanged.connect(self._refresh_open_folder_button)

        self.task_empty_state = EmptyState(
            "还没有下载任务",
            "在上面任意页签粘贴链接并点开始；进度、速度与状态会实时刷新。",
            "",
            glyph="⬇",
            parent=frame,
        )
        # ★ 1.6.0 修（实测）：这里原来写的是 ``setMaximumHeight(90)`` —— 而空状态的
        # 布局最小高是 107（图标 28 + 标题 14 + 说明 13 + 边距 40 + 间距 12），
        # 上限比下限还小，控件**天然不可能不裁切**。窄栏实测：1320 档 84/107、
        # 1040 档 46/107（三个 QLabel 被压到 0px，EmptyState 的 1px 虚线边框
        # 上下两条重合成一条贯穿卡片的 1px 线 —— 即用户截图里那条黑线）。
        # 现在把上限拿掉，高度由布局/栈按真实最小高分配。
        self.task_empty_state.setMinimumHeight(0)
        # 只放开**最小宽**（防止长文案把任务面板的最小宽顶穿），不用 allow_shrink()：
        # 那个方法把标签的宽度策略设成 ``Ignored``，而 EmptyState 内部布局是
        # ``AlignCenter`` —— 实测标签宽度直接变成 **0**（文字整段不可见，
        # 而高度退回一行），比它要解决的问题更糟。见 D 段说明。
        self.task_empty_state.setMinimumWidth(0)
        for label in (
            self.task_empty_state.glyph_label,
            self.task_empty_state.title_label,
            self.task_empty_state.description_label,
            self.task_empty_state.hint_label,
        ):
            label.setMinimumWidth(0)
        self.task_empty_state.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )

        # ★ 任务表与空状态**互斥**（同一格子里只显示一个）：
        # 原来两者同时 addWidget 进同一个 QVBoxLayout，无任务时一起抢垂直空间——
        # 表格至少吃 90px，空状态只剩几十像素，于是「被表格切掉一半」。
        # QStackedWidget 只把几何给当前页，非当前页 visibility=False 且不参与分配。
        self.task_stack = _TaskStack(frame)
        self.task_stack.setObjectName("TaskStack")
        self.task_stack.addWidget(self.task_table)
        self.task_stack.addWidget(self.task_empty_state)
        self.task_stack.setCurrentWidget(self.task_empty_state)
        layout.addWidget(self.task_stack, 1)
        return frame

    def _build_log_panel(self) -> QWidget:
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        # 日志是等宽短行：给一个合理区间，宽度大头让给任务表
        frame.setMinimumWidth(LOG_PANEL_MIN_WIDTH)
        frame.setMaximumWidth(LOG_PANEL_MAX_WIDTH)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        caption = QLabel("运行日志", frame)
        caption.setObjectName("SectionTitle")
        title_row.addWidget(caption)

        # 本次运行的日志文件：只显示**文件名**（全路径在 tooltip 里）。
        # 宽度策略是 Ignored：面板被拖窄时省略号接手，绝不把整页最小宽度顶上去
        # （日志面板与任务表共享底部高度预算，见 _build_bottom_area 的注释）。
        self.run_log_label = QLabel(RUN_LOG_EMPTY_TEXT, frame)
        self.run_log_label.setObjectName("PlaceholderHint")
        self.run_log_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.run_log_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.run_log_label.setMinimumWidth(0)
        self.run_log_label.setToolTip("开始任意下载后，这里会显示本次运行的 run-*.log")
        title_row.addWidget(self.run_log_label, 1)

        self.btn_open_run_log = QPushButton("打开", frame)
        self.btn_open_run_log.setMinimumWidth(44)
        self.btn_open_run_log.setToolTip("用系统默认程序打开本次运行的日志文件（run-*.log）")
        self.btn_open_run_log.setEnabled(False)
        self.btn_open_run_log.clicked.connect(self.open_run_log)
        title_row.addWidget(self.btn_open_run_log)

        layout.addLayout(title_row)

        self.log_view = QPlainTextEdit(frame)
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setPlainText("等待任务…（cookie / token / password 等敏感值在服务层统一脱敏）")
        # ★ 缺陷 4：日志面板可压缩（历史靠滚动条），不和页签抢高度
        self.log_view.setMinimumHeight(LOG_VIEW_MIN_HEIGHT)
        self.log_view.setMinimumWidth(0)
        self.log_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        layout.addWidget(self.log_view, 1)
        return frame

    # ---- 服务绑定 -------------------------------------------------------
    def _bind_service(self) -> None:
        """把服务回调桥接成 Qt 信号（服务回调可能来自 worker 线程）。"""
        if self.service is None:
            for button in (
                self.btn_start_video, self.btn_smart, self.btn_start_image, self.btn_start_profile,
                self.btn_start_course, self.btn_start_convert, self.btn_cancel, self.btn_cancel_all,
                self.btn_scan_profile, self.btn_cancel_batch, self.btn_resume_batch,
            ):
                button.setEnabled(False)
            return

        service = self.service
        service.on_progress = self._chain(
            service.on_progress, lambda task, progress: self._bridge.progressed.emit(_task_payload(task))
        )
        service.on_completed = self._chain(
            service.on_completed, lambda task, result: self._bridge.completed.emit(_task_payload(task))
        )
        service.on_failed = self._chain(
            service.on_failed, lambda task, error: self._bridge.failed.emit(_task_payload(task), str(error))
        )
        service.on_log = self._chain(
            service.on_log, lambda task, line: self._bridge.logged.emit(task.task_id, str(line))
        )

    @staticmethod
    def _chain(existing, wrapped):  # noqa: ANN001, ANN205
        """保留调用方已设置的回调，再串上我们的桥接（两者都执行，互不影响）。"""
        if existing is None:
            return wrapped

        def chained(*args, **kwargs):  # noqa: ANN002, ANN003
            try:
                existing(*args, **kwargs)
            finally:
                wrapped(*args, **kwargs)

        return chained

    def _bind_batch_manager(self) -> None:
        """接上批次管理器：没有注入时按服务自动建一个（测试用临时目录注入）。"""
        if self.service is None:
            return
        if self._batch_manager is None:
            self._batch_manager = ProfileBatchManager(
                self.service, on_changed=self._emit_batch_changed
            )
        self._batch_manager.on_changed = self._emit_batch_changed
        self._batch_manager.attach()
        # 批次运行期的心跳：进程活着就一直刷 last_heartbeat，
        # 进程一死自然停 → 「心跳过期」才等价于「中断现场」。
        # 用 getattr 保护：测试替身 / 旧版管理器没有这个可选能力。
        starter = getattr(self._batch_manager, "start_heartbeat", None)
        if callable(starter):
            try:
                starter()
            except Exception:  # noqa: BLE001 - 心跳启动失败不能挡住页面
                self._logger.warning("批次心跳启动失败（已忽略）", exc_info=True)

    def _emit_batch_changed(self, batch: Any) -> None:
        """批次变更回调（可能来自 worker 线程）→ Qt 信号排队回 GUI 线程。"""
        payload = batch.as_dict()
        payload["summary"] = batch.summary_text()
        self._bridge.batch_changed.emit(payload)

    # ---- 参数与提交 -----------------------------------------------------
    def current_options(self, kind: DownloadKind) -> DownloadOptions:
        out_dir = Path(self.download_dir())
        quality = self.video_quality.currentText() if kind is DownloadKind.VIDEO else "最佳画质"
        return DownloadOptions(
            output_dir=out_dir,
            quality=quality,
            kind=kind,
            concurrency=self.concurrency(),
            proxy=self.proxy(),
            cookie_file=self.cookie_file(),
            write_thumbnail=self.video_thumb.isChecked(),
            write_metadata=self.video_meta.isChecked(),
            write_subtitles=self.video_subs.isChecked(),
            playlist_limit=self.profile_limit.value(),
            # 图片页签三个参数（视频/其它页签用不到，但一起带上不影响行为）
            per_link_folder=self.image_per_folder.isChecked(),
            min_image_size=self.image_min_size.value(),
            image_concurrency=self.image_concurrency.value(),
        ).normalized()

    # 配置来源：V6 会接设置页；现在读环境变量/默认值，并允许 UI 覆盖
    def download_dir(self) -> str:
        return self._download_dir or str(Path.home() / "Downloads" / "UnifiedMedia")

    def concurrency(self) -> int:
        """当前并发（视频页签的"并发"数值框是唯一真源）。"""
        spin = getattr(self, "video_concurrency", None)
        if spin is not None:
            return max(1, min(8, int(spin.value())))
        return int(self._concurrency)

    def proxy(self) -> str:
        return self._proxy

    def cookie_file(self) -> str:
        return self._cookie_file

    # ---- 五个入口 -------------------------------------------------------
    def start_video_downloads(self) -> None:
        text = self.video_urls.toPlainText()
        # 存**用户输入的原文**：草稿的用途是"下次打开还看得见我粘的东西"，
        # 所以既不是 ``_split_urls`` 切出来的链接，更不是抖音换出来的签名直链
        # （那些地址会过期，写进配置等于下次打开就是坏链接）。
        self._persist("video_urls_draft", text)
        urls = self._split_urls(text)
        self._submit_with_douyin(urls, DownloadKind.VIDEO)

    def start_image_downloads(self) -> None:
        urls = self._split_urls(self.image_urls.toPlainText())
        self._submit_many(urls, DownloadKind.IMAGE)

    def start_smart_downloads(self) -> None:
        """「智能下载」：粘贴任意链接，服务层自己判断视频/图片，猜错自动重试。"""
        text = self.video_urls.toPlainText()
        # 与 ``start_video_downloads`` 同样的时机与写法：存用户输入的**原文**，
        # 绝不回填抖音换出来的签名直链（那些地址会过期）。
        self._persist("video_urls_draft", text)
        urls = self._split_urls(text)
        self._submit_with_douyin(urls, DownloadKind.VIDEO, smart=True)

    # ---- 抖音：先用内嵌浏览器换真实地址，再走直链下载 --------------------
    def _submit_with_douyin(
        self, urls: list[str], kind: DownloadKind, smart: bool = False
    ) -> None:
        """抖音链接单独分流，其余照原路径提交。

        为什么必须分流：yt-dlp 的 Douyin 提取器缺接口签名参数（实测即便给完整
        登录 cookie 仍报 "Fresh cookies ... are needed"），而内嵌浏览器自己会算
        签名。所以抖音链接要先"换地址"，再以 ``DownloadKind.DIRECT`` 交给服务层。
        """
        if not urls:
            self.show_inline_error("请先粘贴至少一个链接")
            self._log("请先粘贴至少一个链接")
            return
        from app.adapters.douyin_grabber import DouyinGrabber

        douyin = [url for url in urls if DouyinGrabber.is_douyin_url(url)]
        others = [url for url in urls if not DouyinGrabber.is_douyin_url(url)]
        if others:
            self._submit_many(others, kind, smart=smart)
        if douyin:
            self._douyin_queue.extend(douyin)
            self._log(f"抖音链接 {len(douyin)} 条：先用内嵌浏览器换取真实地址…")
            self._grab_next_douyin()

    def _grab_next_douyin(self) -> None:
        """串行处理队列（grabber 只有一个 WebEngine 页面）。"""
        if self._douyin_busy or not self._douyin_queue:
            return
        url = self._douyin_queue.pop(0)
        self._douyin_busy = True
        self._log(f"抓取中：{url}")
        try:
            started = self._ensure_douyin_grabber().grab(url)
        except Exception as exc:  # noqa: BLE001 - 抓取器问题必须变成可见错误
            self._logger.exception("抖音抓取器启动失败")
            self._log(f"抓取器异常：{type(exc).__name__}: {exc}")
            started = False
        if not started:
            self._douyin_busy = False
            self._log(f"抓取未启动：{url}")
            self._grab_next_douyin()

    def _ensure_douyin_grabber(self) -> Any:
        """懒创建：只有真粘了抖音链接才初始化 WebEngine，不拖慢启动。"""
        if self._douyin_grabber is None:
            from app.adapters.douyin_grabber import DouyinGrabber

            self._douyin_grabber = DouyinGrabber(parent=self)
            self._douyin_grabber.finished.connect(self._on_douyin_finished)
        return self._douyin_grabber

    def _on_douyin_finished(self, payload: dict[str, Any]) -> None:
        self._douyin_busy = False
        if payload.get("ok"):
            media_url = str(payload.get("media_url") or "")
            title = str(payload.get("title") or "")
            self._log(f"已换到真实地址（{title or '无标题'}），开始下载")
            if self.service is None:
                self._log("下载服务未初始化")
            elif media_url:
                options = self.current_options(DownloadKind.DIRECT)
                self._begin_run_log(
                    1,
                    title="抖音直链下载",
                    extra={"title": title, "out_dir": self.download_dir()},
                )
                task = self.service.submit(
                    media_url, options, kind=DownloadKind.DIRECT, title=title
                )
                self._bridge.submitted.emit(_task_payload(task))
        else:
            message = str(payload.get("error") or "抖音抓取失败")
            self._log(f"抖音抓取失败：{message}")
            self.show_inline_error(message)
        self._grab_next_douyin()

    def start_profile_downloads(self) -> None:
        """「下载选中」：把勾选条目提交成一个批次（服务层负责并发/重试/取消）。"""
        if self.service is None:
            self._log("下载服务未初始化")
            return
        if self._batch_manager is None:
            self._log("批次管理器未初始化")
            return
        selected = self.selected_entries()
        if not selected:
            message = "请先扫描并勾选要下载的条目"
            self.show_inline_error(message)
            self._log(message)
            return
        self.clear_inline_error()
        options = self.current_options(DownloadKind.PROFILE)
        # Instagram 主页条目按作品类型分流：video / Reels → 视频通路（yt-dlp +
        # Instagram cookies），image / mixed → 既有图片管线。
        # 以前这里整批强制 IMAGE，于是 Reels 走到"该作品没有图片"——明明是视频，
        # 报"没有图片"只是把通路限制说成了数据问题。
        profile_source = self.profile_url.text().strip()
        # 运行日志：批次条数取"已勾选条数"（提交前就必须知道，见 _submit_many 注释）
        self._begin_run_log(
            len(selected),
            title=f"主页批次（{profile_source or '未填主页'}）",
            extra={"source_url": profile_source, "out_dir": self.download_dir()},
        )
        is_instagram = is_instagram_profile_url(profile_source)
        entry_kind = DownloadKind.IMAGE if is_instagram else DownloadKind.VIDEO
        router = None
        if is_instagram:
            summary = summarize_plans(selected, options)
            self._log(f"Instagram 条目分流：{summary['text']}")
            if summary["missing_cookie"]:
                # 不拦提交（用户可能就想试试），但必须提前说清会失败在哪
                self._log(
                    "Instagram 视频需要登录态：请在「设置 → Cookies」导入 Instagram "
                    "cookies.txt，否则视频条目会被登录墙拦下。"
                )
            router = lambda entry: plan_instagram_entry(entry, options)  # noqa: E731
        submit_kwargs: dict[str, Any] = {
            "source_url": profile_source,
            "kind": entry_kind,
            "platform": "profile",
        }
        if router is not None:
            submit_kwargs["router"] = router
        try:
            batch = self._batch_manager.submit(selected, options, **submit_kwargs)
        except TypeError:
            # 旧版/测试替身的 submit 不认识 router：退回整批同一通路，
            # 而不是让"多一个可选能力"把提交整个搞挂。
            submit_kwargs.pop("router", None)
            batch = self._batch_manager.submit(selected, options, **submit_kwargs)
        self._current_batch_id = batch.batch_id
        for item in batch.items:
            task = self.service.task(item.task_id)
            if task is not None:
                self._bridge.submitted.emit(_task_payload(task))
        self._log(f"已提交批次 {batch.batch_id}：{batch.total} 条（{len(selected)} 已勾选）")
        self._update_batch_label(batch.as_dict() | {"summary": batch.summary_text()})

    # ---- 课程下载（小鹅通）：扫描 --------------------------------------
    def scan_course(self) -> None:
        """「扫描目录」：后台线程跑 ``XiaoeService.scan``，结果经 Qt 信号回 GUI 线程。"""
        if self._course_service is None:
            message = "课程服务未初始化（请先注入下载服务）"
            self.show_inline_error(message)
            self._course_log_write(message)
            return
        url = self.course_url.text().strip()
        if not url:
            message = "请先填写课程详情页 URL"
            self.show_inline_error(message)
            self._log(message)
            return
        if not self.course_confirm.isChecked():
            message = "请先勾选「我确认对该课程有访问权，且仅作个人离线观看」"
            self.show_inline_error(message)
            self._log(message)
            return
        if self._course_scan_running:
            self._log("课程扫描正在进行中，请稍候…")
            return

        self.clear_inline_error()
        self._course_scan_cancelled = False
        self._course_catalog = None
        self._set_course_scan_busy(True)
        self._reset_course_views()
        self.course_scan_progress.setVisible(True)
        self.course_scan_progress.setValue(0)
        self._log(f"开始扫描课程：{url}")
        self._course_log_write("扫描中…")
        speed = str(self.course_speed.currentData() or DEFAULT_SPEED_LABEL)

        def worker() -> None:
            try:
                catalog = self._course_service.scan(
                    url,
                    proxy=self.proxy(),
                    speed_label=speed,
                    on_chapter=lambda index, total, title, count: self._bridge.course_scan_chapter.emit(
                        {"index": index, "total": total, "title": title, "count": count}
                    ),
                    should_stop=lambda: self._course_scan_cancelled,
                )
            except XiaoeError as exc:
                self._bridge.course_scan_failed.emit(str(exc))
            except Exception as exc:  # noqa: BLE001 - 兜住一切，绝不让线程静默死掉
                self._bridge.course_scan_failed.emit(f"扫描课程失败：{exc}")
            else:
                self._bridge.course_scan_done.emit(catalog)

        self._course_scan_thread = threading.Thread(
            target=worker, name="course-scan-ui", daemon=True
        )
        self._course_scan_thread.start()

    def cancel_course_scan(self) -> None:
        """停止扫描：置取消位（服务层在下一章前退出，迟到的结果按"已停止"处理）。"""
        if not self._course_scan_running:
            return
        self._course_scan_cancelled = True
        self._log("已请求停止课程扫描（当前章结束后停止）")
        self._course_log_write("已请求停止扫描…")

    def _set_course_scan_busy(self, busy: bool) -> None:
        self._course_scan_running = busy
        self.btn_course_scan.setEnabled(not busy)
        self.btn_course_stop.setEnabled(busy)
        if not busy:
            self.course_scan_progress.setVisible(False)

    def _on_course_scan_chapter(self, payload: dict[str, Any]) -> None:
        index = int(payload.get("index") or 0)
        total = max(1, int(payload.get("total") or 1))
        title = str(payload.get("title") or "")
        count = int(payload.get("count") or 0)
        self.course_scan_progress.setValue(int(index * 100 / total))
        line = f"第 {index}/{total} 章：{title}（{count} 节）"
        self._log(line)
        self._course_log_write(line)

    def _on_course_scan_done(self, catalog: Any) -> None:
        self._set_course_scan_busy(False)
        if not isinstance(catalog, XiaoeCatalog):
            self._on_course_scan_failed("扫描返回了无法识别的结果")
            return
        self._course_catalog = catalog
        self._populate_course_views(catalog)
        if catalog.stopped:
            self.course_scan_progress.setValue(min(99, self.course_scan_progress.value()))
            self._log(f"扫描已停止：已获取 {catalog.chapter_count} 章 / {catalog.lesson_count} 节（目录可能不完整）")
        else:
            self.course_scan_progress.setValue(100)
            self._log(f"扫描完成：{catalog.title}（{catalog.chapter_count} 章 / {catalog.lesson_count} 节）")
        for title, reason in catalog.skipped:
            line = f"跳过：{title}（{reason}）"
            self._log(line)
            self._course_log_write(line)

    def _on_course_scan_failed(self, message: str) -> None:
        self._set_course_scan_busy(False)
        self.show_inline_error(message)
        self._log(f"扫描课程失败：{message}")
        self._course_log_write(f"扫描失败：{message}")

    # ---- 课程下载：渲染 -------------------------------------------------
    def _reset_course_views(self) -> None:
        self.course_info.setText("正在扫描…" if self._course_scan_running else "尚未扫描课程。")
        with QSignalBlocker(self.course_tree):
            self.course_tree.clear()
        with QSignalBlocker(self.course_table):
            self.course_table.clear()
        self._course_rows.clear()
        self.course_task_table.setRowCount(0)
        self.course_progress.setValue(0)
        self.course_counts.setText("成功 0 / 失败 0 / 跳过 0")
        self._update_course_stats()

    def _populate_course_views(self, catalog: XiaoeCatalog) -> None:
        """左树（章→节）+ 中表（可勾选）+ 课程信息。"""
        self.course_info.setText(
            f"{catalog.title}\n{catalog.chapter_count} 章 · {catalog.lesson_count} 节"
        )

        with QSignalBlocker(self.course_tree):
            self.course_tree.clear()
            chapter_items: dict[str, QTreeWidgetItem] = {}
            for lesson in catalog.lessons:
                if lesson.chapter_title not in chapter_items:
                    chapter = QTreeWidgetItem([f"{lesson.chapter_title}"])
                    chapter_items[lesson.chapter_title] = chapter
                    self.course_tree.addTopLevelItem(chapter)
                detail = f"{lesson.lesson_index:02d} {lesson.title}  ·  {lesson.type_label}"
                if lesson.duration_seconds:
                    detail += f"  ·  {lesson.duration_label}"
                chapter_items[lesson.chapter_title].addChild(QTreeWidgetItem([detail]))
            for title, count in catalog.chapters:
                if title not in chapter_items:
                    chapter_items[title] = QTreeWidgetItem([f"{title}（{count}）"])
                    self.course_tree.addTopLevelItem(chapter_items[title])
                else:
                    chapter_items[title].setText(0, f"{title}（{count}）")
            self.course_tree.expandAll()

        history = self._course_service.history() if self._course_service is not None else None
        with QSignalBlocker(self.course_table):
            self.course_table.clear()
            for lesson in catalog.lessons:
                downloaded = bool(history is not None and history.lookup(lesson.key) is not None)
                item = QTreeWidgetItem(
                    [
                        "",
                        lesson.chapter_title,
                        f"{lesson.lesson_index:02d} {lesson.title}",
                        lesson.type_label,
                        lesson.duration_label,
                        "已下载" if downloaded else "",
                    ]
                )
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                # 已下载的默认不选（旧行为 §17.2）
                item.setCheckState(
                    0, Qt.CheckState.Unchecked if downloaded else Qt.CheckState.Checked
                )
                item.setData(0, Qt.ItemDataRole.UserRole, lesson)
                self.course_table.addTopLevelItem(item)
        self._update_course_stats()

    def _update_course_stats(self) -> None:
        total = self.course_table.topLevelItemCount()
        selected = len(self.selected_course_lessons())
        self.course_stats.setText(f"已选 {selected} / 共 {total} 小节")
        if self._course_catalog is not None:
            self.course_info.setText(
                f"{self._course_catalog.title}\n"
                f"{self._course_catalog.chapter_count} 章 · "
                f"{self._course_catalog.lesson_count} 节 · 已选 {selected}"
            )

    def _on_course_item_changed(self, item: QTreeWidgetItem, column: int = 0) -> None:
        # 只有「选取」列（第 0 列）影响勾选状态（点其它列不改变勾选）
        self._update_course_stats()

    # ---- 课程下载：勾选 -------------------------------------------------
    def _course_items(self) -> list[QTreeWidgetItem]:
        return [
            self.course_table.topLevelItem(index)
            for index in range(self.course_table.topLevelItemCount())
        ]

    def selected_course_lessons(self) -> list[XiaoeLesson]:
        lessons: list[XiaoeLesson] = []
        for item in self._course_items():
            if item.checkState(0) == Qt.CheckState.Checked:
                lesson = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(lesson, XiaoeLesson):
                    lessons.append(lesson)
        return lessons

    def _set_course_checks(self, decide) -> None:  # noqa: ANN001
        with QSignalBlocker(self.course_table):
            for item in self._course_items():
                lesson = item.data(0, Qt.ItemDataRole.UserRole)
                if not isinstance(lesson, XiaoeLesson):
                    continue
                item.setCheckState(
                    0,
                    Qt.CheckState.Checked if decide(item, lesson) else Qt.CheckState.Unchecked,
                )
        self._update_course_stats()

    def select_all_course(self, checked: bool = True) -> None:
        self._set_course_checks(lambda item, lesson: checked)

    def invert_course_selection(self) -> None:
        self._set_course_checks(
            lambda item, lesson: item.checkState(0) != Qt.CheckState.Checked
        )

    def select_course_videos(self) -> None:
        self._set_course_checks(lambda item, lesson: lesson.is_video)

    def select_course_documents(self) -> None:
        self._set_course_checks(lambda item, lesson: lesson.is_document)

    def select_course_undownloaded(self) -> None:
        history = self._course_service.history() if self._course_service is not None else None
        self._set_course_checks(
            lambda item, lesson: history is None or history.lookup(lesson.key) is None
        )

    # ---- 课程下载：提交 -------------------------------------------------
    def course_scope_flags(self) -> tuple[bool, bool]:
        """范围下拉 → ``(下载视频, 下载文档)``。"""
        scope = self.course_scope.currentText()
        if scope == "只要视频":
            return True, False
        if scope == "只要文档":
            return False, True
        return True, True

    def current_course_options(self) -> XiaoeOptions:
        download_video, download_document = self.course_scope_flags()
        return XiaoeOptions(
            save_dir=Path(self.download_dir()),
            download_video=download_video,
            download_document=download_document,
            skip_downloaded=self.course_skip_downloaded.isChecked(),
            proxy=self.proxy(),
            cookie_file=self.cookie_file(),
            speed_label=str(self.course_speed.currentData() or DEFAULT_SPEED_LABEL),
            # 🔴 合规：DRM 开关只能来自配置文件，UI 永不提供入口（默认 False）
            allow_drm=bool(getattr(self, "course_allow_drm", False)),
        ).normalized()

    def start_course_downloads(self) -> None:
        """「开始下载选中」：提交课程批次（服务层负责并发/重试/取消）。"""
        if self._course_service is None:
            message = "课程服务未初始化（请先注入下载服务）"
            self.show_inline_error(message)
            self._course_log_write(message)
            return
        if self._course_catalog is None:
            message = "请先扫描课程目录"
            self.show_inline_error(message)
            self._course_log_write(message)
            return
        if not self.course_confirm.isChecked():
            message = "请先勾选「我确认对该课程有访问权，且仅作个人离线观看」"
            self.show_inline_error(message)
            self._course_log_write(message)
            return
        selected = self.selected_course_lessons()
        if not selected:
            message = "请先勾选要下载的小节"
            self.show_inline_error(message)
            self._course_log_write(message)
            return
        self.clear_inline_error()
        self._submit_course_lessons(self._course_catalog, selected)

    def _submit_course_lessons(self, catalog: XiaoeCatalog, lessons: list[XiaoeLesson]) -> None:
        options = self.current_course_options()
        try:
            save_dir = assert_safe_output_dir(options.save_dir)
        except UnsafeOutputDirectory as exc:
            self.show_inline_error(str(exc))
            self._course_log_write(f"保存位置不可用：{exc}")
            return
        save_dir.mkdir(parents=True, exist_ok=True)

        self._course_failed = []
        self._reset_course_task_table(lessons)
        self.course_progress.setValue(0)
        preset = options.preset
        self._log(
            f"开始下载课程：{len(lessons)} 节 · 档位 {preset.label}"
            f"（接口 {preset.api_min_interval}s / 并发 {preset.parallel_lessons} / 分片 {preset.concurrent_fragments}）"
        )
        self._course_log_write(f"提交 {len(lessons)} 节到下载队列…")
        # 运行日志：每节课的下载都走同一个 DownloaderService，所以这份日志也算
        # "本次运行"的记录（提交前开，避免极快任务抢在日志之前结束）。
        self._begin_run_log(
            len(lessons),
            title=f"课程批次（{getattr(catalog, 'title', '') or '未命名课程'}）",
            extra={"out_dir": str(save_dir), "lessons": len(lessons)},
        )

        def on_lesson_start(lesson: XiaoeLesson) -> None:
            # worker 线程：只 emit 信号，绝不碰 widget
            self._bridge.course_lesson_start.emit(lesson.as_dict())

        def on_lesson_done(lesson: XiaoeLesson, result: Any) -> None:
            # worker 线程：只 emit 信号，绝不碰 widget
            self._bridge.course_lesson_done.emit(lesson.as_dict(), result)

        def on_progress(value: float) -> None:
            self._bridge.course_progress.emit(float(value))

        def on_finished(summary: dict[str, Any]) -> None:
            self._bridge.course_finished.emit(dict(summary))

        handle = self._course_service.submit_batch(
            catalog,
            lessons,
            options,
            on_lesson_start=on_lesson_start,
            on_lesson_done=on_lesson_done,
            on_progress=on_progress,
            on_finished=on_finished,
        )
        self._course_handle = handle
        self.btn_course_cancel.setEnabled(True)

    def _reset_course_task_table(self, lessons: list[XiaoeLesson]) -> None:
        table = self.course_task_table
        table.setRowCount(0)
        self._course_rows.clear()
        for lesson in lessons:
            row = table.rowCount()
            table.insertRow(row)
            values = [f"{lesson.lesson_index:02d} {lesson.title}", lesson.type_label, "等待中", "0%", ""]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                table.setItem(row, column, item)
            self._course_rows[lesson.key] = row
        self.course_counts.setText(f"成功 0 / 失败 0 / 跳过 0（共 {len(lessons)}）")

    def _set_course_row(self, key: str, column: int, text: str) -> None:
        row = self._course_rows.get(key)
        if row is None:
            return
        item = self.course_task_table.item(row, column)
        if item is None:
            item = QTableWidgetItem(text)
            self.course_task_table.setItem(row, column, item)
        else:
            item.setText(text)

    def _on_course_lesson_start(self, payload: dict[str, Any]) -> None:
        key = str(payload.get("key") or "")
        self._set_course_row(key, 2, "下载中")
        self._course_log_write(f"开始：{payload.get('title', '')}")

    def _on_course_lesson_done(self, payload: dict[str, Any], result: Any) -> None:
        key = str(payload.get("key") or "")
        lesson = None
        for candidate in (self._course_catalog.lessons if self._course_catalog else []):
            if candidate.key == key:
                lesson = candidate
                break
        ok = bool(getattr(result, "ok", False))
        skipped = bool(getattr(result, "skipped", False))
        cancelled = bool(getattr(result, "cancelled", False))
        error = str(getattr(result, "error", "") or "")
        final_path = str(getattr(result, "final_path", "") or "")

        if cancelled:
            status = "已取消"
            self._set_course_row(key, 3, "—")
        elif ok and skipped:
            status = "已跳过（已下载）" if getattr(result, "already_existed", False) else f"已跳过：{error}"
            self._set_course_row(key, 3, "100%")
        elif ok:
            status = "已完成"
            self._set_course_row(key, 3, "100%")
        else:
            status = f"失败：{error}"
            self._set_course_row(key, 3, "—")
            if lesson is not None:
                self._course_failed.append(lesson)
        self._set_course_row(key, 2, status)
        self._set_course_row(key, 4, final_path)
        self._course_log_write(f"{payload.get('title', '')}：{status}")
        # 下载完成的自动取消勾选（避免重复提交）
        if ok and not skipped:
            self._uncheck_course_lesson(key)
        self._update_course_counts()

    def _uncheck_course_lesson(self, key: str) -> None:
        with QSignalBlocker(self.course_table):
            for item in self._course_items():
                lesson = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(lesson, XiaoeLesson) and lesson.key == key:
                    item.setCheckState(0, Qt.CheckState.Unchecked)
                    item.setText(5, "已完成")
        self._update_course_stats()

    def _update_course_counts(self) -> None:
        handle = self._course_handle
        if handle is None:
            return
        summary = handle.summary()
        self.course_counts.setText(
            f"成功 {summary['ok']} / 失败 {summary['failed']} / 跳过 {summary['skipped']}"
            f"（共 {summary['total']}）"
        )

    def _on_course_progress(self, value: float) -> None:
        self.course_progress.setValue(int(max(0.0, min(100.0, float(value)))))

    def _on_course_finished(self, summary: dict[str, Any]) -> None:
        self.btn_course_cancel.setEnabled(False)
        self.btn_course_retry.setEnabled(bool(summary.get("failed")))
        self.course_counts.setText(
            f"成功 {summary.get('ok', 0)} / 失败 {summary.get('failed', 0)} / "
            f"跳过 {summary.get('skipped', 0)}（共 {summary.get('total', 0)}）"
        )
        for line in summary.get("details") or []:
            title, reason = line if isinstance(line, (tuple, list)) else (str(line), "")
            self._course_log_write(f"- {title}：{reason}")
        if summary.get("stopped"):
            self._log("课程下载已停止（停止不计入失败）")
            self._course_log_write("已停止：未开始的节不再下载")
        elif summary.get("failed"):
            message = (
                f"课程下载结束：成功 {summary.get('ok', 0)} / 失败 {summary.get('failed', 0)} / "
                f"跳过 {summary.get('skipped', 0)}；失败明细见课程日志"
            )
            self.show_inline_error(message)
            self._log(message)
        else:
            self._log(
                f"课程下载完成：成功 {summary.get('ok', 0)} / 跳过 {summary.get('skipped', 0)}"
            )

    def cancel_course_downloads(self) -> None:
        if self._course_service is None or self._course_handle is None:
            self._log("当前没有正在进行的课程下载")
            return
        count = self._course_service.cancel(self._course_handle)
        self._log(f"已请求取消课程下载（终止 {count} 个在跑的下载任务）")
        self._course_log_write("已请求取消…")
        self.btn_course_cancel.setEnabled(False)

    def retry_course_downloads(self) -> None:
        """重跑失败的小节（已成功的不会重复下载）。"""
        if self._course_catalog is None or not self._course_failed:
            self._log("没有需要重试的失败小节")
            return
        self._submit_course_lessons(self._course_catalog, list(self._course_failed))
        self._log(f"重试 {len(self._course_failed)} 个失败小节")

    # ---- 课程下载：杂项 -------------------------------------------------
    def _update_course_dir_label(self) -> None:
        label = getattr(self, "course_dir_label", None)
        if label is not None:
            path = self.download_dir()
            label.setText(path)
            # 窄窗口下标签会被压短（可视化截断），完整路径靠 tooltip 兜住
            label.setToolTip(path)

    def _update_course_speed_hint(self) -> None:
        hint = getattr(self, "course_speed_hint", None)
        combo = getattr(self, "course_speed", None)
        if hint is None or combo is None:
            return
        label = str(combo.currentData() or DEFAULT_SPEED_LABEL)
        preset = resolve_speed_preset(label)
        hint.setText(
            f"档位说明：小节并发 {preset.parallel_lessons} · 分片并发 "
            f"{preset.concurrent_fragments} · 接口间隔 {preset.api_min_interval}s"
            "（接口始终温和，提速空间留给 CDN）"
        )

    def _course_log_write(self, text: str) -> None:
        view = getattr(self, "course_log", None)
        if view is None:
            return
        view.appendPlainText(text)

    def _bind_course_service(self) -> None:
        """课程服务：外部注入优先，否则按下载服务自动建一个最小实例。"""
        if self._course_service is None and self.service is not None:
            self._course_service = XiaoeService(
                downloader=self.service,
                cookie_provider=lambda: netscape_cookie_header(self.cookie_file())
                if self.cookie_file()
                else "",
            )
        if self._course_service is None:
            for button in (self.btn_course_scan, self.btn_start_course, self.btn_course_retry):
                button.setEnabled(False)

    def convert_profile_name(self) -> str:
        """当前选择的转换目标（``pr`` / ``shortvideo``）。

        ``currentData`` 而不是 ``currentText``：文案以后会改，data 是稳定契约。
        控件不存在时（老测试替身 / 早期构造）回落到 PR——**默认行为不许变**。
        """
        combo = getattr(self, "convert_profile", None)
        if combo is None:
            return CONVERT_PROFILE_PR
        return str(combo.currentData() or CONVERT_PROFILE_PR)

    def start_convert(self) -> None:
        if self.service is None:
            self._log("转换需要先注入下载服务")
            return
        source = self.convert_source.text().strip()
        if not source:
            self.show_inline_error("请先选择源文件")
            self._log("请先选择源文件")
            return
        target = self.convert_target.text().strip()
        if not target:
            target = str(Path(source).with_name(Path(source).stem + "_pr.mp4"))
        profile = self.convert_profile_name()
        try:
            result = self.service.convert(source, target, profile=profile)
        except ValueError as exc:
            # 未知 profile：说清可选值，不要让它变成一次裸异常
            self.show_inline_error(str(exc))
            self._log(f"转换失败：{exc}")
            return
        profile_text = "短视频上传" if profile == CONVERT_PROFILE_SHORTVIDEO else "PR 兼容版"
        self._log(f"转换目标：{profile_text}")
        self._log(f"转换完成：{result.final_path}" if result.ok else f"转换失败：{result.error}")

    # ---- 主页批量：扫描 --------------------------------------------------
    def scan_profile(self) -> None:
        """「扫描条目」：后台线程跑扫描，结果经 Qt 信号回 GUI 线程。"""
        if self.service is None:
            return
        url = self.profile_url.text().strip()
        if not url:
            self._log("请先填写主页 URL")
            self.show_inline_error("请先填写主页 URL")
            return
        since_text = self.profile_since.text().strip()
        if since_text and not _looks_like_date(since_text):
            message = "起始日期格式应为 YYYY-MM-DD（例如 2024-01-31），留空表示不限"
            self.show_inline_error(message)
            self._log(message)
            return
        if self._scan_running:
            self._log("扫描正在进行中，请稍候…")
            return

        self.clear_inline_error()
        self._scan_cancelled = False
        self._scan_entries = []
        self._fill_profile_table([])
        self.profile_result.setPlainText("正在扫描…")
        self._set_scan_busy(True)
        self._log(f"开始扫描：{url}")

        scanner = self._make_scanner(url)
        limit = self.profile_limit.value()
        order = str(self.profile_order.currentData() or ORDER_CHOICES[0])
        since = since_text or None

        def worker() -> None:
            try:
                entries = scanner.scan(
                    url,
                    limit=limit,
                    order=order,
                    since=since,
                    on_status=lambda text: self._bridge.scan_status.emit(str(text)),
                )
            except ScanError as exc:
                self._bridge.scan_failed.emit(str(exc))
            except Exception as exc:  # noqa: BLE001 - 兜住一切，绝不让线程静默死掉
                self._bridge.scan_failed.emit(_scan_failure_text(exc))
            else:
                self._bridge.scan_done.emit(list(entries))

        self._scan_thread = threading.Thread(target=worker, name="profile-scan-ui", daemon=True)
        self._scan_thread.start()

    def cancel_scan(self) -> None:
        """取消正在进行的扫描（服务层没有 cancel 签名 → UI 侧两件事）。

        1. 标记本次扫描作废：迟到的结果直接丢弃（绝不让"已取消"的结果回填表格）；
        2. 记下扫描器实际使用的 runner 并调用 ``runner.cancel()`` 终止 yt-dlp 进程树
           —— 这是 ProcessRunner 的既有协议，不改服务层签名。
        """
        if not self._scan_running:
            self._log("当前没有正在进行的扫描")
            return
        self._scan_cancelled = True
        runner = self._active_runner
        cancel = getattr(runner, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception as exc:  # noqa: BLE001 - 取消失败只记日志，不阻断 UI
                self._logger.warning("取消扫描进程失败：%s", exc)
        self._set_scan_busy(False)
        self.profile_result.setPlainText("已取消扫描（迟到结果会被丢弃）")
        self._log("已取消扫描（迟到结果会被丢弃）")

    def _set_scan_busy(self, busy: bool) -> None:
        """扫描忙碌态：禁用扫描按钮、显示不确定进度条与「取消扫描」。"""
        self._scan_running = bool(busy)
        self.btn_scan_profile.setEnabled(not busy and self.service is not None)
        self.btn_cancel_scan.setEnabled(bool(busy))
        self.profile_busy.setVisible(bool(busy))
        self.profile_busy_label.setVisible(bool(busy))
        if busy:
            self.profile_busy_label.setText("扫描中…")
        else:
            self.profile_busy_label.setText("")

    def _make_scanner(self, url: str = "") -> Any:
        """扫描器工厂（测试注入 fake；生产按站点分派：Instagram 走 gallery-dl）。

        yt-dlp 没有 Instagram 主页提取器，所以 Instagram 主页必须换引擎；
        两个扫描器返回**同形状**的 ``list[MediaEntry]``，这里返回哪个对 UI 透明。

        ★ 分派规则不写在页面里：抽到
        :func:`app.services.downloader.scanner_factory.make_profile_scanner`，
        命令行 ``--scan-profile`` 调的是同一个函数（原先 CLI 直连
        ``ProfileScanner``，粘 Instagram 主页就报"该链接不被下载引擎识别"）。
        """
        self._active_runner = None
        if self._scanner_factory is not None:
            return self._scanner_factory()
        return make_profile_scanner(
            url,
            cookie_file=self.cookie_file(),
            proxy=self.proxy(),
            runner_factory=getattr(self.service, "runner_factory", None),
            on_runner=self._remember_runner,
        )

    def _remember_runner(self, runner: Any) -> None:
        """记住最近一次建出的 runner（``cancel_scan`` 要靠它终止 yt-dlp 进程树）。"""
        self._active_runner = runner

    def _on_scan_status(self, text: str) -> None:
        if self._scan_running and text:
            self.profile_busy_label.setText(str(text)[:48])

    def _on_scan_done(self, entries: list) -> None:
        self._set_scan_busy(False)
        if self._scan_cancelled:
            self._scan_cancelled = False
            self._log("扫描已取消，丢弃迟到结果")
            return
        self._scan_entries = [entry for entry in entries if isinstance(entry, MediaEntry)]
        self._fill_profile_table(self._scan_entries)
        if not self._scan_entries:
            text = "（没有扫描到条目：该主页可能为空，或被登录墙拦下）"
            self.profile_result.setPlainText(text)
            self._log(text)
            return
        total_duration = sum(entry.duration or 0 for entry in self._scan_entries)
        text = (
            f"扫描到 {len(self._scan_entries)} 条，总时长 {_format_total(total_duration)}"
            f"（已全部勾选，取消勾选后点「下载选中」）"
        )
        self.profile_result.setPlainText(text)
        self._log(text)

    def _on_scan_failed(self, message: str) -> None:
        self._set_scan_busy(False)
        self._scan_cancelled = False
        self._scan_entries = []
        self._fill_profile_table([])
        text = _scan_failure_text(message)
        self.profile_result.setPlainText(text)
        self.show_inline_error(text)
        self._log(text)

    # ---- 主页批量：结果表 ------------------------------------------------
    def _fill_profile_table(self, entries: list[MediaEntry]) -> None:
        """按当前列方案重建结果表（勾选列恒为第 0 列，与批次接口一致）。"""
        table = self.profile_table
        columns = list(PROFILE_COLUMNS)
        if self._show_profile_extras:
            columns += list(PROFILE_EXTRA_COLUMNS)
        with QSignalBlocker(table):
            table.clearContents()
            table.setColumnCount(len(columns))
            table.setHorizontalHeaderLabels(columns)
            table.setRowCount(0)
            for entry in entries:
                row = table.rowCount()
                table.insertRow(row)
                check = QTableWidgetItem("")
                check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                check.setCheckState(Qt.CheckState.Checked)
                check.setData(Qt.ItemDataRole.UserRole, entry.url)
                table.setItem(row, 0, check)
                title_item = QTableWidgetItem(entry.title or entry.url)
                title_item.setToolTip(f"{entry.title}\n{entry.url}")
                table.setItem(row, 1, title_item)
                table.setItem(row, 2, QTableWidgetItem(entry.duration_text))
                table.setItem(row, 3, QTableWidgetItem(entry.uploader))
                if self._show_profile_extras:
                    table.setItem(row, 4, QTableWidgetItem(str(entry.extra.get("id") or "")))
                    url_item = QTableWidgetItem(entry.url)
                    url_item.setToolTip(entry.url)
                    table.setItem(row, 5, url_item)
        if self._show_profile_extras:
            table.set_fixed_width(4, 110)
            table.set_fixed_width(5, 260)
        else:
            table.clear_fixed_widths()
        table.apply_header_modes()
        self._sync_select_all_state()
        self._update_profile_stats()

    def _set_profile_extra_columns(self, shown: bool) -> None:
        """可选列（ID / URL）的显示开关：默认 4 列，开启后追加两列。"""
        self._show_profile_extras = bool(shown)
        self._fill_profile_table(self._scan_entries)

    def selected_entries(self) -> list[MediaEntry]:
        """按表格勾选状态返回选中的条目（顺序与扫描结果一致）。"""
        chosen: list[MediaEntry] = []
        for row, entry in enumerate(self._scan_entries):
            item = self.profile_table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                chosen.append(entry)
        return chosen

    def _on_profile_item_changed(self, item: Any) -> None:
        """勾选变化 → 刷新统计（已扫描 / 已选 / 总时长）。"""
        self._update_profile_stats()

    def _on_select_all_toggled(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(self.profile_table):
            for row in range(self.profile_table.rowCount()):
                item = self.profile_table.item(row, 0)
                if item is not None:
                    item.setCheckState(state)
        self._update_profile_stats()

    def _invert_selection(self) -> None:
        """反选：勾选状态逐行取反（全选复选框跟着同步）。"""
        with QSignalBlocker(self.profile_table):
            for row in range(self.profile_table.rowCount()):
                item = self.profile_table.item(row, 0)
                if item is None:
                    continue
                checked = item.checkState() == Qt.CheckState.Checked
                item.setCheckState(
                    Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
                )
        self._sync_select_all_state()
        self._update_profile_stats()

    def _clear_selection(self) -> None:
        """清空选择：一行都不选（全选复选框同步为未勾选）。"""
        with QSignalBlocker(self.profile_table):
            for row in range(self.profile_table.rowCount()):
                item = self.profile_table.item(row, 0)
                if item is not None:
                    item.setCheckState(Qt.CheckState.Unchecked)
        self._sync_select_all_state()
        self._update_profile_stats()
        self._log("已清空选择")

    def _sync_select_all_state(self) -> None:
        rows = self.profile_table.rowCount()
        checked = 0
        for row in range(rows):
            item = self.profile_table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                checked += 1
        with QSignalBlocker(self.profile_select_all):
            self.profile_select_all.setChecked(rows > 0 and checked == rows)

    def _update_profile_stats(self) -> None:
        """「已扫描 N 条 · 已选 M 条 · 总时长 X」——总时长按**当前选中**统计。"""
        selected = self.selected_entries()
        total = sum(entry.duration or 0 for entry in selected)
        self.profile_stats_label.setText(
            f"已扫描 {len(self._scan_entries)} 条 · 已选 {len(selected)} 条 · "
            f"总时长 {_format_total(total)}"
        )

    # ---- 主页批量：批次 --------------------------------------------------
    def cancel_profile_batch(self) -> None:
        if self._batch_manager is None or not self._current_batch_id:
            self._log("当前没有可取消的批次")
            return
        count = self._batch_manager.cancel(self._current_batch_id)
        self._log(f"已请求取消批次 {self._current_batch_id}（{count} 个任务）")

    # ---- 主页批量：恢复未完成批次 ----------------------------------------
    def resume_candidates(self, *, threshold: float = ABANDON_AFTER_SECONDS) -> list[Any]:
        """当前可恢复的批次清单（服务层判定，UI 只拿结果）。"""
        finder = getattr(self._batch_manager, "find_unfinished", None) if self._batch_manager else None
        if callable(finder):
            try:
                return list(finder(threshold=threshold) or [])
            except TypeError:
                return list(finder() or [])
            except Exception:  # noqa: BLE001 - 判定失败按"没有候选"处理
                self._logger.warning("读取可恢复批次失败", exc_info=True)
                return []
        # 没有管理器（服务未初始化 / 测试替身）时仍允许从磁盘看一眼，
        # 但不提供恢复动作——由 resume_profile_batch 统一拒绝。
        try:
            return find_unfinished(BatchStore(), threshold=threshold)
        except Exception:  # noqa: BLE001 - 读不到就当没有候选
            return []

    def resume_profile_batch(self, batch_id: str = "", *, interactive: bool = True) -> str:
        """「恢复批次…」：挑一个未完成批次，只提交剩余条目。

        ``batch_id`` 直接给定时跳过选择对话框（测试与命令行用）；
        ``interactive=False`` 时也不弹框。返回新批次 id（没恢复成返回空串）。
        """
        if self.service is None:
            self._log("下载服务未初始化")
            return ""
        if self._batch_manager is None:
            self._log("批次管理器未初始化")
            return ""
        if not callable(getattr(self._batch_manager, "resume", None)):
            self._log("当前批次管理器不支持恢复（未实现 resume）")
            return ""
        target = str(batch_id or "").strip()
        if not target:
            candidates = self.resume_candidates()
            usable = [item for item in candidates if item.resumable]
            if not usable:
                message = "没有可恢复的批次（全部成功或仍在运行）"
                self._log(message)
                self.show_inline_error(message)
                return ""
            if not interactive:
                target = usable[0].batch_id
            else:
                dialog = BatchPickerDialog(candidates, self)
                if dialog.exec() != QDialog.DialogCode.Accepted or dialog.chosen is None:
                    self._log("已取消恢复批次")
                    return ""
                target = dialog.chosen.batch_id

        original = self._batch_manager.batch(target)
        if original is None:
            self._log(f"恢复失败：批次不存在 {target}")
            return ""
        plan = resume_plan(original)
        if not plan.has_work:
            message = f"批次 {target} 没有剩余条目（已完成 {len(plan.skip_completed)} 条）"
            self._log(message)
            self.show_inline_error(message)
            return ""
        options = self.current_options(DownloadKind.PROFILE)
        # 运行日志：续跑条数 = ``plan.resume_count``（跳过的已完成条目不提交）
        self._begin_run_log(
            plan.resume_count,
            title=f"恢复批次（{target}）",
            extra={"batch_id": target, "out_dir": self.download_dir()},
        )
        batch = self._batch_manager.resume(
            target, options, kind=DownloadKind.VIDEO
        )
        if batch is None:
            message = f"批次 {target} 现在不能恢复（可能仍在运行）"
            self._log(message)
            self.show_inline_error(message)
            return ""
        self._current_batch_id = batch.batch_id
        for item in batch.items:
            task = self.service.task(item.task_id)
            if task is not None:
                self._bridge.submitted.emit(_task_payload(task))
        self._log(
            f"已恢复批次 {target} → {batch.batch_id}：续跑 {batch.total} 条，"
            f"跳过已完成 {len(plan.skip_completed)} 条"
        )
        self._update_batch_label(batch.as_dict() | {"summary": batch.summary_text()})
        return batch.batch_id

    def _on_batch_changed(self, payload: dict[str, Any]) -> None:
        self._update_batch_label(payload)
        status = str(payload.get("status", ""))
        if BatchStatus.is_terminal(status):
            failed = int(payload.get("failed_count", 0))
            if failed:
                for item in payload.get("items", []):
                    if isinstance(item, dict) and item.get("state") == "failed":
                        self._log(f"批次内失败：{item.get('title') or item.get('url')} → {item.get('error')}")
            self._log(str(payload.get("summary", "")))

    def _update_batch_label(self, payload: dict[str, Any]) -> None:
        total = int(payload.get("total", 0))
        success = int(payload.get("success_count", 0))
        failed = int(payload.get("failed_count", 0))
        cancelled = int(payload.get("cancelled_count", 0))
        status = str(payload.get("status", ""))
        done = success + failed + cancelled
        percent = (done * 100.0 / total) if total else 0.0
        self.profile_batch_label.setText(
            f"批次 {payload.get('batch_id', '')}：总 {total} / 成功 {success} / 失败 {failed} / "
            f"取消 {cancelled} · {percent:.0f}%（{BatchStatus.label(status)}）"
        )

    # ---- 提交/取消 ------------------------------------------------------
    def _submit_many(
        self, urls: list[str], kind: DownloadKind, smart: bool = False
    ) -> list[str]:
        """批量提交；``smart=True`` 时把类型判定交给服务层（猜错自动换类型重试一次）。"""
        if self.service is None:
            self._log("下载服务未初始化")
            self.show_inline_error("下载服务未初始化")
            return []
        if not urls:
            self.show_inline_error("请先粘贴至少一个链接")
            self._log("请先粘贴至少一个链接")
            return []
        good, bad = self.validate_urls(urls)
        if bad or not good:
            self._reject_invalid(bad or urls)
            return []
        self.clear_inline_error()
        urls = good
        # 提交前预检：合集/主页链接被粘进「视频下载」时，yt-dlp 只有两种坏结局——
        # 带语言前缀的（/zh-Hans/）报英文 Unsupported URL；不带前缀的能被识别，
        # 但会被 --no-playlist 静默截成第 1 条，UI 还显示"完成"。两种都不是用户
        # 想要的，所以在真正 submit 之前把它们挑出来换成中文引导。
        # 混批只拦合集、单视频照常提交：整批拒绝会让用户白粘一遍。
        kinds = [(url, guess_profile_kind(url)) for url in urls]
        profile_like = [url for url, guess in kinds if guess]
        if profile_like:
            self._redirect_profile_links(profile_like)
            urls = [url for url, guess in kinds if not guess]
            # 全是合集 → 没有可提交的，返回空列表（与"校验不过"那条分支同语义）
            if not urls:
                return []
        options = self.current_options(kind)
        # ★ 运行日志要在**提交之前**开：任务可能比日志先跑完（假 runner / 极快直链），
        #   那样它的结果就落在"日志还不存在"的窗口里。服务层另有补记兜底。
        self._begin_run_log(
            len(urls),
            title=f"下载任务（{kind.value}{'，智能识别' if smart else ''}）",
            extra={"kind": kind.value, "out_dir": self.download_dir(), "smart": smart},
        )
        task_ids: list[str] = []
        for url in urls:
            task = self.service.submit(url, options, kind=kind, smart=smart)
            task_ids.append(task.task_id)
            self._bridge.submitted.emit(_task_payload(task))
        self._log(
            f"已提交 {len(task_ids)} 个任务（{kind.value}{'，智能识别' if smart else ''}）"
        )
        return task_ids

    def cancel_selected(self) -> None:
        if self.service is None:
            return
        row = self.task_table.currentRow()
        item = self.task_table.item(row, 0) if row >= 0 else None
        task_id = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if task_id:
            self.service.cancel(str(task_id))
            self._log(f"已请求取消：{task_id}")

    def _open_folder_target(self) -> str:
        """「打开所在目录」当前该作用于哪个 task_id；没有可用目标时返回空串。

        ``_refresh_open_folder_button``（可用性）与 ``open_task_folder``（执行）
        共用这一处判据，避免"启用一套条件、执行另一套条件"走岔。优先级：

        ① 选中行，且该行已完成并记了非空路径 → 该行；
        ② 否则最近完成的那一条（``_final_paths`` 是 dict，保插入序；从尾部
           往前找第一个非空路径，跳过 ``final_path=""`` 的条目）；
        ③ 都没有 → ``""``。
        """
        row = self.task_table.currentRow()
        item = self.task_table.item(row, 0) if row >= 0 else None
        task_id = str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""
        if task_id and self._final_paths.get(task_id):
            return task_id
        for candidate in reversed(self._final_paths):
            if self._final_paths[candidate]:
                return str(candidate)
        return ""

    def _refresh_open_folder_button(self) -> None:
        """按 ``_open_folder_target`` 的结果更新「打开所在目录」的可用性。

        状态只有这一个判定入口：``itemSelectionChanged`` 与 ``_on_completed``
        都调它，所以不会出现"两处各自 setEnabled 打架"的情况。
        """
        self.btn_open_folder.setEnabled(bool(self._open_folder_target()))

    # ---- 「打开下载目录」：与任务状态无关的入口 ---------------------------
    def _download_dir_exists(self) -> bool:
        """``download_dir()`` 解析出的目录当前是否存在（唯一判据来源）。"""
        try:
            return Path(self.download_dir()).is_dir()
        except OSError:  # 盘符离线 / 权限不足都当"不存在"，绝不让 UI 抛异常
            return False

    def _refresh_open_download_dir_button(self) -> None:
        """按「下载目录是否存在」更新「打开下载目录」的可用性。

        判据只有目录存在性，**完全不看任何任务状态**。这正是它与
        :meth:`_refresh_open_folder_button` 的分工：后者依赖 ``_final_paths``
        （纯内存、只在下载完成回调里写入），程序一重启就必然全灰；新按钮不受
        这个限制，所以重启后照样能点。
        """
        button = getattr(self, "btn_open_download_dir", None)
        if button is None:  # 构造期之前的调用（或测试替身）不该炸
            return
        button.setEnabled(self._download_dir_exists())

    def open_download_dir(self) -> None:
        """在文件管理器里打开下载目录（照 :meth:`open_task_folder` 的既有做法）。

        目录解析沿用 :meth:`download_dir`（``_download_dir`` 回退到
        ``~/Downloads/UnifiedMedia``），**不另写一套**；路径打不开时给可读
        提示，绝不把异常抛到事件循环。
        """
        try:
            folder = Path(self.download_dir())
            if not folder.is_dir():
                self.show_inline_error("下载目录还不存在：" + str(folder))
                # 用户的目录可能在别处被删了：顺手把按钮状态同步回真实情况
                self._refresh_open_download_dir_button()
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        except Exception as exc:  # noqa: BLE001 - 槽函数不许把异常抛到事件循环
            self._logger.exception("打开下载目录失败")
            self._log(f"打开下载目录失败：{type(exc).__name__}: {exc}")
            self.show_inline_error("打开下载目录失败，请手动查找：" + self.download_dir())

    def open_task_folder(self) -> None:
        """打开目标任务产物的所在目录（文件→父目录；目录→它自己）。

        没有选中行时作用于最近完成的那一个，判据见 ``_open_folder_target``。
        """
        try:
            task_id = self._open_folder_target()
            path = self._final_paths.get(task_id, "")
            if not path:
                self.show_inline_error("还没有已完成的下载，或该任务没有记录路径")
                return
            target = Path(path)
            if target.is_file():
                folder = target.parent
            elif target.is_dir():
                # 图片 / 课程任务的 final_path 可能是目录（见 models 里 final_path 注释）
                folder = target
            else:
                self.show_inline_error("文件或目录已不存在：" + str(target))
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        except Exception as exc:  # noqa: BLE001 - 槽函数不许把异常抛到事件循环
            self._logger.exception("打开所在目录失败")
            self._log(f"打开所在目录失败：{type(exc).__name__}: {exc}")
            self.show_inline_error("打开所在目录失败，请手动到下载目录查看")

    def cancel_all(self) -> None:
        if self.service is None:
            return
        count = self.service.cancel_all()
        self._log(f"已请求取消 {count} 个任务")

    # ---- 表格刷新（节流） -----------------------------------------------
    def _on_submitted(self, payload: dict[str, Any]) -> None:
        task_id = str(payload["task_id"])
        if task_id in self._rows:
            return
        row = self.task_table.rowCount()
        self.task_table.insertRow(row)
        index_item = QTableWidgetItem(str(row + 1))
        index_item.setData(Qt.ItemDataRole.UserRole, task_id)
        self.task_table.setItem(row, 0, index_item)
        for column, value in enumerate(
            (payload.get("title") or payload.get("url", ""), "0%", "", "等待中"), start=1
        ):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(payload.get("url", "")))
            self.task_table.setItem(row, column, item)
        self._rows[task_id] = row
        # 有任务 → 表格接管这一格（空状态让位，两者不再同时抢垂直空间）
        self.task_stack.setCurrentWidget(self.task_table)
        self.task_empty_state.setVisible(False)
        self.overall_progress.setVisible(True)
        self._dirty = True

    def _on_progressed(self, payload: dict[str, Any]) -> None:
        task_id = str(payload["task_id"])
        self._pending = getattr(self, "_pending", {})
        self._pending[task_id] = payload
        self._dirty = True

    def _on_completed(self, payload: dict[str, Any]) -> None:
        task_id = str(payload["task_id"])
        # 记进 Python 字典而不是 item 的 UserRole：第 2/3/4 列每 200ms 整行重刷。
        # 先 pop 再赋值：dict 在**已存在**的 key 上赋值不改变插入位置，而
        # ``_open_folder_target`` 靠"尾部是最近完成"回溯。重试一个旧任务成功时
        # 若只赋值，它仍留在原位，点「打开所在目录」会打开另一个任务的目录。
        self._final_paths.pop(task_id, None)
        self._final_paths[task_id] = str(payload.get("final_path") or "")
        self._refresh_open_folder_button()
        self._pending = getattr(self, "_pending", {})
        self._pending[task_id] = payload
        self._dirty = True
        self._update_image_result_count(payload)
        self._log(f"完成：{payload.get('title')} → {payload.get('final_path')}")

    def _update_image_result_count(self, payload: dict[str, Any]) -> None:
        """图片任务完成后把"结果 N 张"写进图片页签（视频任务不碰这个标签）。"""
        files = payload.get("files") or []
        if not files:
            return
        self._image_total = int(getattr(self, "_image_total", 0)) + len(files)
        self.image_result_label.setText(f"结果：{len(files)} 张（累计 {self._image_total} 张）")

    def _on_failed(self, payload: dict[str, Any], error: str) -> None:
        # smart 任务的首轮失败不算真失败：服务层紧接着就会换一种 kind 重试一次
        # （``_apply_fallback`` 会再发一条 STARTED）。这里若照常把 payload 塞进
        # ``_pending`` 并写"失败：…"，用户会看到那一行闪一下红、日志里留一条
        # 误导性的"失败"，而实际重试可能成功。所以首轮只记一行"换一种方式重试"。
        if payload.get("smart") and not payload.get("fallback_used"):
            self._log(
                f"换一种方式重试：{payload.get('title')}（{error}）"
            )
            return
        task_id = str(payload["task_id"])
        self._pending = getattr(self, "_pending", {})
        self._pending[task_id] = payload
        self._dirty = True
        self._log(f"失败：{payload.get('title')} → {error}")

    def _on_logged(self, task_id: str, line: str) -> None:
        if line.strip():
            self._log(f"[{task_id[:6]}] {line}")

    # ---- 运行日志（GUI 入口）--------------------------------------------
    def _begin_run_log(
        self,
        total: int,
        *,
        title: str = "",
        extra: dict[str, Any] | None = None,
    ) -> str:
        """本次运行开一份 ``run-*.log``；返回文件路径（失败/无任务时为空串）。

        - **只在真的有任务提交时调用**：没任务就不该留下空日志文件；
        - 复用服务层 ``begin_run_log``：路径/命名/清理（``prune_run_logs`` 只碰
          ``run-*.log``）全部由 ``RunLogger`` 决定，UI 不另写一套；
        - 已有活跃运行日志时服务层会**复用**它（把新批次并入同一次运行）。
        """
        service = self.service
        if service is None or int(total) <= 0:
            return ""
        begin = getattr(service, "begin_run_log", None)
        if not callable(begin):
            return ""
        try:
            path = str(
                begin(total=int(total), title=title, extra=extra, auto_finish=True) or ""
            )
        except Exception as exc:  # noqa: BLE001 - 日志开了失败不许影响下载
            self._logger.warning("运行日志创建失败：%s", exc)
            return ""
        if path:
            self._last_run_log_path = path
            self._refresh_run_log_ui()
        return path

    def run_log_path(self) -> str:
        """当前（或最近一次）运行日志的文件路径；没有可用文件时返回空串。"""
        active = ""
        if self.service is not None:
            active = str(getattr(self.service, "run_log_path", "") or "")
        if active and Path(active).is_file():
            return active
        last = self._last_run_log_path
        return last if last and Path(last).is_file() else ""

    def _refresh_run_log_ui(self) -> None:
        """把 ``run_log_path()`` 的结果同步到标签与按钮（唯一的 UI 出口）。"""
        path = self.run_log_path()
        label = getattr(self, "run_log_label", None)
        button = getattr(self, "btn_open_run_log", None)
        if label is not None:
            if path:
                label.setText(Path(path).name)
                label.setToolTip(path)
            else:
                label.setText(RUN_LOG_EMPTY_TEXT)
                label.setToolTip("开始任意下载后，这里会显示本次运行的 run-*.log")
        if button is not None:
            button.setEnabled(bool(path))

    def open_run_log(self) -> None:
        """「打开」：用系统默认程序打开本次运行的日志文件。

        照 ``settings_page.open_log_dir`` 的既有做法（``QDesktopServices``），
        路径打不开时给可读提示，绝不抛到事件循环。
        """
        path = self.run_log_path()
        if not path:
            self.show_inline_error("还没有运行日志：开始任意下载后会自动生成")
            return
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as exc:  # noqa: BLE001 - 槽函数不许抛异常
            self._logger.exception("打开运行日志失败")
            self._log(f"打开运行日志失败：{type(exc).__name__}: {exc}")
            self.show_inline_error("打开运行日志失败，路径：" + path)

    def _flush_table(self) -> None:
        """把累积的进度一次性刷到表格（200ms 一次，避免高频重绘）。"""
        pending = getattr(self, "_pending", None)
        if not pending and not self._dirty:
            return
        for task_id, payload in (pending or {}).items():
            row = self._rows.get(task_id)
            if row is None:
                continue
            percent = float(payload.get("progress", 0.0))
            self.task_table.setItem(row, 2, QTableWidgetItem(f"{percent:.1f}%"))
            self.task_table.setItem(row, 3, QTableWidgetItem(str(payload.get("speed") or "")))
            state = str(payload.get("state", ""))
            labels = {"pending": "等待中", "running": "下载中", "postprocessing": "后处理中",
                      "completed": "已完成", "failed": "失败", "cancelled": "已取消"}
            self.task_table.setItem(row, 4, QTableWidgetItem(labels.get(state, state)))
        if pending:
            pending.clear()
        self._dirty = False

        totals = [
            float((self.task_table.item(r, 2).text() if self.task_table.item(r, 2) else "0").rstrip("%") or 0)
            for r in range(self.task_table.rowCount())
        ]
        if totals:
            self.overall_progress.setValue(int(sum(totals) / len(totals)))

    # ---- 交互辅助 -------------------------------------------------------
    def pick_download_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择下载目录", self.download_dir())
        if folder:
            self._download_dir = folder
            self.header.set_subtitle(f"下载目录：{folder}")
            self._update_course_dir_label()
            # 以前只改内存：重启后目录回到旧值（设置页里的 download_dir 从来没被写）。
            self._persist("download_dir", str(folder))
            # 目录刚换过：新按钮的可用性跟着真实目录走（见 _download_dir_exists）
            self._refresh_open_download_dir_button()

    def pick_convert_source(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "选择源文件", "", "媒体文件 (*.*)")
        if path:
            self.convert_source.setText(path)
            self.convert_target.setText(str(Path(path).with_name(Path(path).stem + "_pr.mp4")))

    def _split_urls(self, text: str) -> list[str]:
        """按行切分，并**从每行里抽出真链接**（兼容手机分享文案）。

        以前是"整行当链接"：用户从抖音/快手/小红书/B 站 App 复制的是整段文案
        （``2.82 复制打开抖音，看看【…】 https://v.douyin.com/xxx/ 复制此链接…``），
        整行不以 ``http`` 开头 → :meth:`validate_urls` 判非法 → **整批提交被拒**。

        现在：能抽出 ``https?://…`` 的行就只取链接（一行多个也支持）；
        抽不出链接的行**原样保留**，让校验照常报错，而不是静默丢掉用户输入。
        """
        found: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            urls = [
                url.rstrip(_URL_TRAILING_PUNCT)
                for url in SHARE_URL_PATTERN.findall(line)
            ]
            # 去掉只剩协议头的伪匹配（"https://" 后面全是标点）
            urls = [url for url in urls if url.lower() not in ("http://", "https://")]
            if urls:
                found.extend(urls)
            else:
                found.append(line)
        return found

    def _log(self, message: str) -> None:
        self.log_view.appendPlainText(message)

    # ---- 可注入配置（V6 会从设置页注入）---------------------------------
    @property
    def _download_dir(self) -> str:
        return getattr(self, "__download_dir", "")

    @_download_dir.setter
    def _download_dir(self, value: str) -> None:
        setattr(self, "__download_dir", value)

    _concurrency: int = 3
    _proxy: str = ""
    _cookie_file: str = ""

    def configure(self, *, download_dir: str | None = None, concurrency: int | None = None,
                  proxy: str | None = None, cookie_file: str | None = None,
                  settings: Any | None = None, video_urls: str = "") -> None:
        """注入配置（设置页 / 测试用）。"""
        self._settings = settings
        if download_dir is not None:
            self._download_dir = download_dir
        if concurrency is not None:
            self._concurrency = max(1, min(8, int(concurrency)))
            spin = getattr(self, "video_concurrency", None)
            if spin is not None:
                with QSignalBlocker(spin):
                    spin.setValue(self._concurrency)
        if proxy is not None:
            self._proxy = proxy
        if cookie_file is not None:
            self._cookie_file = cookie_file
        self._update_course_dir_label()
        # 目录可能刚从设置页注入：新按钮的可用性跟着它走（与任务状态无关）
        self._refresh_open_download_dir_button()
        # 空串不写：保持占位符可见，也避免每次启动都发一次无意义的 textChanged。
        if video_urls:
            with QSignalBlocker(self.video_urls):
                self.video_urls.setPlainText(video_urls)

    def _persist(self, key: str, value) -> None:
        """立即写盘。settings 未注入时静默跳过（测试/无上下文场景）。"""
        if self._settings is None:
            return
        try:
            self._settings.set(key, value)
            self._settings.save()
        except Exception as exc:  # noqa: BLE001 - 保存失败不许影响主流程
            self._log(f"保存设置失败（{key}）：{type(exc).__name__}: {exc}")

    # ---- 测试辅助 -------------------------------------------------------
    def task_count(self) -> int:
        return self.task_table.rowCount()

    def tab_titles(self) -> list[str]:
        return [self.tabs.tabText(i) for i in range(self.tabs.count())]

    def append_log(self, text: str) -> None:
        self._log(text)

    def layout_metrics(self) -> dict[str, Any]:
        """布局实测快照（自适应测试与 ``--dump-geometry`` 共用，避免各算一套）。"""
        page_width = max(1, self.width())
        metrics: dict[str, Any] = {
            "page": [self.width(), self.height()],
            "page_minimum": [
                self.minimumSizeHint().width(),
                self.minimumSizeHint().height(),
            ],
            "splitter_sizes": list(self.splitter.sizes()),
            "bottom_sizes": list(self.bottom_splitter.sizes()),
            "tabs": [self.tabs.width(), self.tabs.height()],
            "task_table": [self.task_table.width(), self.task_table.height()],
            "task_ratio": round(self.task_table.width() / page_width, 4),
            "log_view": [self.log_view.width(), self.log_view.height()],
            "profile_table": [self.profile_table.width(), self.profile_table.height()],
            "profile_visible_rows": round(self.profile_table.visible_rows(), 2),
        }
        for index, name in enumerate(("video", "image", "profile", "course", "convert")):
            area = self.tabs.widget(index)
            viewport = area.viewport() if isinstance(area, ResponsiveScrollArea) else None
            if viewport is None:
                continue
            metrics[name] = {
                "viewport": [viewport.width(), viewport.height()],
                "content": [area.widget().width(), area.widget().height()],
                "hscroll": area.horizontalScrollBar().isVisible(),
                "vscroll": area.verticalScrollBar().isVisible(),
            }
        return metrics

    # ---- URL 校验（QA S5）------------------------------------------------
    @staticmethod
    def is_acceptable_url(line: str) -> bool:
        """允许：http(s):// 链接、存在的本地媒体路径。"""
        text = line.strip()
        if not text:
            return False
        lowered = text.lower()
        if lowered.startswith(("http://", "https://")):
            return True
        try:
            return _Path(text).expanduser().is_file()
        except (OSError, ValueError):
            return False

    def validate_urls(self, lines: list[str]) -> tuple[list[str], list[str]]:
        """返回 (合法链接, 非法行)。空行被忽略；任一行非法则整体拒绝。"""
        cleaned = [line.strip() for line in lines if line.strip()]
        good = [line for line in cleaned if self.is_acceptable_url(line)]
        bad = [line for line in cleaned if not self.is_acceptable_url(line)]
        return good, bad

    def _notify_user(self, message: str) -> None:
        """同一条提示走三个通道：内联红字（主区域可见）+ 日志 + toast。

        toast 需要 ``service.bus``；测试里注入的替身服务常常 ``bus=None``，
        那就只走前两条，不影响调用方。
        """
        self.show_inline_error(message)
        self._log(message)
        if self.service is not None and self.service.bus is not None:
            self.service.bus.publish("ui.toast", {"text": message, "level": "warning"})

    def _reject_invalid(self, bad: list[str]) -> None:
        """非法输入：内联红字 + toast（用户看不到日志面板）。"""
        self._notify_user(f"有 {len(bad)} 行不是有效链接或本地文件：{bad[0][:60]}")

    def _profile_tab_index(self) -> int:
        """「主页批量」页签下标（按标题查，避免以后加页签后写死的 2 错位）。"""
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index) == "主页批量":
                return index
        return -1

    def _redirect_profile_links(self, blocked: list[str]) -> None:
        """合集/主页链接走错页签：中文引导 + 把链接送进「主页批量」（**不**自动扫描）。

        为什么切页签却不自动扫描：切页签是纯 UI 动作、零网络；扫描会真的发起请求
        （B 站 UP 主页还需要 cookies.txt）。用户误粘一行的代价应该是"看到一句提示"，
        不该是"程序替我先发了一次网络请求"——所以扫描仍然要用户自己点。
        """
        if len(blocked) == 1:
            head = f"{blocked[0]} 看起来是合集/主页链接（不是单个视频），已拦下未下载。"
        else:
            # 超过 3 条时内联提示只列前 3 条（QLabel 一行放不下），但条数要说清楚，
            # 剩下的靠下面逐条写进日志让用户自己查。
            shown = "、".join(blocked[:3])
            if len(blocked) > 3:
                shown += f" 等 {len(blocked)} 条"
            head = (
                f"这 {len(blocked)} 条看起来是合集/主页链接（不是单个视频），"
                f"已拦下未下载：{shown}。"
            )
        self._notify_user(
            head
            + "请切到「主页批量」页签粘贴，先扫描条目再按勾选下载；"
            "直接在这里下只会成功下载其中 1 条。"
        )
        # 逐条写进日志：内联提示会截断，用户要能查到"哪几条被拦了"
        for url in blocked:
            self._log(f"已拦下（合集/主页）：{url}")
        # 把第一条放进「主页批量」输入框（QLineEdit 单行）并切过去；
        # 多条时其余链接留在日志里，可逐条复制。
        if getattr(self, "profile_url", None) is not None:
            self.profile_url.setText(blocked[0])
        if len(blocked) > 1:
            self._log("其余合集链接见上，可逐条粘到「主页批量」输入框。")
        index = self._profile_tab_index()
        if index >= 0:
            self.tabs.setCurrentIndex(index)
        # 切过去之后视频页签那条红字就看不见了（它挂在视频页签里），
        # 所以在用户**落在**的页签上再留一句更短的提示：
        # 这个 label 平时是扫描进度位（_set_scan_busy 会清空），拿来提示"下一步"正合适。
        busy_label = getattr(self, "profile_busy_label", None)
        if busy_label is not None:
            busy_label.setText("合集已填入，点「扫描」")
            busy_label.setVisible(True)

    def show_inline_error(self, message: str) -> None:
        self.inline_error.setText(message)
        self.inline_error.setVisible(bool(message))

    def clear_inline_error(self) -> None:
        self.inline_error.setText("")
        self.inline_error.setVisible(False)

    # ---- 工具条收缩包装（S2，保留给窄窗口场景）----------------------------
    def _wrap_in_scroll(self, widget: QWidget, height: int = 44) -> QScrollArea:
        """把一排按钮包进横向滚动区：按钮保持自然尺寸，页面最小宽度不被顶穿。"""
        area = QScrollArea(self)
        area.setObjectName("ToolbarScroll")
        area.setWidgetResizable(False)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        area.setFixedHeight(height)
        area.setWidget(widget)
        return area

    # ---- 主题应用后重算页签内容的自然宽度 ---------------------------------
    def showEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        """首次显示时把内层 widget 的最小宽度钉到布局最小宽。

        为什么不能只在构造时算：QSS 是在 MainWindow ``__init__`` 末尾才 apply 的，
        构造期的 sizeHint / minimumSizeHint 反映的是**没有样式**的尺寸；
        带 padding 的复选框在样式生效后最小宽从 ~90 变成 ~109，若沿用旧宽度，
        布局会把复选框压到 ``minimumSizeHint`` 以下（真机实测 94 < 109）。
        """
        super().showEvent(event)
        self._apply_tab_content_min_width()
        self._sync_task_area()
        # 目录可能在两次显示之间被创建/删除：每次显示都按真实文件系统重算一次
        self._refresh_open_download_dir_button()
        # 页面在**隐藏状态**下被 resize 时宽度可能还是 0（未参与布局），折行判断会被跳过；
        # 真正显示出来时按当前宽度补判一次（窄窗口里切到下载中心就会走这条路径）。
        timer = getattr(self, "_adaptive_rows_timer", None)
        if timer is not None:
            timer.start()

    # ---- 任务区高度按实测最小高对齐 ---------------------------------------
    def _sync_task_toolbar_height(self) -> None:
        """工具条高度 = **内层 holder 真正需要的高度**（+ 横向滚动条），不钉死 34px。

        实测（1320×820 双栏，右栏 496）：工具条 ``minimumSizeHint`` = 58，
        原来是 ``setFixedHeight(34)``；面板一窄出横向滚动条，14px 从这 34 里扣，
        视口只剩 **20**，「取消 / 全取消 / 打开所在目录」（27px）被上下削平。

        ★ 1.6.0 真机 150% DPI 实测（缺陷：第二行被裁成 15 物理 px）：
        ``toolbar.minimumSizeHint()`` = **56**，而折行后内层 holder 的
        ``minimumSizeHint`` = **66**（31 + 间距 4 + 31）。也就是说
        ``QScrollArea`` 自报的最小高**不跟随** ``setWidget()`` 进去的内层 widget ——
        它报的仍是"上一次钉住的固定高"，拿它算需求就是自证（钉完 56 再问它，还是 56）。
        于是 ``setFixedHeight(56)`` 把第二行削掉 10 逻辑 px：UIA rect
        ``(1540,892,162,46)`` 实际只画到 y=923，没有下边框和圆角，字符下缘贴死白底。

        所以取三者最大值：常量下限、工具条自报、**内层 holder 自报**；
        横向滚动条真的出来时（面板被拖很窄）它占的高度也要算进来，否则视口又少一行。

        但"工具条自报"这一项有个陷阱（实测：同一进程里第二个窗口开始恒为 68）：
        ``QScrollArea`` 一旦被 ``setFixedHeight(68)`` 钉过，``minimumSizeHint()``
        就回报 **68** —— 它报的是"当前被钉住的高度"，于是 68 再也回不到 58
        （只升不降的棘轮）。而折行/取消折行的瞬间横向滚动条会闪现一次，正好把它顶上去。
        所以只要有 holder，就以 **holder 的最小高**为准（holder 是内容的全集，
        它已经把"滚动条出现导致的换行"算进去了）；只有拿不到 holder 时才退回自报值。
        """
        toolbar = self.task_toolbar_scroll
        holder = toolbar.widget()
        need = max(TASK_TOOLBAR_HEIGHT, toolbar.minimumSizeHint().height())
        if holder is not None:
            # 折行后的真实需求（含第二行）—— 这一项才是根因修复的关键
            need = max(need, holder.minimumSizeHint().height())
        hbar = toolbar.horizontalScrollBar()
        if self._task_toolbar_needs_hbar(toolbar, holder) and hbar is not None:
            need += hbar.height()
        changed = toolbar.minimumHeight() != need or toolbar.height() != need
        if changed:
            toolbar.setFixedHeight(need)
            # 复核一次：折行 / 取消折行的中间态里，"内容最小宽"会瞬时变大，
            # 横向滚动条跟着闪现 —— 那一刻把它的 10px 加进来，
            # 布局落定后必须再看一眼，否则会停在 68 而不是 58。
            if not getattr(self, "_toolbar_height_recheck", False):
                self._toolbar_height_recheck = True
                QTimer.singleShot(0, self._recheck_task_toolbar_height)

    def _task_toolbar_needs_hbar(self, toolbar, holder) -> bool:
        """工具条会不会出横向滚动条（决定要不要为它留高度）。

        用"内容最小宽 vs 视口宽"判，而不是只看 ``horizontalScrollBar().isVisible()``：
        后者的可见性由 ``QScrollArea`` 在布局里延后决定，折行中间态下会**短暂为真**，
        拿它当需求就会把 10px 永久加上去（实测同进程第二个窗口起恒为 68）。
        两者取"或"：真出了滚动条也一定留位置。
        """
        bar = toolbar.horizontalScrollBar()
        if bar is not None and bar.isVisible():
            return True
        if holder is None:
            return False
        viewport = toolbar.viewport().width()
        return viewport > 0 and holder.minimumSizeHint().width() > viewport

    def _recheck_task_toolbar_height(self) -> None:
        self._toolbar_height_recheck = False
        self._sync_task_toolbar_height()

    def _sync_task_empty_state_height(self) -> None:
        """空状态最小高 = 它按当前宽度真正需要的高度（说明文字会换行）。"""
        state = self.task_empty_state
        state.fit_wrapped_heights()
        layout = state.layout()
        need = 0
        if layout is not None:
            layout.invalidate()
            need = layout.minimumSize().height()
        need = max(need, state.minimumSizeHint().height())
        if state.minimumHeight() != need:
            state.setMinimumHeight(need)

    def _sync_task_area(self) -> None:
        """把任务区的两个「实测高度」同步到位（显示 / 尺寸变化时各跑一次）。"""
        # 按钮最小宽先跟上 QSS（padding 带 14px 边），再算工具条高度：
        # 顺序反了会用"被压小"的自然宽算出一行放得下，折行判断就永远不触发。
        self._sync_task_toolbar_buttons()
        self._sync_task_toolbar_height()
        # 总进度条是 Fixed 高度策略：布局按 sizeHint 给高度（实测 14），
        # 而它自己的 minimumSizeHint 是 15 —— 差 1px，同样是被削顶的那种。
        bar = self.overall_progress
        need = bar.minimumSizeHint().height()
        if bar.minimumHeight() != need:
            bar.setMinimumHeight(need)
        self._sync_task_empty_state_height()

    def _apply_tab_content_min_width(self) -> None:
        for index in range(self.tabs.count()):
            area = self.tabs.widget(index)
            if isinstance(area, ResponsiveScrollArea):
                area.refresh_content_minimum_width()
        self.profile_table.ensure_minimum_height()
        self._resize_course_panes()

    # ---- 主页批量 / 课程：操作行按宽度在"一行 / 两行"之间切 ----------------
    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self._sync_task_area()
        timer = getattr(self, "_adaptive_rows_timer", None)
        if timer is not None:
            timer.start()

    def _sync_adaptive_rows(self) -> None:
        """按**当前可用内容宽**决定哪些操作行需要折行。

        用页宽减固定内缩而不是直接量子控件宽：``resizeEvent`` 里子控件还是旧几何，
        而页签内容的"最小宽"又会被 :class:`ResponsiveScrollArea` 钉住（只升不降），
        两者都会让判断滞后或自相矛盾（行宽 = 自己被钉进去的最小宽，永远"放得下"）。
        """
        available = self.width() - TAB_CONTENT_INSET
        if available <= 0:
            return
        if getattr(self, "profile_actions_row", None) is not None:
            self._apply_profile_action_rows(available < PROFILE_ACTIONS_SINGLE_ROW_WIDTH)
        if getattr(self, "course_params_row", None) is not None:
            self._apply_course_param_rows(available < COURSE_PARAMS_SINGLE_ROW_WIDTH)
        # 任务区工具条：按**视口实测宽**（不是页宽）决定要不要把「打开所在目录」折行。
        toolbar = getattr(self, "task_toolbar_scroll", None)
        if toolbar is not None:
            viewport = toolbar.viewport().width()
            if viewport > 0:
                self._apply_task_toolbar_rows(
                    viewport < self._task_toolbar_single_row_width()
                )
            # ★ 这里再同步一次高度：本方法是**延时 0ms 定时器**里的回调，
            # 跑的时候布局已经落定 —— 横向滚动条到底出没出来，此刻才是准的。
            # 不在 resizeEvent 里当场算：折行/换行过程中滚动条会瞬时出现，
            # 那时按"多一条滚动条"把高度加上去，之后就再没人把它减回来
            # （实测 1320 档因此停在 72 而不是 58，任务表白丢 14px）。
            self._sync_task_toolbar_height()

    def _task_toolbar_single_row_width(self) -> int:
        """工具条"一行放下全部按钮"所需的宽（与当前是否已折行无关）。

        为什么逐控件累加而不是问某个布局的 ``sizeHint``：折行后控件被搬到了另一
        个布局里，那个布局的 ``sizeHint`` 只反映"当前这一行"，拿它判断会自我确认。
        """
        layout = self.task_toolbar_row.layout()
        spacing = layout.spacing() if layout is not None else 6
        items = [
            self.task_toolbar_caption,
            self.btn_cancel,
            self.btn_cancel_all,
            self.btn_open_folder,
        ]
        total = sum(max(w.sizeHint().width(), w.minimumWidth()) for w in items)
        total += spacing * (len(items) - 1)
        if self.overall_progress.isVisible():
            total += self.overall_progress.width() + spacing
        return total

    def _apply_task_toolbar_rows(self, narrow: bool) -> None:
        """窄视口把「打开所在目录」折到第二行（不出现右缘裁切，也不出横向滚动条）。"""
        if narrow == self._task_toolbar_two_rows:
            return
        target = self.task_toolbar_extra_layout if narrow else self.task_toolbar_row.layout()
        if target is not None:
            target.addWidget(self.btn_open_folder, 0)
        self.task_toolbar_extra_row.setVisible(narrow)
        self.task_toolbar_row.updateGeometry()
        self.task_toolbar_extra_row.updateGeometry()
        # ``ResponsiveScrollArea`` 内层最小宽"只升不降"：折行后先清零再重算，
        # 否则旧的最小宽会被原样钉回去 → 横向滚动条照旧（= 那条 1px 线）。
        inner = self.task_toolbar_scroll.widget()
        if inner is not None:
            inner.setMinimumWidth(0)
            layout = inner.layout()
            if layout is not None:
                layout.invalidate()
                layout.activate()
        self.task_toolbar_scroll.refresh_content_minimum_width()
        self._task_toolbar_two_rows = narrow
        self._sync_task_toolbar_height()
        self.task_toolbar_scroll.updateGeometry()

    def _sync_task_toolbar_buttons(self) -> None:
        """按钮最小宽 = 自身实测自然宽（QSS padding 变化 / DPI 变化后自动跟上）。

        写死 52/62/98 时，「打开所在目录」的自然宽 108（150% DPI 162）被压到 98，
        右边框与圆角直接画不出来 —— 用户看到的就是"右缘被裁掉一条"。
        """
        for button in (self.btn_cancel, self.btn_cancel_all, self.btn_open_folder):
            need = max(button.sizeHint().width(), button.minimumSizeHint().width())
            if button.minimumWidth() != need:
                button.setMinimumWidth(need)

    def _reflow_row(
        self,
        *,
        narrow: bool,
        previous: bool,
        main_row: QWidget,
        main_layout,
        extra_layout,
        extra_row: QWidget,
        movers: tuple[QWidget, ...],
        tab_title: str,
    ) -> bool:
        """在"主行 / 次行"两套 QHBoxLayout 之间搬同一批控件（不重建、不重父到别的页面）。

        Args:
            narrow: 目标状态（True = 折成两行）。
            previous: 上一轮状态；相同就直接返回，避免每次 resize 都动布局。
            movers: 折行时才移动的控件（顺序即所在行的显示顺序）。

        Returns:
            新的状态（与传入的 ``narrow`` 一致）。
        """
        if narrow == previous:
            return previous

        target = extra_layout if narrow else main_layout
        for widget in movers:
            target.addWidget(widget, 0)
        extra_row.setVisible(narrow)
        main_row.updateGeometry()
        extra_row.updateGeometry()

        index = self._tab_index(tab_title)
        self._reset_tab_content_min_width(index)
        # 布局缓存可能还没刷新：下一拍再算一次（幂等，见 _flush_pending_min_width）
        self._pending_min_width_tab = index
        timer = getattr(self, "_min_width_timer", None)
        if timer is not None:
            timer.start()
        return narrow

    def _flush_pending_min_width(self) -> None:
        index = getattr(self, "_pending_min_width_tab", -1)
        self._pending_min_width_tab = -1
        if index >= 0:
            self._reset_tab_content_min_width(index)

    def _apply_profile_action_rows(self, narrow: bool) -> None:
        """窄宽度把「恢复批次 / 取消整批 / 显示 ID-URL 列」折到第二行。"""
        self._profile_actions_two_rows = self._reflow_row(
            narrow=narrow,
            previous=self._profile_actions_two_rows,
            main_row=self.profile_actions_row,
            main_layout=self.profile_actions_layout,
            extra_layout=self.profile_actions_extra_layout,
            extra_row=self.profile_actions_extra_row,
            movers=(
                self.btn_resume_batch,
                self.btn_cancel_batch,
                self.profile_extra_columns,
            ),
            tab_title="主页批量",
        )

    def _apply_course_param_rows(self, narrow: bool) -> None:
        """窄宽度把「范围 / 速度 / 跳过已下载」折到第二行。"""
        self._course_params_two_rows = self._reflow_row(
            narrow=narrow,
            previous=self._course_params_two_rows,
            main_row=self.course_params_row,
            main_layout=self.course_params_layout,
            extra_layout=self.course_params_extra_layout,
            extra_row=self.course_params_extra_row,
            movers=(
                self.course_scope_label,
                self.course_scope,
                self.course_speed_label,
                self.course_speed,
                self.course_skip_downloaded,
            ),
            tab_title="课程下载",
        )

    def _tab_index(self, title: str) -> int:
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index) == title:
                return index
        return -1

    def _reset_tab_content_min_width(self, index: int) -> None:
        """行内重排后允许页签内容重新计算最小宽（``ResponsiveScrollArea`` 默认只升不降）。"""
        if index < 0:
            return
        area = self.tabs.widget(index)
        if not isinstance(area, ResponsiveScrollArea):
            return
        inner = area.widget()
        if inner is not None:
            # 先把刚搬过控件的布局跑一遍并清缓存：否则下面算到的还是"折行前"的最小宽，
            # 等于把旧值钉回去（实测 694px 会被原样写回，横向滚动条照旧）。
            layout = inner.layout()
            if layout is not None:
                layout.invalidate()
                layout.activate()
            # 折行会把"自然最小宽"真正降下来，必须先清掉上一次钉住的值
            inner.setMinimumWidth(0)
        area.refresh_content_minimum_width()

    def _resize_course_panes(self) -> None:
        """按当前宽度重算课程三栏比例（构造期控件还没有真实宽度，比例会塌）。

        不重算的话 QSplitter 会把左栏压到 ``minimumWidth``（实测 128px），
        ``stretchFactor`` 只在"有多余空间时"生效，救不回被压到最小的一栏。
        """
        splitter = getattr(self, "course_splitter", None)
        panes = getattr(self, "course_panes", None)
        if splitter is None or panes is None:
            return
        total = max(COURSE_LEFT_MIN_WIDTH + COURSE_CENTER_MIN_WIDTH, splitter.width())
        left = max(COURSE_LEFT_MIN_WIDTH, int(total * 0.38))
        splitter.setSizes([left, max(COURSE_CENTER_MIN_WIDTH, total - left)])
        height = max(COURSE_PANE_MIN_HEIGHT + COURSE_BOTTOM_MIN_HEIGHT, panes.height())
        top = int(height * 0.58)
        panes.setSizes([top, max(COURSE_BOTTOM_MIN_HEIGHT, height - top)])
