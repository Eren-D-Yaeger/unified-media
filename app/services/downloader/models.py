"""下载域数据模型（纯 Python，零 Qt 依赖）。

这些 dataclass 是服务层与 UI 层之间**唯一**的数据契约：
UI 只读这些字段，服务层负责填充；因此 V4 的表格、V5 的入库都从这里取数。
"""

from __future__ import annotations

import enum
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class TaskState(str, enum.Enum):
    """任务状态机。"""

    PENDING = "pending"
    RUNNING = "running"
    POSTPROCESSING = "postprocessing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in (TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED)

    @property
    def label(self) -> str:
        return {
            TaskState.PENDING: "等待中",
            TaskState.RUNNING: "下载中",
            TaskState.POSTPROCESSING: "后处理中",
            TaskState.COMPLETED: "已完成",
            TaskState.FAILED: "失败",
            TaskState.CANCELLED: "已取消",
        }[self]


class DownloadKind(str, enum.Enum):
    """各类下载入口 + 格式转换。"""

    VIDEO = "video"
    IMAGE = "image"
    #: 已知直链（抖音等）：地址本身带签名，**不经 yt-dlp**，
    #: 由 ``app.services.downloader.http_downloader`` 用 requests 流式搬运。
    #: 由 UI 先用 :class:`~app.adapters.douyin_grabber.DouyinGrabber` 换出真实地址再提交。
    DIRECT = "direct"
    PROFILE = "profile"
    PLAYLIST = "playlist"
    COURSE = "course"
    CONVERT = "convert"


#: 画质档位 → yt-dlp 格式选择器（与旧下载器 QUALITY_OPTIONS 对齐）
QUALITY_FORMAT_SELECTORS: dict[str, str] = {
    "最佳画质": "bestvideo*+bestaudio/best",
    "1080P": "bestvideo*[height<=1080]+bestaudio/best[height<=1080]/best",
    "720P": "bestvideo*[height<=720]+bestaudio/best[height<=720]/best",
    "480P": "bestvideo*[height<=480]+bestaudio/best[height<=480]/best",
    "仅音频MP3": "bestaudio/best",
}

AUDIO_QUALITY: str = "仅音频MP3"

#: 落盘模板：**带 [%(id)s]** 是"最终路径三重保险"的第三重（反查用）
OUTPUT_TEMPLATE: str = "%(title).120s [%(id)s].%(ext)s"

#: 拿到最终真实路径的标记（第一重保险）
FINAL_PATH_MARKER: str = "__DOWNLOADED_FILE__"


@dataclass
class DownloadOptions:
    """一次下载的可调参数（UI 设置页直接映射到这里）。"""

    output_dir: Path
    quality: str = "最佳画质"
    kind: DownloadKind = DownloadKind.VIDEO
    concurrency: int = 3
    proxy: str = ""
    cookie_file: str = ""
    write_thumbnail: bool = False
    write_metadata: bool = False
    write_subtitles: bool = False
    audio_only: bool = False
    playlist_limit: int = 0
    retries: int = 3
    concurrent_fragments: int = 4
    keep_original: bool = False
    # ---- 防盗链 / 命名（G4：课程视频必须带 Referer，否则 CDN 403）----------
    #: 传给 yt-dlp 的 ``--referer``；空 = 不加该参数（普通站点不需要）
    referer: str = ""
    #: 覆盖 ``OUTPUT_TEMPLATE``（课程要「序号.标题.mp4」，不要 ``[%(id)s]`` 后缀）
    output_template: str = ""
    # ---- 图片管线专用（DownloadKind.IMAGE）--------------------------------
    #: 每个链接单独建子目录（图集/作品页必需）
    per_link_folder: bool = False
    #: 最小尺寸过滤：宽和高都要 >= 该值（0 = 不过滤）
    min_image_size: int = 0
    #: 图片并发**张数**（与视频并发解耦：图片是大量小文件，4 张并行更合适）
    image_concurrency: int = 4
    #: 下载完成后**自动修复** PR 不兼容的产物（转封装 / 仅音频转码 / 重编码）。
    #: **默认 False**：只检查并写中文提示，不动用户文件。开启后产物另存
    #: ``<stem>_pr.mp4``，原文件保留（见 ``media_compat.build_fix_command``）。
    auto_convert_incompatible: bool = False

    def normalized(self) -> "DownloadOptions":
        """收敛非法值（并发、重试、路径）。

        QA S2：``output_dir`` 必须绝对化并消掉 ``..``——否则
        ``..\\..\\Windows\\System32`` 这类值会原样通过，随后被 ``mkdir``。
        真正的"系统目录拦截"在 :func:`assert_safe_output_dir` 里做。
        """
        self.output_dir = Path(
            os.path.abspath(os.path.expandvars(os.path.expanduser(str(self.output_dir))))
        )
        self.concurrency = max(1, min(8, int(self.concurrency or 1)))
        self.retries = max(0, min(10, int(self.retries or 0)))
        self.concurrent_fragments = max(1, min(16, int(self.concurrent_fragments or 1)))
        self.per_link_folder = bool(self.per_link_folder)
        self.min_image_size = max(0, min(8192, int(self.min_image_size or 0)))
        self.image_concurrency = max(1, min(16, int(self.image_concurrency or 4)))
        self.output_dir = Path(self.output_dir)
        return self


