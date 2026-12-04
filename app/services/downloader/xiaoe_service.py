"""小鹅通课程下载服务（纯 Python，零 Qt 依赖）。

分层（见 ``docs/design/XIAOE_MIGRATION.md`` §16.1）::

    XiaoeService   编排：扫描 / 单节 / 批量 / 取消 / 历史 / 入库
      ├─ XiaoeClient     HTTP 契约（6 端点，收敛成一张常量表）+ 限速 + 错误归一
      ├─ XiaoeHistory    .xiaoe_history.json 判重（见 xiaoe_history.py）
      ├─ DownloaderService  复用（视频任务队列 / 并发 / 取消 / 最终路径四重校验）
      └─ MediaLibraryService 复用（入库，origin=course）

合规硬约束（写进代码，不是注释承诺）：
- ``is_permission != 1`` → :class:`XiaoeErrorCode.NO_PERMISSION`，**整门课中止**，不产出任何文件；
- ``is_drm != 0``（含字段缺失 = 不可判定）→ :class:`XiaoeErrorCode.DRM_BLOCKED`，拒绝下载；
  ``allow_drm`` 默认 ``False``，只允许由配置文件注入，**不暴露到 UI**；
- 接口限速 ≥ 0.4s（CDN 下载不经过此限速）；
- Cookie 只从本机 Netscape 文件读，**永不进日志**（只记长度/名字集合）；
- 只处理 ``resource_type ∈ {3 视频, 51 文档}``，其余显式跳过并记入 ``catalog.skipped``。

**不实现**：破解 DRM、伪造/逆向 ``play_sign``、绕过 ``is_permission``、枚举未授权
``resource_id``、账号池 / Cookie 共享、绕过时效签名、UA/代理池规避风控、删水印。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from app.services.downloader.models import DownloadKind, DownloadOptions, DownloadResult, TaskState
from app.services.downloader.xiaoe_history import XiaoeHistory

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
#: 与浏览器一致的 UA（不轮换、不伪造指纹；仅保持与登录态来源浏览器一致）
USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

#: 视频小节
RESOURCE_TYPE_VIDEO: int = 3
#: 文档小节
RESOURCE_TYPE_DOCUMENT: int = 51
#: 唯一允许处理的两类资源（其余一律显式跳过并记录）
SUPPORTED_RESOURCE_TYPES: tuple[int, ...] = (RESOURCE_TYPE_VIDEO, RESOURCE_TYPE_DOCUMENT)

#: 目录接口分页大小（平台无翻页语义，超过该值会告警，见 §19.2 R-3）
PAGE_SIZE: int = 200
#: 文档下载最多尝试次数（每次重试都换新签名链接）
DOCUMENT_MAX_ATTEMPTS: int = 3
#: 文档下载分块大小（256 KB）
DOCUMENT_CHUNK: int = 256 * 1024
#: 接口限速下限（秒）：任何档位都不得低于该值
API_MIN_INTERVAL_FLOOR: float = 0.4

#: 单集视频默认参数（视频分片并发由速度档位控制，重试次数固定）
VIDEO_RETRIES: int = 10

#: 单个下载任务等待上限（6 小时）：防止 worker 意外死掉时批量线程永久挂住
#: 注意：它被用作 ``_await_task`` 的默认参数，必须在类定义之前求值。
TASK_WAIT_LIMIT: float = 6 * 60 * 60.0

#: 课程产物落盘模板：**不带 [%(id)s]**——旧实现用「序号.标题.mp4」，
#: 最终路径由 ``build_lesson_paths`` 决定，下载器只用它拼文件名。
COURSE_OUTPUT_TEMPLATE: str = "%(title).120s.%(ext)s"

_COURSE_ID_RE = re.compile(r"(course_[A-Za-z0-9]+)")
_ILLEGAL_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_WHITESPACE_RE = re.compile(r"\s+")


class XiaoeErrorCode(str, Enum):
    """可区分的失败原因（旧实现糊成一句话，这里拆开供 UI 分别引导）。"""

    BAD_URL = "bad_url"
    AUTH_EXPIRED = "auth_expired"
    NO_PERMISSION = "no_permission"
    COURSE_UNAVAILABLE = "unavailable"
    DRM_BLOCKED = "drm_blocked"
    UNSUPPORTED_TYPE = "unsupported"
    NETWORK = "network"
    PARSE = "parse"


class XiaoeError(RuntimeError):
    """课程链路统一异常：``code`` 供 UI 分支，``str(exc)`` 给用户看。"""

    def __init__(self, code: XiaoeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code.value, "message": str(self)}


# ---------------------------------------------------------------------------
# 数据模型（纯 dataclass，零 Qt）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class XiaoeReference:
    """课程引用（解析结果）。

    ``course_url`` 同时是「登录窗口跳转地址」和所有接口请求的 Referer。
    """

    host: str
    app_id: str
    course_id: str
    source_url: str = ""

    @property
    def course_url(self) -> str:
        return (
            f"{self.host}/p/course/ecourse/{self.course_id}"
            f"?app_id={self.app_id}&sub_course_list_mode=0"
        )

    @property
    def cdn_referer(self) -> str:
        """CDN / yt-dlp 用的 Referer：**host 根**（不是课程页，见 §8.2）。"""
        return f"{self.host}/"


@dataclass(frozen=True)
class XiaoeLesson:
    """一个小节（视频或文档）。"""

    chapter_index: int
    chapter_title: str
    lesson_index: int
    title: str
    resource_id: str
    resource_type: int
    duration_seconds: int = 0

    @property
    def key(self) -> str:
        """历史主键 = ``resource_id``。"""
        return self.resource_id

    @property
    def is_video(self) -> bool:
        return self.resource_type == RESOURCE_TYPE_VIDEO

    @property
    def is_document(self) -> bool:
        return self.resource_type == RESOURCE_TYPE_DOCUMENT

    @property
    def type_label(self) -> str:
        if self.is_video:
            return "视频"
        if self.is_document:
            return "文档"
        return f"类型{self.resource_type}"

    @property
    def duration_label(self) -> str:
        total = int(self.duration_seconds or 0)
        if total <= 0:
            return "--"
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "chapter_index": self.chapter_index,
            "chapter_title": self.chapter_title,
            "lesson_index": self.lesson_index,
            "title": self.title,
            "resource_id": self.resource_id,
            "resource_type": self.resource_type,
            "duration_seconds": self.duration_seconds,
            "key": self.key,
            "type_label": self.type_label,
            "duration_label": self.duration_label,
        }


@dataclass
class XiaoeCatalog:
    """课程目录（章 → 节两层，无递归）。"""

    title: str
    reference: XiaoeReference
    chapters: list[tuple[str, int]] = field(default_factory=list)
    lessons: list[XiaoeLesson] = field(default_factory=list)
    #: (标题, 跳过原因)——类型不支持 / DRM 拦截等，**必须留痕，不得静默**
    skipped: list[tuple[str, str]] = field(default_factory=list)
    #: 扫描被用户中途停止（此时目录可能不完整）
    stopped: bool = False

    @property
    def lesson_count(self) -> int:
        return len(self.lessons)

    @property
    def chapter_count(self) -> int:
        return len(self.chapters)

    def lessons_by_chapter(self) -> list[tuple[str, list[XiaoeLesson]]]:
        """按章分组（保持原顺序），供左侧目录树渲染。"""
        groups: list[tuple[str, list[XiaoeLesson]]] = []
        for lesson in self.lessons:
            if groups and groups[-1][0] == lesson.chapter_title:
                groups[-1][1].append(lesson)
            else:
                groups.append((lesson.chapter_title, [lesson]))
        return groups


@dataclass(frozen=True)
class XiaoeSpeedPreset:
    """速度预设：接口永远温和，提速空间留给 CDN。"""

    label: str
    parallel_lessons: int
    concurrent_fragments: int
    api_min_interval: float


SPEED_PRESETS: tuple[XiaoeSpeedPreset, ...] = (
    XiaoeSpeedPreset("稳妥", 1, 4, 1.2),
    XiaoeSpeedPreset("标准（推荐）", 3, 8, 0.6),
    XiaoeSpeedPreset("快速", 5, 12, 0.4),
)
DEFAULT_SPEED_LABEL: str = "标准（推荐）"


def resolve_speed_preset(label: str) -> XiaoeSpeedPreset:
    """速度档位名 → 参数；无法识别时回落到「标准（推荐）」（不抛异常）。"""
    text = str(label or "").strip()
    aliases = {
        "稳妥": "稳妥",
        "最少请求": "稳妥",
        "标准": DEFAULT_SPEED_LABEL,
        "标准（推荐）": DEFAULT_SPEED_LABEL,
        "推荐": DEFAULT_SPEED_LABEL,
        "快速": "快速",
    }
    wanted = aliases.get(text)
    if wanted is None:
        # 兼容「标准（推荐）(8 并发)」这类带说明的写法
        for preset in SPEED_PRESETS:
            if text and (text.startswith(preset.label) or preset.label.startswith(text)):
                return preset
        return SPEED_PRESETS[1]
    for preset in SPEED_PRESETS:
        if preset.label == wanted:
            return preset
    return SPEED_PRESETS[1]


@dataclass(frozen=True)
class XiaoeOptions:
    """课程下载参数（课程语义字段集中在这里，不污染通用 ``DownloadOptions``）。"""

    save_dir: Path
    download_video: bool = True
    download_document: bool = True
    skip_downloaded: bool = True
    proxy: str = ""
    cookie_file: str = ""
    speed_label: str = DEFAULT_SPEED_LABEL
    #: 🔴 默认 False；只允许由配置文件注入，**不暴露到 UI**
    allow_drm: bool = False

    def normalized(self) -> "XiaoeOptions":
        return XiaoeOptions(
            save_dir=Path(
                os.path.abspath(os.path.expandvars(os.path.expanduser(str(self.save_dir))))
            ),
            download_video=bool(self.download_video),
            download_document=bool(self.download_document),
            skip_downloaded=bool(self.skip_downloaded),
            proxy=str(self.proxy or ""),
            cookie_file=str(self.cookie_file or ""),
            speed_label=self.speed_label or DEFAULT_SPEED_LABEL,
            allow_drm=bool(self.allow_drm),
        )

    @property
    def preset(self) -> XiaoeSpeedPreset:
        return resolve_speed_preset(self.speed_label)


@dataclass(frozen=True)
class XiaoeMediaUrl:
    """一次实时解析出来的媒体直链（带时效签名，禁止缓存）。"""

    url: str
    quality: str = ""
    is_drm: int = 0


# ---------------------------------------------------------------------------
# URL 解析 / 文件名 / 路径（纯函数）
# ---------------------------------------------------------------------------
def parse_course_url(raw: str, *, default_app_id: str = "") -> XiaoeReference:
    """课程详情页链接 → :class:`XiaoeReference`（支持 7 种形态，不联网）。

    Raises:
        XiaoeError: ``BAD_URL``（空 / 无域名 / 找不到 ``course_xxx`` / 缺 app_id）。
    """
    text = str(raw or "").strip()
    if not text:
        raise XiaoeError(XiaoeErrorCode.BAD_URL, "课程链接为空。")
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    parsed = urlsplit(text)
    if not parsed.netloc:
        raise XiaoeError(XiaoeErrorCode.BAD_URL, "课程链接缺少域名。")
    scheme = parsed.scheme or "https"
    host = f"{scheme}://{parsed.netloc}"
    match = _COURSE_ID_RE.search(parsed.path) or _COURSE_ID_RE.search(parsed.query)
    if match is None:
        raise XiaoeError(
            XiaoeErrorCode.BAD_URL,
            "链接里找不到课程 ID（形如 course_xxxxx）。请粘贴课程详情页链接。",
        )
    course_id = match.group(1)
    app_id = (parse_qs(parsed.query).get("app_id") or [""])[0].strip() or str(default_app_id or "").strip()
    if not app_id:
        raise XiaoeError(
            XiaoeErrorCode.BAD_URL,
            "链接里没有 app_id，且未配置默认 app_id。请在课程链接带上 app_id 参数，"
            "或在配置文件里设置课程的 app_id。",
        )
    clean = parsed._replace(query="", fragment="").geturl()
    return XiaoeReference(host=host, app_id=app_id, course_id=course_id, source_url=clean)


def sanitize_name(value: str, *, max_length: int = 80, fallback: str = "未命名") -> str:
    """文件名清洗：非法字符 → ``_``；去首尾空格与点；折叠空白；空 → ``未命名``。"""
    cleaned = _ILLEGAL_NAME_RE.sub("_", str(value or ""))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned.strip("_ ."):
        return fallback
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .") or fallback
    return cleaned


def _free_path(target: Path) -> Path:
    """重名让路：``03.第3讲（2）.mp4``、``（3）``…（全角括号，不覆盖已有文件）。"""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    index = 2
    while True:
        candidate = target.with_name(f"{stem}（{index}）{suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def build_lesson_paths(
    save_dir: str | Path,
    course_title: str,
    lesson: XiaoeLesson,
    *,
    extension: str = ".mp4",
    avoid_overwrite: bool = True,
) -> Path:
    """``{save_dir}/{课程名}/{章节名}/{序号:02d}.{小节标题}{扩展名}``。"""
    suffix = extension if str(extension).startswith(".") else f".{extension}"
    folder = (
        Path(save_dir)
        / sanitize_name(course_title)
        / sanitize_name(lesson.chapter_title)
    )
    stem = f"{int(lesson.lesson_index):02d}.{sanitize_name(lesson.title)}"
    target = folder / f"{stem}{suffix.lower()}"
    return _free_path(target) if avoid_overwrite else target


# ---------------------------------------------------------------------------
# 进度聚合（等权，只前进不回退）
# ---------------------------------------------------------------------------
class _ProgressBoard:
    """把 N 个小节的进度折算成整体 0-100，且**只前进不回退**。

    为什么必须单调：yt-dlp 重试分片时百分比会回落，直接放过会让进度条反复跳（旧实现同口径）。
    """

    def __init__(self, total: int) -> None:
        self.total = max(0, int(total))
        self._values: dict[str, float] = {}
        self._lock = threading.Lock()
        self._last = 0.0

    def update(self, key: str, percent: float) -> float:
        with self._lock:
            if self.total <= 0:
                return 0.0
            value = max(0.0, min(100.0, float(percent or 0.0)))
            previous = self._values.get(key, 0.0)
            if value > previous:
                self._values[key] = value
            aggregate = sum(self._values.values()) / float(self.total)
            if aggregate > self._last:
                self._last = aggregate
            return self._last

    def mark_done(self, key: str) -> float:
        """完成 / 跳过 / 失败都置满（否则整体永远到不了 100）。"""
        with self._lock:
            if self.total > 0:
                self._values[key] = 100.0
            aggregate = self._last if self.total <= 0 else sum(self._values.values()) / float(self.total)
            if aggregate > self._last:
                self._last = aggregate
            return self._last

    @property
    def value(self) -> float:
        with self._lock:
            return self._last


# ---------------------------------------------------------------------------
# Cookie（只从本机 Netscape 文件读；绝不写日志）
# ---------------------------------------------------------------------------
def netscape_cookie_header(path: str | Path, *, domain_suffix: str = "") -> str:
    """Netscape ``cookies.txt`` → ``name=value; name=value`` 请求头值。

    只做格式解析，不做任何登录动作；空文件/不存在返回空串（由调用方提示登录）。
    ``domain_suffix`` 非空时按后缀过滤（避免把别的站点 Cookie 送出去）。
    """
    cookie_path = Path(path) if path else None
    if cookie_path is None or not cookie_path.is_file():
        return ""
    pairs: list[str] = []
    try:
        text = cookie_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    suffix = str(domain_suffix or "").lstrip(".").lower()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split("\t")
        if len(fields) < 7:
            continue
        domain, _flag, _path, _secure, _expires, name, value = fields[:7]
        if suffix and not str(domain).lstrip(".").lower().endswith(suffix):
            continue
        if name:
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


# ---------------------------------------------------------------------------
# HTTP 契约层（6 端点收敛成一张常量表，改版只改一处）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _Endpoint:
    """一个接口端点。

    ``encoding``：``form`` = ``bizData[k]`` 表单；``bizdata`` = ``{"bizData": {...}}``
    JSON；``raw`` = 裸 JSON（顶层字段，**不包 bizData**）。
    """

    path: str
    encoding: str


#: 6 个端点。注意路径命名的不对称：多数是 ``business_go``，文档接口是 ``business``。
ENDPOINTS: dict[str, _Endpoint] = {
    # E1 课程详情 / 权限位
    "course_detail": _Endpoint(
        "/xe.course.business_go.avoidlogin.e_course.course_detail.get/1.0.0", "form"
    ),
    # E2 课程版本 ID
    "version_id": _Endpoint(
        "/xe.course.business_go.e_course.last_learn_resource.get/1.0.0", "form"
    ),
    # E3 目录（章 / 节共用，靠 p_id 区分）
    "catalog": _Endpoint(
        "/xe.course.business_go.avoidlogin.e_course.resource_catalog_list.get/1.0.0", "form"
    ),
    # E4 视频详情（play_sign + is_drm）
    "video_detail": _Endpoint(
        "/xe.course.business_go.video.detail_info.get/2.0.0", "form"
    ),
    # E5 播放地址（裸 JSON）
    "play_url": _Endpoint("/xe.material-center.play/getPlayUrl", "raw"),
    # E6 文档详情（bizData JSON）
    "document": _Endpoint("/xe.course.business.e_course.document_info.get/1.0.0", "bizdata"),
}

_CONTENT_TYPES: dict[str, str] = {
    "form": "application/x-www-form-urlencoded; charset=UTF-8",
    "bizdata": "application/json",
    "raw": "application/json",
}


def _as_int(value: Any, default: int = -1) -> int:
    """宽松整数转换（接口偶尔把整型写成字符串）。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _response_text(response: Any) -> str:
    """取响应文本（真实 ``requests.Response`` 与测试替身都覆盖）。"""
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(response, "content", b"")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", "replace")
    return str(content)


