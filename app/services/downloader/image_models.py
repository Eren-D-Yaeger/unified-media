"""图片下载域数据模型（纯 Python，零 Qt 依赖）。

这些 dataclass 是**图片管线**与 `DownloaderService` / UI 之间的契约：
`DownloaderService` 把 `DownloadOptions` 映射成 :class:`ImageOptions`，
管线返回 :class:`ImageBatchResult`，服务层再把结果折算成
`DownloadResult.final_path` + `DownloadResult.files`。

设计来源（旧项目 `image_downloader.py`，只搬设计不逐字复制）：
- `ImageDownloadOptions` → :class:`ImageOptions`（并发 / 每链接子目录 / 重试）
- `ImageItem` → :class:`ImageTask`（单张待下载图片 + 目标路径）
- 下载成功/失败/跳过的三态记账 → :class:`ImageResult` 的 ``ok`` / ``skipped``
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

#: 可下载的图片扩展名（对齐旧项目 `IMAGE_EXTENSIONS`，另补 bmp）。
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {"jpg", "jpeg", "png", "webp", "avif", "gif", "bmp"}
)

#: 带点的后缀集合（判断"这个 URL 是不是直链图片"用）。
IMAGE_SUFFIXES: frozenset[str] = frozenset(f".{value}" for value in IMAGE_EXTENSIONS)

#: 图片站点的常见 UA（不少 CDN 对默认 `python-requests/x` 直接 403）。
DEFAULT_USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

DEFAULT_IMAGE_CONCURRENCY: int = 4
DEFAULT_TIMEOUT: float = 20.0
DEFAULT_RETRIES: int = 3
MAX_IMAGE_CONCURRENCY: int = 16


class ImageErrorCode(str, Enum):
    """图片管线的可判定错误码（旧项目 `ImageErrorCode` 的子集 + 新增）。"""

    NETWORK = "IMAGE_NETWORK"
    HTTP = "IMAGE_HTTP"
    FORBIDDEN = "IMAGE_FORBIDDEN"
    RATE_LIMITED = "IMAGE_RATE_LIMITED"
    AUTH_REQUIRED = "IMAGE_AUTH_REQUIRED"
    CONTENT_LENGTH_MISMATCH = "IMAGE_CONTENT_LENGTH_MISMATCH"
    NOT_AN_IMAGE = "IMAGE_NOT_AN_IMAGE"
    TOO_SMALL = "IMAGE_TOO_SMALL"
    NO_IMAGE_FOUND = "IMAGE_NO_IMAGE_FOUND"
    PAGE_PARSE_ERROR = "IMAGE_PAGE_PARSE_ERROR"
    WRITE_FAILED = "IMAGE_WRITE_FAILED"
    CANCELLED = "IMAGE_CANCELLED"
    INTERNAL = "IMAGE_INTERNAL"


class ImagePipelineError(RuntimeError):
    """图片管线异常（带稳定错误码，便于 UI 分类显示）。"""

    def __init__(self, code: ImageErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code

    @property
    def code_value(self) -> str:
        return self.code.value


@dataclass
class ImageOptions:
    """一次图片批次的参数（UI 三个控件 → 这里）。"""

    output_dir: Path
    #: 同时下载的图片张数（不是链接数）
    concurrency: int = DEFAULT_IMAGE_CONCURRENCY
    #: 每个链接单独建子目录（图集/作品页必需）
    per_link_folder: bool = False
    #: 最小尺寸过滤（宽高都要 >= 该值；0 = 不过滤）
    min_width: int = 0
    min_height: int = 0
    #: 单次 HTTP 请求超时（秒）
    timeout: float = DEFAULT_TIMEOUT
    #: 单张图片的重试次数（含首次）
    retries: int = DEFAULT_RETRIES
    user_agent: str = DEFAULT_USER_AGENT
    proxy: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    #: 历史文件路径覆盖（测试注入用；None → `%LOCALAPPDATA%\\UnifiedMedia\\history\\images.json`）
    history_file: Path | None = None
    #: 是否使用历史做去重（测试里可关掉，避免污染用户真实历史）
    use_history: bool = True

    def normalized(self) -> "ImageOptions":
        """收敛非法值（并发/重试/超时/尺寸/路径）。"""
        self.output_dir = Path(
            os.path.abspath(os.path.expandvars(os.path.expanduser(str(self.output_dir))))
        )
        self.concurrency = max(1, min(MAX_IMAGE_CONCURRENCY, int(self.concurrency or 1)))
        self.retries = max(1, min(10, int(self.retries or 1)))
        self.timeout = max(1.0, min(300.0, float(self.timeout or DEFAULT_TIMEOUT)))
        self.min_width = max(0, int(self.min_width or 0))
        self.min_height = max(0, int(self.min_height or 0))
        return self

    @classmethod
    def with_min_edge(cls, output_dir: str | Path, edge: int = 0, **kwargs: Any) -> "ImageOptions":
        """用单个"最小边"参数构造（UI 只有一个"最小尺寸"输入框）。"""
        return cls(
            output_dir=Path(output_dir),
            min_width=max(0, int(edge or 0)),
            min_height=max(0, int(edge or 0)),
            **kwargs,
        )


@dataclass
class ImageTask:
    """一张待下载图片（解析阶段的产物，下载阶段的输入）。"""

    url: str
    source_url: str = ""
    title: str = ""
    index: int = 1
    dest: Path | None = None
    declared_width: int = 0
    declared_height: int = 0
    quality: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "source_url": self.source_url,
            "title": self.title,
            "index": self.index,
            "dest": str(self.dest) if self.dest else "",
        }


@dataclass
class ImageResult:
    """单张图片的结果（三态：成功 / 去重跳过 / 失败）。"""

    url: str
    ok: bool = False
    #: ``skipped=True`` 表示"本地已有，本次没有重新下载"（``ok`` 仍为 True）
    skipped: bool = False
    path: Path | None = None
    bytes: int = 0
    sha256: str = ""
    width: int = 0
    height: int = 0
    error: str = ""
    error_code: str = ""
    source_url: str = ""
    attempts: int = 0
    elapsed: float = 0.0
    #: 结果说明（人话/可判定）：``downloaded`` / ``history-same-dir`` /
    #: ``copied-from-history`` / ``duplicate-content`` …
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "ok": self.ok,
            "skipped": self.skipped,
            "path": str(self.path) if self.path else "",
            "bytes": self.bytes,
            "sha256": self.sha256,
            "width": self.width,
            "height": self.height,
            "error": self.error,
            "error_code": self.error_code,
            "reason": self.reason,
        }


@dataclass
class ImageProgress:
    """进度快照（服务层转成 `DownloadProgress`）。"""

    done: int = 0
    total: int = 0
    message: str = ""
    stage: str = "downloading"

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return max(0.0, min(100.0, self.done * 100.0 / self.total))

    def as_dict(self) -> dict[str, Any]:
        return {
            "done": self.done,
            "total": self.total,
            "percent": round(self.percent, 2),
            "message": self.message,
            "stage": self.stage,
        }


@dataclass
class ImageBatchResult:
    """一次 `run_batch` 的完整结果。"""

    results: list[ImageResult] = field(default_factory=list)
    directories: list[Path] = field(default_factory=list)
    links: int = 0
    cancelled: bool = False

    # ---- 分类视图 -------------------------------------------------------
    @property
    def downloaded(self) -> list[ImageResult]:
        """本次真正落盘的新文件。"""
        return [r for r in self.results if r.ok and not r.skipped and r.path is not None]

    @property
    def existing(self) -> list[ImageResult]:
        """因去重被跳过、但本地确实存在的文件。"""
        return [r for r in self.results if r.ok and r.skipped and r.path is not None]

    @property
    def failed(self) -> list[ImageResult]:
        return [r for r in self.results if not r.ok]

    @property
    def files(self) -> list[Path]:
        """本次新落盘的文件（按解析顺序）。"""
        return [r.path for r in self.downloaded if r.path is not None]

    @property
    def all_files(self) -> list[Path]:
        """新落盘 + 去重命中的本地文件（UI 展示 / 入库都用这个）。"""
        return [r.path for r in (*self.downloaded, *self.existing) if r.path is not None]

    @property
    def ok(self) -> bool:
        return bool(self.all_files) or bool(self.directories and self.downloaded)

    @property
    def error_summary(self) -> str:
        """失败原因摘要（首个错误 + 总数），服务层写进 `DownloadTask.error`。"""
        failures = self.failed
        if not failures:
            return ""
        first = failures[0]
        prefix = f"[{first.error_code}] " if first.error_code else ""
        suffix = f"（共 {len(failures)} 张失败）" if len(failures) > 1 else ""
        return f"{prefix}{first.error or '下载失败'}{suffix}"

    def primary_path(self) -> Path | None:
        """最终路径：优先"每链接子目录"的目录，其次首张文件。"""
        if self.directories:
            return self.directories[0]
        files = self.all_files
        return files[0] if files else None

    def summary(self) -> dict[str, Any]:
        return {
            "links": self.links,
            "downloaded": len(self.downloaded),
            "skipped": len(self.existing),
            "failed": len(self.failed),
            "cancelled": self.cancelled,
        }