@dataclass
class DownloadProgress:
    """进度快照（供回调/事件使用）。"""

    percent: float = 0.0
    speed: str = ""
    eta: str = ""
    downloaded: str = ""
    total: str = ""
    stage: str = "downloading"

    def as_dict(self) -> dict[str, Any]:
        return {
            "percent": round(self.percent, 2),
            "speed": self.speed,
            "eta": self.eta,
            "downloaded": self.downloaded,
            "total": self.total,
            "stage": self.stage,
        }


@dataclass
class DownloadResult:
    """任务结果。

    ``final_path`` 必须是**后处理之后**存在性校验过的真实路径；
    ``verified`` 表示这一步真的做过了（用 ``Path.is_file()`` 检查）。

    图片任务额外用 ``files`` 给出本次落地的**全部**文件路径
    （``final_path`` 此时是目录或首张文件，保持对 UI 的接口不变）。
    """

    ok: bool
    final_path: str = ""
    verified: bool = False
    already_existed: bool = False
    error: str = ""
    exit_code: int | None = None
    attempts: int = 1
    raw_lines: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    #: 跳过（已下载过 / 类型不支持 / 受版权保护拒绝）——**不计入失败**
    skipped: bool = False
    #: 被用户停止（取取消）——既不是成功也不是失败
    cancelled: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "final_path": self.final_path,
            "verified": self.verified,
            "already_existed": self.already_existed,
            "error": self.error,
            "exit_code": self.exit_code,
            "attempts": self.attempts,
            "files": list(self.files),
            "skipped": self.skipped,
            "cancelled": self.cancelled,
        }


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass
class DownloadTask:
    """一个下载任务（队列元素）。"""

    url: str
    options: DownloadOptions
    kind: DownloadKind = DownloadKind.VIDEO
    title: str = ""
    task_id: str = field(default_factory=new_task_id)
    state: TaskState = TaskState.PENDING
    progress: float = 0.0
    speed: str = ""
    eta: str = ""
    stage: str = ""
    message: str = ""
    final_path: str = ""
    error: str = ""
    attempts: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    cancel_requested: bool = False
    raw_log: list[str] = field(default_factory=list)
    #: 图片任务落地的全部文件（视频任务为空）；UI 用它显示"结果 N 张"
    files: list[str] = field(default_factory=list)
    # ---- 智能下载（smart）----------------------------------------------
    # 两个字段都有默认值且排在最后：现有 ``DownloadTask(url=..., options=...)``
    # 的位置参数调用（tests/gui、tests/unit 里的直接构造）不受影响。
    #: 由服务层自动判定 kind，并在失败时自动换类型重试一次
    smart: bool = False
    #: 已经用掉那次兜底重试（防止 A→B→A 无限循环）
    fallback_used: bool = False

    # ---- 状态迁移 -------------------------------------------------------
    def mark_running(self) -> None:
        self.state = TaskState.RUNNING
        self.started_at = time.time()
        self.attempts += 1
        self.message = "开始下载"

    def mark_progress(self, progress: DownloadProgress) -> None:
        # QA S5：yt-dlp 偶发打印 >100%（分片重试累计），一律夹到 100
        self.progress = max(0.0, min(100.0, progress.percent))
        self.speed = progress.speed
        self.eta = progress.eta
        self.stage = progress.stage
        if progress.stage == "merging":
            self.state = TaskState.POSTPROCESSING

    def mark_completed(self, final_path: str) -> None:
        self.state = TaskState.COMPLETED
        self.final_path = final_path
        self.progress = 100.0
        self.finished_at = time.time()
        self.message = "已完成"

    def mark_failed(self, error: str) -> None:
        self.state = TaskState.FAILED
        self.error = error
        self.finished_at = time.time()
        self.message = f"失败：{error}"

    def mark_cancelled(self) -> None:
        self.state = TaskState.CANCELLED
        self.finished_at = time.time()
        self.message = "已取消"

    @property
    def duration(self) -> float:
        if self.started_at is None:
            return 0.0
        return (self.finished_at or time.time()) - self.started_at