class XiaoeClient:
    """小鹅通接口客户端（契约层）。

    Args:
        reference: 课程引用（host / app_id / course_id）。
        cookie_header: ``name=value; ...`` 形式的 Cookie 头值（**不落日志**）。
        proxy: 用户自填代理（不轮换、不组池）。
        timeout: 单请求超时秒数。
        min_interval: 接口最小间隔（内部强制 ≥ :data:`API_MIN_INTERVAL_FLOOR`）。
        session: 可注入 ``requests.Session``（测试用替身）。
        sleep: 可注入 sleep（测试里免等待）。
    """

    def __init__(
        self,
        reference: XiaoeReference,
        cookie_header: str,
        *,
        proxy: str = "",
        timeout: float = 30.0,
        min_interval: float = 0.6,
        session: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.reference = reference
        self.proxy = str(proxy or "")
        self.timeout = float(timeout or 30.0)
        self._cookie = str(cookie_header or "")
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._min_interval = max(API_MIN_INTERVAL_FLOOR, float(min_interval or 0.0))
        self._last_call = 0.0
        self._lock = threading.Lock()
        #: 已发出的 HTTP 请求数（测试断言"DRM 拦截时 0 次下载请求"用）
        self.request_count = 0
        #: 已发出的 E5 播放地址请求数
        self.play_url_requests = 0
        self._logger = logging.getLogger("unifiedmedia.xiaoe.client")

    # ---- 请求头 ---------------------------------------------------------
    def headers(self, content_type: str) -> dict[str, str]:
        """统一请求头：接口用**课程页**作 Referer（少写会 403）。"""
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": content_type,
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.reference.host,
            "Referer": self.reference.course_url,
        }
        if self._cookie:
            headers["Cookie"] = self._cookie
        return headers

    # ---- 限速 -----------------------------------------------------------
    def _throttle(self) -> None:
        """接口串行化限速（CDN 下载不经过这里）。"""
        with self._lock:
            now = time.monotonic()
            wait = self._min_interval - (now - self._last_call)
            if wait > 0:
                self._sleep(wait)
            self._last_call = time.monotonic()

    # ---- 底层请求 -------------------------------------------------------
    def _post(self, endpoint: str, biz: dict[str, Any]) -> dict[str, Any]:
        spec = ENDPOINTS[endpoint]
        content_type = _CONTENT_TYPES[spec.encoding]
        if spec.encoding == "form":
            payload = urlencode({f"bizData[{key}]": value for key, value in biz.items()}).encode()
        elif spec.encoding == "bizdata":
            payload = json.dumps({"bizData": biz}, ensure_ascii=False).encode()
        else:
            payload = json.dumps(biz, ensure_ascii=False).encode()
        return self._send(spec.path, payload, content_type, endpoint=endpoint)

    def _send(
        self, path: str, payload: bytes, content_type: str, *, endpoint: str
    ) -> dict[str, Any]:
        self._throttle()
        url = f"{self.reference.host}{path}"
        kwargs: dict[str, Any] = {
            "data": payload,
            "headers": self.headers(content_type),
            "timeout": self.timeout,
        }
        if self.proxy:
            kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
        try:
            response = self._session.post(url, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 网络层任何异常都归一成可读错误
            raise XiaoeError(
                XiaoeErrorCode.NETWORK, f"接口 {path} 网络异常：{exc}"
            ) from exc
        self.request_count += 1
        if endpoint == "play_url":
            self.play_url_requests += 1
        status = _as_int(getattr(response, "status_code", 0), 0)
        body = _response_text(response)
        if status >= 400 or status == 0:
            raise XiaoeError(
                XiaoeErrorCode.NETWORK,
                f"接口 {path} 返回 HTTP {status}：{body[:200]}",
            )
        try:
            payload_json = json.loads(body)
        except (ValueError, TypeError) as exc:
            # 掉登录时这些接口常返回登录页 HTML，而不是 401/403
            raise XiaoeError(
                XiaoeErrorCode.AUTH_EXPIRED,
                f"接口 {path} 返回了非 JSON 内容：{body[:200]}",
            ) from exc
        if not isinstance(payload_json, dict):
            raise XiaoeError(
                XiaoeErrorCode.PARSE, f"接口 {path} 返回结构异常（不是对象）。"
            )
        return payload_json

    @staticmethod
    def _unwrap(payload: dict[str, Any], what: str) -> dict[str, Any]:
        """检查业务码并取 ``data``（E5 也走这里，比旧实现多一层校验）。"""
        code = _as_int(payload.get("code"), 0)
        if code != 0:
            message = str(payload.get("message") or payload.get("msg") or "").strip()
            raise XiaoeError(
                XiaoeErrorCode.PARSE, f"{what}失败（code={code}）：{message}"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise XiaoeError(XiaoeErrorCode.PARSE, f"{what}失败：返回里没有 data。")
        return data

    # ---- E1 课程详情 ----------------------------------------------------
    def fetch_course(self, course_id: str) -> tuple[str, int]:
        """返回 ``(标题, is_permission)``；``is_permission != 1`` = 无权限。"""
        payload = self._post(
            "course_detail", {"app_id": self.reference.app_id, "course_id": course_id}
        )
        data = self._unwrap(payload, "获取课程详情")
        info = data.get("course_Info")
        if not isinstance(info, dict):
            # 未登录时该接口常返回空 data（不是 401），一律按登录失效处理
            raise XiaoeError(
                XiaoeErrorCode.AUTH_EXPIRED,
                "没有拿到课程信息。通常说明登录状态已失效，请重新导入课程站点的登录状态。",
            )
        title = str(info.get("title") or "").strip()
        permission = _as_int(info.get("is_permission"), -1)
        return title, permission

    # ---- E2 课程版本 ID -------------------------------------------------
    def resolve_version_id(self, course_id: str) -> str:
        payload = self._post(
            "version_id", {"course_id": course_id, "app_id": self.reference.app_id}
        )
        data = self._unwrap(payload, "获取课程版本")
        version_id = str(data.get("resource_id") or "").strip()
        if not version_id:
            raise XiaoeError(
                XiaoeErrorCode.AUTH_EXPIRED,
                "没有拿到课程版本 ID。通常说明登录状态已失效，请重新登录课程站点。",
            )
        return version_id

    # ---- E3 目录（章 / 节）-----------------------------------------------
    def _catalog_list(self, course_id: str, version_id: str, parent_id: str) -> list[dict[str, Any]]:
        biz = {
            "app_id": self.reference.app_id,
            "resource_id": version_id,
            "course_id": course_id,
            "p_id": parent_id,
            "order": "asc",
            "page": 1,
            "page_size": PAGE_SIZE,
            # 子课程/专栏不展开（已知能力缺口，见 §7.1 / R-4）
            "sub_course_id": "",
            "is_display_auth_sections": 0,
        }
        payload = self._post("catalog", biz)
        data = self._unwrap(payload, "获取课程目录")
        items = data.get("list")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def fetch_chapters(self, course_id: str, version_id: str) -> list[dict[str, Any]]:
        """``p_id=0`` → 章节点列表。"""
        return self._catalog_list(course_id, version_id, "0")

    def fetch_lessons(
        self, course_id: str, version_id: str, chapter_id: str
    ) -> list[dict[str, Any]]:
        """``p_id=<章ID>`` → 该章的小节节点列表。"""
        return self._catalog_list(course_id, version_id, str(chapter_id))

    # ---- E4 + E5 视频 ---------------------------------------------------
    def resolve_video(self, lesson: XiaoeLesson, *, allow_drm: bool = False) -> XiaoeMediaUrl:
        """``play_sign`` → 播放地址（每次实时解析，禁止缓存）。

        Raises:
            XiaoeError: ``DRM_BLOCKED``（``is_drm != 0`` 或字段缺失）/ ``PARSE``。
        """
        payload = self._post(
            "video_detail",
            {"resource_id": lesson.resource_id, "product_id": "", "opr_sys": "Win32"},
        )
        data = self._unwrap(payload, f"获取小节「{lesson.title}」的视频信息")
        video_info = data.get("video_info") if isinstance(data.get("video_info"), dict) else {}
        play_sign = str(video_info.get("play_sign") or "").strip()
        if not play_sign:
            raise XiaoeError(
                XiaoeErrorCode.PARSE,
                f"小节「{lesson.title}」没有拿到播放签名，可能没有播放权限。",
            )
        # 🔴 合规前置校验：缺字段 = 不可判定 = 拦截（fail-closed，绝不当 0 放行）
        is_drm = _as_int(video_info.get("is_drm"), -1)
        if is_drm != 0 and not allow_drm:
            detail = "内容标记缺失，按不可判定处理" if is_drm < 0 else f"is_drm={is_drm}"
            self._logger.warning(
                "DRM 拦截：resource_id=%s（%s）", lesson.resource_id, detail
            )
            raise XiaoeError(
                XiaoeErrorCode.DRM_BLOCKED,
                f"小节「{lesson.title}」该内容受版权保护（{detail}），本工具不支持下载。",
            )
        user_id = str(data.get("user_id") or "")
        play_payload = self._post(
            "play_url",
            {
                "org_app_id": self.reference.app_id,
                "app_id": self.reference.app_id,
                "user_id": user_id,
                "play_sign": [play_sign],
                "play_line": "A",
                "opr_sys": "Win32",
            },
        )
        play_data = self._unwrap(play_payload, f"获取小节「{lesson.title}」的播放地址")
        entry = play_data.get(play_sign)
        if not isinstance(entry, dict):
            raise XiaoeError(
                XiaoeErrorCode.PARSE, f"小节「{lesson.title}」没有可用的播放地址。"
            )
        play_list = entry.get("play_list") if isinstance(entry.get("play_list"), dict) else {}
        default_play = str(entry.get("default_play") or "").strip()
        order: list[str] = []
        if default_play:
            order.append(default_play)
        order += [name for name in play_list if "hls" in str(name).lower()]
        order += [name for name in play_list if name not in order]
        for name in order:
            item = play_list.get(name)
            if isinstance(item, dict):
                url = str(item.get("play_url") or "").strip()
                if url:
                    return XiaoeMediaUrl(url=url, quality=str(name), is_drm=is_drm)
        raise XiaoeError(
            XiaoeErrorCode.PARSE, f"小节「{lesson.title}」没有可用的播放地址。"
        )

    # ---- E6 文档 --------------------------------------------------------
    def resolve_document(self, lesson: XiaoeLesson) -> tuple[str, str]:
        """返回 ``(file_url, file_name)``。"""
        payload = self._post(
            "document", {"resource_id": lesson.resource_id, "product_id": ""}
        )
        data = self._unwrap(payload, f"获取小节「{lesson.title}」的文档信息")
        url = str(data.get("file_url") or "").strip()
        name = str(data.get("file_name") or "").strip()
        if not url:
            raise XiaoeError(
                XiaoeErrorCode.PARSE, f"小节「{lesson.title}」没有拿到文件地址。"
            )
        return url, name


# ---------------------------------------------------------------------------
# 文档下载（.part + Range 续传 + 长度校验）
# ---------------------------------------------------------------------------
def _header_int(headers: Any, key: str) -> int:
    try:
        value = headers.get(key) if headers is not None else None
    except AttributeError:  # 某些替身不是 Mapping
        return 0
    return _as_int(value, 0) if value is not None else 0


def _content_range_total(value: str | None) -> int:
    """从 ``Content-Range: bytes 100-199/200`` 里取总长度 ``200``。"""
    text = str(value or "")
    if "/" not in text:
        return 0
    tail = text.rsplit("/", 1)[1].strip()
    if tail in ("", "*"):
        return 0
    return _as_int(tail, 0)


def _close_quietly(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结论
            pass


def fetch_document(
    url: str,
    target: str | Path,
    *,
    session: Any,
    referer: str = "",
    user_agent: str = USER_AGENT,
    on_progress: Callable[[float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    timeout: float = 120.0,
    chunk: int = DOCUMENT_CHUNK,
) -> int:
    """把直链文档下载到 ``target``（先写 ``.part``，校验长度后再改名）。

    **为什么必须比对长度**：``http.client`` 在对端提前关闭连接时只返回空串、
    不抛 ``IncompleteRead``，不比对 ``Content-Length`` 就会把截断文件当成功
    （旧实现 docstring 专门写了这条踩坑，本实现原样保留三件套校验）。

    返回写入字节数；失败抛 :class:`XiaoeError`（``NETWORK``）。
    """
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    part = target_path.with_name(target_path.name + ".part")

    resumed = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": user_agent, "Referer": referer}
    if resumed > 0:
        headers["Range"] = f"bytes={resumed}-"
    try:
        response = session.get(
            url, headers=headers, stream=True, timeout=timeout, allow_redirects=True
        )
    except Exception as exc:  # noqa: BLE001 - 网络异常归一
        raise XiaoeError(XiaoeErrorCode.NETWORK, f"文档直链网络异常：{exc}") from exc

    try:
        status = _as_int(getattr(response, "status_code", 0), 0)
        if status >= 400 or status == 0:
            raise XiaoeError(XiaoeErrorCode.NETWORK, f"文档直链返回 HTTP {status}")
        headers_obj = getattr(response, "headers", {}) or {}
        total = 0
        mode = "ab" if resumed else "wb"
        if resumed and status == 206:
            total = _content_range_total(headers_obj.get("Content-Range") if hasattr(headers_obj, "get") else None)
            if total <= 0:
                total = _header_int(headers_obj, "Content-Length") + resumed
            if total and total < resumed:
                # 服务端给了矛盾区间 → 放弃续传，从头写
                resumed = 0
                mode = "wb"
        else:
            # 200（服务端不支持续传）或本来就没有 .part → 从头写，绝不追加
            resumed = 0
            mode = "wb"
            total = _header_int(headers_obj, "Content-Length")

        received = resumed
        try:
            with open(part, mode) as stream:
                for block in response.iter_content(chunk_size=chunk):
                    if should_stop is not None and should_stop():
                        raise XiaoeError(XiaoeErrorCode.NETWORK, "文档下载已取消")
                    if not block:
                        continue
                    stream.write(block)
                    received += len(block)
                    if on_progress is not None and total > 0:
                        on_progress(min(99.0, received * 100.0 / total))
        except XiaoeError:
            raise
        except Exception as exc:  # noqa: BLE001 - 连接被对端提前关闭
            raise XiaoeError(
                XiaoeErrorCode.NETWORK,
                f"连接提前中断，只收到 {received}/{total or '未知'}",
            ) from exc

        if total and received < total:
            # 截断：保留 .part（下次可以从断点续传）
            raise XiaoeError(
                XiaoeErrorCode.NETWORK, f"连接提前中断，只收到 {received}/{total}"
            )
        if total and received > total:
            try:
                part.unlink()
            except OSError:
                pass
            raise XiaoeError(
                XiaoeErrorCode.NETWORK, "收到内容超出预期长度，已丢弃重下"
            )
        os.replace(part, target_path)
        if on_progress is not None:
            on_progress(100.0)
        return received
    finally:
        _close_quietly(response)


# ---------------------------------------------------------------------------
# 批量句柄
# ---------------------------------------------------------------------------
@dataclass
class XiaoeBatchHandle:
    """一次批量下载的运行状态（线程安全；UI 只读 ``summary()``）。"""

    total: int
    batch_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    stop: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    stopped: bool = False
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    #: [(小节标题, 原因)]：失败与跳过都留痕（不得静默少文件）
    details: list[tuple[str, str]] = field(default_factory=list)
    results: list[tuple[XiaoeLesson, DownloadResult]] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _active: set[str] = field(default_factory=set, repr=False)

    # ---- 下载任务台账（取消时逐个终止）---------------------------------
    def register_task(self, task_id: str) -> None:
        with self._lock:
            self._active.add(str(task_id))

    def unregister_task(self, task_id: str) -> None:
        with self._lock:
            self._active.discard(str(task_id))

    def active_task_ids(self) -> list[str]:
        with self._lock:
            return list(self._active)

    @property
    def cancelled(self) -> bool:
        return self.stop.is_set()

    # ---- 记账 -----------------------------------------------------------
    def add(self, lesson: XiaoeLesson, result: DownloadResult) -> None:
        with self._lock:
            self.results.append((lesson, result))
            if result.ok and result.skipped:
                self.skipped += 1
                self.details.append((lesson.title, result.error or "已跳过"))
            elif result.ok:
                self.ok += 1
            elif result.cancelled:
                self.stopped = True
            elif result.skipped:
                self.skipped += 1
                self.details.append((lesson.title, result.error or "已跳过"))
            else:
                self.failed += 1
                self.details.append((lesson.title, result.error or "失败"))

    def finish(self) -> None:
        with self._lock:
            self.finished_at = time.time()
            if self.stop.is_set():
                self.stopped = True
        self.done.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self.done.wait(timeout)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "batch_id": self.batch_id,
                "total": self.total,
                "ok": self.ok,
                "failed": self.failed,
                "skipped": self.skipped,
                "stopped": self.stopped,
                "details": list(self.details),
            }

    def detail_lines(self) -> list[str]:
        """``- 标题：原因`` 逐条（UI 直接展示）。"""
        return [f"- {title}：{reason}" for title, reason in self.details]


# ---------------------------------------------------------------------------
# 编排层
# ---------------------------------------------------------------------------
class XiaoeService:
    """课程下载编排（扫描 / 单节 / 批量 / 取消 / 历史 / 入库）。

    Args:
        downloader: 复用 ``DownloaderService``（视频任务队列/并发/取消/最终路径校验）。
        library: 媒体库服务（可选；成功产物按 ``origin=course`` 入库）。
        cookie_provider: 返回 Cookie 头值的回调（读本机文件，**不落日志**）。
        history_path: 历史文件路径；``None`` 走默认 ``%LOCALAPPDATA%``。
        event_bus: 事件总线（可选，本服务不主动发布事件，入库走媒体库）。
        default_app_id: 链接里没有 ``app_id`` 时的默认值（来自配置，不硬编码租户身份）。
        client_factory: 注入客户端（测试用假 client）。
        session_factory: 注入文档下载 session（默认 ``requests.Session``）。
    """

    def __init__(
        self,
        *,
        downloader: Any,
        library: Any | None = None,
        cookie_provider: Callable[[], str] | None = None,
        history_path: str | Path | None = None,
        event_bus: Any | None = None,
        default_app_id: str = "",
        client_factory: Callable[..., Any] | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._downloader = downloader
        self.library = library
        self._cookie_provider = cookie_provider or (lambda: "")
        self._history_path = Path(history_path) if history_path is not None else None
        self.event_bus = event_bus
        self.default_app_id = str(default_app_id or "")
        self._client_factory = client_factory
        self._session_factory = session_factory or requests.Session
        self._logger = logging.getLogger("unifiedmedia.xiaoe.service")
        self._lock = threading.RLock()
        self._handles: list[XiaoeBatchHandle] = []
        self._clients: dict[tuple[Any, ...], Any] = {}
        self._doc_session: Any | None = None
        self._history_obj: XiaoeHistory | None = None

    # ---- 解析 -----------------------------------------------------------
    def parse_url(self, raw: str) -> XiaoeReference:
        """纯函数：课程链接 → :class:`XiaoeReference`（无网络）。"""
        return parse_course_url(raw, default_app_id=self.default_app_id)

    # ---- 客户端 / 历史 --------------------------------------------------
    def _cookie_header(self) -> str:
        try:
            value = self._cookie_provider() or ""
        except Exception:  # noqa: BLE001 - 读 Cookie 失败按"没有登录态"处理
            self._logger.exception("读取课程站点登录状态失败")
            return ""
        return str(value)

    def _client(self, reference: XiaoeReference, cookie: str, proxy: str, min_interval: float) -> Any:
        key = (reference.host, reference.app_id, cookie, proxy, round(float(min_interval), 3))
        with self._lock:
            cached = self._clients.get(key)
            if cached is not None:
                return cached
        if self._client_factory is not None:
            client = self._client_factory(reference, cookie, proxy, min_interval)
        else:
            client = XiaoeClient(
                reference, cookie, proxy=proxy, min_interval=min_interval
            )
        with self._lock:
            self._clients[key] = client
        return client

    def history(self) -> XiaoeHistory:
        """当前历史存储（同一路径复用同一实例，避免互相覆盖）。"""
        with self._lock:
            if self._history_obj is None:
                self._history_obj = XiaoeHistory(self._history_path)
            return self._history_obj

    def _doc_session_obj(self) -> Any:
        with self._lock:
            if self._doc_session is None:
                self._doc_session = self._session_factory()
            return self._doc_session

    # ---- 扫描 -----------------------------------------------------------
    def scan(
        self,
        url: str,
        *,
        proxy: str = "",
        on_chapter: Callable[[int, int, str, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        speed_label: str = DEFAULT_SPEED_LABEL,
        client: Any | None = None,
    ) -> XiaoeCatalog:
        """拉取课程目录（阻塞调用，UI 必须放线程里跑）。

        Raises:
            XiaoeError: ``BAD_URL`` / ``AUTH_EXPIRED`` / ``NO_PERMISSION`` /
                ``COURSE_UNAVAILABLE`` / ``NETWORK`` / ``PARSE``。
        """
        reference = self.parse_url(url)
        cookie = self._cookie_header()
        if not cookie:
            raise XiaoeError(
                XiaoeErrorCode.AUTH_EXPIRED,
                "没有读到课程站点的登录状态。请先导入 cookies.txt 完成登录。",
            )
        preset = resolve_speed_preset(speed_label)
        active = client or self._client(reference, cookie, proxy, preset.api_min_interval)

        title, permission = active.fetch_course(reference.course_id)
        # 🔴 P1：无权限 → 整门课中止（不下载任何一节，不产出任何文件）
        if permission != 1:
            raise XiaoeError(
                XiaoeErrorCode.NO_PERMISSION,
                "当前账号没有这门课程的访问权限。请确认已购买，"
                "并确认导入的登录状态是同一个账号。",
            )
        version_id = active.resolve_version_id(reference.course_id)
        chapter_nodes = active.fetch_chapters(reference.course_id, version_id)
        if not chapter_nodes:
            raise XiaoeError(
                XiaoeErrorCode.COURSE_UNAVAILABLE,
                "课程目录为空。登录状态可能已失效，或该课程尚未上架内容。",
            )

        catalog = XiaoeCatalog(title=title or reference.course_id, reference=reference)
        total = len(chapter_nodes)
        for index, node in enumerate(chapter_nodes, start=1):
            if should_stop is not None and should_stop():
                catalog.stopped = True
                break
            chapter_title = _chapter_title(node, index)
            chapter_id = str(node.get("resource_id") or node.get("id") or "")
            children = (
                active.fetch_lessons(reference.course_id, version_id, chapter_id)
                if chapter_id
                else []
            )
            if len(children) >= PAGE_SIZE:
                self._logger.warning(
                    "章「%s」小节数达到分页上限 %d，可能被截断（平台无翻页语义）",
                    chapter_title,
                    PAGE_SIZE,
                )
            lessons, skipped = _parse_lessons(children, index, chapter_title)
            if (
                not lessons
                and not skipped
                and chapter_id
                and _as_int(node.get("resource_type"), -1) in SUPPORTED_RESOURCE_TYPES
            ):
                # 章节回退：章节点自己带 resource_type → 当作小节收下（兼容"只有一层"的课程）
                lessons, skipped = _parse_lessons([node], index, chapter_title)
            catalog.chapters.append((chapter_title, len(lessons)))
            catalog.lessons.extend(lessons)
            catalog.skipped.extend(skipped)
            if on_chapter is not None:
                on_chapter(index, total, chapter_title, len(lessons))
        if not catalog.lessons and not catalog.skipped and not catalog.stopped:
            raise XiaoeError(
                XiaoeErrorCode.COURSE_UNAVAILABLE,
                "课程目录为空。登录状态可能已失效，或该课程尚未上架内容。",
            )
        self._logger.info(
            "扫描完成：%s（%d 章 / %d 节，跳过 %d）",
            catalog.title,
            catalog.chapter_count,
            catalog.lesson_count,
            len(catalog.skipped),
        )
        return catalog

    # ---- 单节下载 -------------------------------------------------------
    def download_one(
        self,
        catalog: XiaoeCatalog,
        lesson: XiaoeLesson,
        options: XiaoeOptions,
        *,
        history: XiaoeHistory | None = None,
        on_progress: Callable[[float], None] | None = None,
        client: Any | None = None,
        stop: threading.Event | None = None,
        handle: XiaoeBatchHandle | None = None,
    ) -> DownloadResult:
        """下载单个小节（视频走 ``DownloaderService``，文档走本模块的字节校验下载器）。"""
        return self._run_lesson(
            catalog,
            lesson,
            options.normalized(),
            history=history,
            on_progress=on_progress,
            client=client,
            stop=stop,
            handle=handle,
        )

    def _run_lesson(
        self,
        catalog: XiaoeCatalog,
        lesson: XiaoeLesson,
        options: XiaoeOptions,
        *,
        history: XiaoeHistory | None = None,
        on_progress: Callable[[float], None] | None = None,
        client: Any | None = None,
        stop: threading.Event | None = None,
        handle: XiaoeBatchHandle | None = None,
    ) -> DownloadResult:
        # 🔴 P5：只处理视频 3 / 文档 51（其余显式跳过并留原因）
        if lesson.resource_type not in SUPPORTED_RESOURCE_TYPES:
            return DownloadResult(
                ok=False,
                skipped=True,
                error=(
                    f"类型不支持（resource_type={lesson.resource_type}）："
                    "只处理视频 3 / 文档 51"
                ),
            )
        if lesson.is_video and not options.download_video:
            return DownloadResult(ok=False, skipped=True, error="未启用视频下载")
        if lesson.is_document and not options.download_document:
            return DownloadResult(ok=False, skipped=True, error="未启用文档下载")

        store = history if history is not None else self.history()
        if options.skip_downloaded:
            existing = store.lookup(lesson.key)
            if existing is not None:
                return DownloadResult(
                    ok=True,
                    skipped=True,
                    already_existed=True,
                    final_path=str(existing),
                    verified=True,
                    error="已下载过",
                )
        if stop is not None and stop.is_set():
            return DownloadResult(ok=False, cancelled=True, error="已取消")

        cookie = self._cookie_header()
        if not cookie:
            return DownloadResult(
                ok=False,
                error=(
                    "没有读到课程站点的登录状态，已取消下载。"
                    "请先导入 cookies.txt 完成登录。"
                ),
            )
        active = client or self._client(
            catalog.reference, cookie, options.proxy, options.preset.api_min_interval
        )
        try:
            if lesson.is_video:
                result = self._download_video(
                    catalog,
                    lesson,
                    options,
                    active,
                    on_progress=on_progress,
                    stop=stop,
                    handle=handle,
                )
            else:
                result = self._download_document(
                    catalog, lesson, options, active, on_progress=on_progress, stop=stop
                )
        except XiaoeError as exc:
            skipped = exc.code in (
                XiaoeErrorCode.DRM_BLOCKED,
                XiaoeErrorCode.UNSUPPORTED_TYPE,
            )
            log = self._logger.warning if skipped else self._logger.error
            log("小节「%s」%s：%s", lesson.title, "已跳过" if skipped else "下载失败", exc)
            return DownloadResult(ok=False, skipped=skipped, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - 单节异常不掀翻整批
            self._logger.exception("小节「%s」下载异常", lesson.title)
            return DownloadResult(ok=False, error=f"下载异常：{exc}")

        if result.ok and not result.cancelled and result.final_path:
            path = Path(result.final_path)
            size = 0
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            store.record(lesson.key, path, size=size)
            self.ingest(
                lesson,
                str(path),
                catalog=catalog,
                duration_ms=max(0, lesson.duration_seconds) * 1000,
            )
        return result

    # ---- 视频（复用 DownloaderService）----------------------------------
    def _download_video(
        self,
        catalog: XiaoeCatalog,
        lesson: XiaoeLesson,
        options: XiaoeOptions,
        client: Any,
        *,
        on_progress: Callable[[float], None] | None,
        stop: threading.Event | None,
        handle: XiaoeBatchHandle | None,
    ) -> DownloadResult:
        # play_sign 每次现解（带时效签名，**绝不缓存**）；DRM 校验在 client 内部完成
        media = client.resolve_video(lesson, allow_drm=options.allow_drm)
        target = build_lesson_paths(
            options.save_dir, catalog.title, lesson, extension=".mp4"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        preset = options.preset
        download_options = DownloadOptions(
            output_dir=target.parent,
            quality="最佳画质",
            kind=DownloadKind.COURSE,
            concurrency=1,
            proxy=options.proxy,
            cookie_file=options.cookie_file,
            retries=VIDEO_RETRIES,
            concurrent_fragments=preset.concurrent_fragments,
            # 课程视频必须带 Referer（host 根），否则 CDN 403
            referer=catalog.reference.cdn_referer,
            output_template=COURSE_OUTPUT_TEMPLATE,
        ).normalized()
        task = self._downloader.submit(
            media.url, download_options, kind=DownloadKind.COURSE, title=target.stem
        )
        task_id = str(getattr(task, "task_id", "") or "")
        if handle is not None:
            handle.register_task(task_id)
        try:
            result = self._await_task(task_id, stop=stop, on_progress=on_progress)
        finally:
            if handle is not None:
                handle.unregister_task(task_id)
        if result.ok and not result.final_path:
            return DownloadResult(
                ok=False, error="下载进程成功但没有拿到最终文件", attempts=result.attempts
            )
        if result.ok and Path(result.final_path) != target:
            # 命名模板已对齐；不一致说明站点标题被改写 → 保留实际路径（不冒险改名）
            self._logger.info(
                "小节「%s」实际落盘路径与预期不同：%s", lesson.title, result.final_path
            )
        return result

    def _await_task(
        self,
        task_id: str,
        *,
        stop: threading.Event | None = None,
        on_progress: Callable[[float], None] | None = None,
        poll: float = 0.02,
        timeout: float = TASK_WAIT_LIMIT,
    ) -> DownloadResult:
        """等待 DownloaderService 里的任务进入终态（下载本身完全由它执行）。"""
        deadline = time.monotonic() + timeout
        last = -1.0
        state = None
        while True:
            task = self._downloader.task(task_id)
            if task is None:
                return DownloadResult(ok=False, error="下载任务丢失（队列里找不到该任务）")
            progress = float(getattr(task, "progress", 0.0) or 0.0)
            if on_progress is not None and progress > last:
                last = progress
                on_progress(progress)
            state = getattr(task, "state", None)
            if state is not None and state.is_terminal:
                break
            if stop is not None and stop.is_set():
                self._downloader.cancel(task_id)
            if time.monotonic() > deadline:
                self._downloader.cancel(task_id)
                return DownloadResult(ok=False, error="等待下载完成超时")
            time.sleep(poll)
        if state is TaskState.COMPLETED:
            final_path = str(getattr(task, "final_path", "") or "")
            return DownloadResult(
                ok=True,
                final_path=final_path,
                verified=bool(final_path) and Path(final_path).is_file(),
                attempts=int(getattr(task, "attempts", 1) or 1),
            )
        if state is TaskState.CANCELLED:
            return DownloadResult(ok=False, cancelled=True, error="已取消")
        return DownloadResult(ok=False, error=str(getattr(task, "error", "") or "下载失败"))

    # ---- 文档（.part + Range + 长度校验 + 重试换新链接）-------------------
    def _download_document(
        self,
        catalog: XiaoeCatalog,
        lesson: XiaoeLesson,
        options: XiaoeOptions,
        client: Any,
        *,
        on_progress: Callable[[float], None] | None,
        stop: threading.Event | None,
    ) -> DownloadResult:
        last_error = "未知错误"
        for attempt in range(1, DOCUMENT_MAX_ATTEMPTS + 1):
            if stop is not None and stop.is_set():
                return DownloadResult(ok=False, cancelled=True, error="已取消")
            # 每次重试都重新解析（签名链接有次数/时效限制，旧链接可能已失效）
            url, file_name = client.resolve_document(lesson)
            suffix = Path(file_name).suffix if file_name else ""
            target = build_lesson_paths(
                options.save_dir, catalog.title, lesson, extension=suffix or ".pdf"
            )
            try:
                fetch_document(
                    url,
                    target,
                    session=self._doc_session_obj(),
                    referer=catalog.reference.cdn_referer,
                    on_progress=on_progress,
                    should_stop=(stop.is_set if stop is not None else None),
                )
            except XiaoeError as exc:
                last_error = str(exc)
                self._logger.warning(
                    "文档小节「%s」第 %d 次下载失败：%s", lesson.title, attempt, exc
                )
                continue
            return DownloadResult(
                ok=True,
                final_path=str(target),
                verified=target.is_file(),
                attempts=attempt,
            )
        return DownloadResult(
            ok=False,
            error=f"文档下载失败（已重试 {DOCUMENT_MAX_ATTEMPTS} 次）：{last_error}",
            attempts=DOCUMENT_MAX_ATTEMPTS,
        )

    # ---- 批量 -----------------------------------------------------------
    def submit_batch(
        self,
        catalog: XiaoeCatalog,
        lessons: Sequence[XiaoeLesson],
        options: XiaoeOptions,
        *,
        on_lesson_start: Callable[[XiaoeLesson], None] | None = None,
        on_lesson_done: Callable[[XiaoeLesson, DownloadResult], None] | None = None,
        on_progress: Callable[[float], None] | None = None,
        on_finished: Callable[[dict[str, Any]], None] | None = None,
    ) -> XiaoeBatchHandle:
        """提交一批小节：后台线程 + ``ThreadPoolExecutor(parallel_lessons)``。

        立即返回 :class:`XiaoeBatchHandle`；进度按小节等权聚合且**只前进不回退**。
        所有回调都在 worker 线程执行，UI 只允许在其中 ``emit`` 信号。
        """
        items = list(lessons)
        opts = options.normalized()
        preset = opts.preset
        handle = XiaoeBatchHandle(total=len(items))
        board = _ProgressBoard(len(items))
        store = self.history()
        with self._lock:
            self._handles.append(handle)
        if not items:
            handle.finish()
            return handle

        cookie = self._cookie_header()
        client = (
            self._client(
                catalog.reference, cookie, opts.proxy, preset.api_min_interval
            )
            if cookie
            else None
        )

        def run_lesson(lesson: XiaoeLesson) -> DownloadResult:
            if handle.cancelled:
                return DownloadResult(ok=False, cancelled=True, error="已取消")
            if on_lesson_start is not None:
                _safe_callback(on_lesson_start, lesson, logger=self._logger)

            def lesson_progress(percent: float) -> None:
                value = board.update(lesson.key, percent)
                if on_progress is not None:
                    on_progress(value)

            result = self._run_lesson(
                catalog,
                lesson,
                opts,
                history=store,
                on_progress=lesson_progress,
                client=client,
                stop=handle.stop,
                handle=handle,
            )
            value = board.mark_done(lesson.key)
            if on_progress is not None:
                on_progress(value)
            return result

        def worker() -> None:
            try:
                if client is None:
                    for lesson in items:
                        result = DownloadResult(
                            ok=False,
                            error=(
                                "没有读到课程站点的登录状态，已取消下载。"
                                "请先导入 cookies.txt 完成登录。"
                            ),
                        )
                        handle.add(lesson, result)
                        board.mark_done(lesson.key)
                        if on_lesson_done is not None:
                            _safe_callback(
                                on_lesson_done, lesson, result, logger=self._logger
                            )
                    return
                with ThreadPoolExecutor(max_workers=preset.parallel_lessons) as pool:
                    futures = {pool.submit(run_lesson, lesson): lesson for lesson in items}
                    for future in as_completed(futures):
                        lesson = futures[future]
                        try:
                            result = future.result()
                        except Exception as exc:  # noqa: BLE001 - 兜住单节异常
                            result = DownloadResult(ok=False, error=f"下载异常：{exc}")
                        handle.add(lesson, result)
                        if on_lesson_done is not None:
                            _safe_callback(
                                on_lesson_done, lesson, result, logger=self._logger
                            )
            finally:
                try:
                    store.save()
                except Exception:  # noqa: BLE001 - 历史写失败不影响批量结论
                    self._logger.exception("保存课程下载历史失败")
                handle.finish()
                if on_finished is not None:
                    _safe_callback(on_finished, handle.summary(), logger=self._logger)

        thread = threading.Thread(
            target=worker, name=f"xiaoe-batch-{handle.batch_id}", daemon=True
        )
        thread.start()
        return handle

    def cancel(self, handle: XiaoeBatchHandle) -> int:
        """停止批次：置停止位并终止所有在跑的下载任务（已排队的不再开始）。"""
        handle.stop.set()
        handle.stopped = True
        count = 0
        for task_id in handle.active_task_ids():
            try:
                if self._downloader.cancel(task_id):
                    count += 1
            except Exception:  # noqa: BLE001 - 取消失败不能影响其它任务
                self._logger.exception("取消课程下载任务失败：%s", task_id)
        return count

    def cancel_all(self) -> int:
        """停止全部未完成的批次，返回被取消的任务数。"""
        with self._lock:
            handles = [handle for handle in self._handles if not handle.done.is_set()]
            self._handles = [handle for handle in self._handles if not handle.done.is_set()]
        return sum(self.cancel(handle) for handle in handles)

    def active_batches(self) -> list[XiaoeBatchHandle]:
        with self._lock:
            return [handle for handle in self._handles if not handle.done.is_set()]

    # ---- 入库 -----------------------------------------------------------
    def ingest(
        self,
        lesson: XiaoeLesson,
        final_path: str,
        *,
        catalog: XiaoeCatalog | None = None,
        duration_ms: int = 0,
        task_id: str = "",
    ) -> Any | None:
        """课程产物入库（``origin=course``，G1）。媒体库未注入时静默跳过。"""
        if self.library is None or not final_path:
            return None
        from app.services.library.media_library import ORIGIN_COURSE

        try:
            return self.library.add_from_download(
                final_path=final_path,
                source_url=(catalog.reference.source_url if catalog is not None else ""),
                origin=ORIGIN_COURSE,
                title=lesson.title,
                task_id=task_id,
                duration_ms=int(duration_ms or 0),
            )
        except Exception:  # noqa: BLE001 - 入库失败不能影响下载结论
            self._logger.exception("课程产物入库失败：%s", final_path)
            return None


def _chapter_title(node: dict[str, Any], index: int) -> str:
    """章节标题（``chapter_title`` ‖ ``resource_title`` ‖ 兜底「第 N 章」）。"""
    title = str(node.get("chapter_title") or node.get("resource_title") or "").strip()
    return title or f"第 {index} 章"


def _parse_lessons(
    nodes: Iterable[dict[str, Any]], chapter_index: int, chapter_title: str
) -> tuple[list[XiaoeLesson], list[tuple[str, str]]]:
    """节点 → 小节（只保留 ``resource_type ∈ {3, 51}``，其余记录跳过原因）。"""
    lessons: list[XiaoeLesson] = []
    skipped: list[tuple[str, str]] = []
    for position, node in enumerate(nodes, start=1):
        if not isinstance(node, dict):
            continue
        title = str(node.get("resource_title") or node.get("chapter_title") or "").strip()
        resource_id = str(node.get("resource_id") or node.get("id") or "").strip()
        if not resource_id:
            continue
        resource_type = _as_int(node.get("resource_type"), -1)
        if resource_type not in SUPPORTED_RESOURCE_TYPES:
            skipped.append(
                (
                    title or resource_id,
                    f"类型不支持（resource_type={resource_type}）：只处理视频 3 / 文档 51",
                )
            )
            continue
        lessons.append(
            XiaoeLesson(
                chapter_index=chapter_index,
                chapter_title=chapter_title,
                lesson_index=position,
                title=title or resource_id,
                resource_id=resource_id,
                resource_type=resource_type,
                duration_seconds=max(0, _as_int(node.get("video_length"), 0)),
            )
        )
    return lessons, skipped


#: 单个下载任务等待上限（6 小时）：防止 worker 意外死掉时批量线程永久挂住
#: （定义在使用它的方法之前——默认参数在类定义时求值）


def _safe_callback(
    callback: Callable[..., None], *args: Any, logger: logging.Logger
) -> None:
    """回调（可能是 UI 桥接）异常绝不能中断批量。"""
    try:
        callback(*args)
    except Exception:  # noqa: BLE001
        logger.exception("课程下载回调失败：%r", callback)