# ---------------------------------------------------------------------------
# 输出目录安全守卫（QA S2）
# ---------------------------------------------------------------------------
#: 禁止自动建目录的系统位置（用户当然可以主动选别处，但**自动**创建不行）
_FORBIDDEN_ROOTS: tuple[str, ...] = (
    "SystemRoot",
    "windir",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "ProgramData",
    "SystemDrive",
)


class UnsafeOutputDirectory(ValueError):
    """输出目录落在系统受保护位置（拒绝自动创建）。"""


def _forbidden_trees() -> list[Path]:
    """返回"整棵子树都禁止"的目录（系统目录、Program Files 等）。"""
    roots: list[Path] = []
    for name in _FORBIDDEN_ROOTS:
        if name == "SystemDrive":
            continue  # 盘根只禁止自身，不能禁止 C:\ 下所有用户目录
        value = os.environ.get(name)
        if not value:
            continue
        try:
            roots.append(Path(value).resolve())
        except (OSError, ValueError):
            continue
    return roots


def _forbidden_exact() -> list[Path]:
    """返回"只禁止自身"的位置：系统盘根（C:\\）。"""
    value = os.environ.get("SystemDrive")
    if not value:
        return []
    try:
        return [Path(value.rstrip("\\/") + os.sep).resolve()]
    except (OSError, ValueError):
        return []


def assert_safe_output_dir(path: str | Path) -> Path:
    """校验输出目录不在系统受保护位置；返回规范化后的绝对路径。

    规则：拒绝 ``%SystemRoot%`` / ``%ProgramFiles%`` / ``%ProgramFiles(x86)%`` /
    ``%ProgramData%`` / 系统盘根（``C:\\``）**及其子目录**，因为这些都是"自动建目录"
    的高风险位置。用户手动指定的普通位置（如 ``D:\\Downloads``）一律允许。

    Raises:
        UnsafeOutputDirectory: 命中黑名单。
    """
    normalized = Path(os.path.abspath(os.path.expandvars(os.path.expanduser(str(path)))))
    try:
        resolved = normalized.resolve()
    except OSError:
        resolved = normalized

    for root in _forbidden_exact():
        if resolved == root:
            raise UnsafeOutputDirectory(
                f"拒绝在系统盘根自动创建下载目录：{resolved}。请改到用户目录，例如 D:\\Downloads\\UnifiedMedia。"
            )
    for root in _forbidden_trees():
        if resolved == root or root in resolved.parents:
            raise UnsafeOutputDirectory(
                f"拒绝在系统受保护目录自动创建下载目录：{resolved}（命中 {root}）。"
                "请改到用户目录，例如 D:\\Downloads\\UnifiedMedia。"
            )
    return normalized
