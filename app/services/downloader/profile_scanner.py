"""主页 / 频道 / 合集扫描（纯 Python，零 Qt，可脱离 GUI 独立运行）。

职责边界（对应旧项目 ``profile_scanner.py`` + ``youtube_scanner.py`` 的能力）：

- 主页 URL 规范化与识别（YouTube 频道 / 播放列表 / B 站 UP 主与合集 / 其它站点）
- 调用 ``yt-dlp --flat-playlist --dump-single-json`` 枚举条目（**只扫描，不下载**）
- 条目补全：flat 模式拿不到标题/时长时，用一次 ``yt-dlp -j --skip-download``
  批量补齐（B 站 UP 主 flat 模式只返回 id + url，实测确认）
- 条数上限 / 排序 / 时间范围过滤 / 去重 / 失败重试 1 次 / 超时 / 可读错误

设计取舍（为什么是 yt-dlp 而不是自写 HTML 解析）：

1. **能下载就一定能扫描**：yt-dlp 是下载核心本来就依赖的组件，扫描复用它，
   不引入新依赖、不需要为每个站点维护选择器；
2. 站点改版时由 yt-dlp 升级兜住，而不是我们跟着改正则；
3. ``--playlist-end`` 让截断发生在**站点侧**，避免把 5000 条频道全拉回来
   （旧项目实测 NASA 频道 5556 条视频，本地截断会白等几十秒）。

错误契约：所有失败都抛 :class:`ScanError`（message 是可直接展示的中文），
**绝不把裸 ``subprocess``/``json`` 异常抛给 UI**。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlparse, urlunparse

from app.services.downloader.process_runner import ProcessOutcome, ProcessRunner
from app.services.downloader.ytdlp_commands import (
    build_scan_command,
    build_scan_enrich_command,
)

__all__ = [
    "MediaEntry",
    "ProfileScanner",
    "ScanError",
    "ORDER_CHOICES",
    "ORDER_LABELS",
    "friendly_scan_error",
    "format_duration",
    "normalize_profile_url",
    "profile_slug",
    "scan",
    "strip_bilibili_lang_prefix",
]


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 单次扫描（枚举条目）的超时；频道很大或网络慢时可从 UI 侧调大
SCAN_TIMEOUT_SECONDS: float = 120.0

#: 补全元数据的超时（一次子进程批量补齐，所以给得比单条宽裕）
ENRICH_TIMEOUT_SECONDS: float = 90.0

#: 失败重试次数（首次 + 1 次重试，与旧项目一致）
DEFAULT_RETRIES: int = 1

#: 重试前的等待（测试注入 0 以免拖慢）
RETRY_DELAY_SECONDS: float = 0.6

#: 一次补全最多处理的条目数（防止 limit=200 时补全阶段变成 200 次抓取）。
#: 代价：每条补全约 2.26 秒，100 条约 4 分钟；26 条的合集约 1 分钟。
MAX_ENRICH: int = 100

#: 排序方式（UI 下拉框与 ``scan(order=...)`` 共用同一套取值）
ORDER_NEWEST: str = "newest"
ORDER_OLDEST: str = "oldest"
ORDER_DURATION_DESC: str = "duration_desc"
ORDER_DURATION_ASC: str = "duration_asc"
ORDER_TITLE: str = "title"

ORDER_CHOICES: tuple[str, ...] = (
    ORDER_NEWEST,
    ORDER_OLDEST,
    ORDER_DURATION_DESC,
    ORDER_DURATION_ASC,
    ORDER_TITLE,
)

ORDER_LABELS: dict[str, str] = {
    ORDER_NEWEST: "最新优先",
    ORDER_OLDEST: "最早优先",
    ORDER_DURATION_DESC: "时长降序",
    ORDER_DURATION_ASC: "时长升序",
    ORDER_TITLE: "标题",
}

# ---- YouTube URL 识别 -------------------------------------------------------
_YOUTUBE_SUFFIX = ".youtube.com"

#: 视频 id：11 位 [A-Za-z0-9_-]
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}\Z")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}\Z")
_HANDLE_RE = re.compile(r"^@[A-Za-z0-9._-]{3,30}\Z")
_LEGACY_USER_RE = re.compile(r"^[A-Za-z0-9._-]{3,60}\Z")
_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}\Z")

#: 非频道的保留一级路径（命中则拒绝当频道主页）
_RESERVED_FIRST_SEGMENTS = {
    "watch", "playlist", "results", "feed", "shorts", "live", "embed", "clip",
    "channel", "c", "user", "video", "v", "attribution_link", "redirect",
    "about", "premium", "gaming", "music", "podcasts", "movies", "feedstorefront",
    "post", "hashtag", "signin", "logout", "account", "t", "howyoutubeworks",
}

#: 频道页签后缀（规范化时剥掉，统一补 /videos）
_TAB_SUFFIXES = {"videos", "streams", "shorts", "featured", "playlists", "community"}

# ---- 错误分类标记（照抄旧项目，实测覆盖了绝大多数真实报错）-------------------
_AUTH_MARKERS = (
    "sign in to confirm", "confirm you're not a bot", "login required",
    "this video is private", "members-only", "join this channel",
    "premium_only", "subscriber_only", "needs_auth", "private video",
)
_RATE_LIMIT_MARKERS = ("429", "too many requests", "rate limit", "rate-limit")
#: B 站风控：352 = rejected by server，412 = blocked by server。
#: 扫合集走 list API 不触发；扫 UP 主主页/视频列表需要 cookies.txt。
_RISK_CONTROL_MARKERS = (
    "rejected by server", "blocked by server", "(352)", "(412)",
)
_NOT_FOUND_MARKERS = (
    "404", "not found", "does not exist", "unavailable", "已被删除", "不存在",
)
_NETWORK_MARKERS = (
    "timed out", "timeout", "connection reset", "connection refused",
    "temporary failure in name resolution", "getaddrinfo", "network is unreachable",
    "proxy", "ssl", "tls", "curl: (35)", "curl: (28)", "curl: (52)", "curl: (56)",
    "remote end closed", "unexpected eof",
)
#: 命中这些说明「重试也没用」，直接报错不浪费一次重试
_PERMANENT_MARKERS = _AUTH_MARKERS + _NOT_FOUND_MARKERS + (
    "unsupported url", "is not a valid url", "no suitable extractor",
)

#: 「这条链接 yt-dlp 根本认不出来」的英文原文（见下方 ``friendly_scan_error``）。
#: 典型触发：带语言前缀的 B 站链接 ``space.bilibili.com/zh-Hans/...``、把单个视频
#: 当主页粘、以及任何非视频站地址。
_UNSUPPORTED_URL_MARKERS: tuple[str, ...] = (
    "unsupported url", "is not a valid url", "no suitable extractor",
)

#: 换给用户看的中文。与 ``download_service.UNSUPPORTED_URL_HINT`` 是**同一句意思、
#: 各写一份**：两个模块分属扫描通道 / 下载通道，只共享措辞、不共享状态，
#: 为这一句去拉跨模块依赖不划算（允许重复）。
_UNSUPPORTED_URL_HINT: str = (
    "该链接不被下载引擎识别。若这是主页/合集/播放列表，请用「主页批量」页签；"
    "若确认是单个视频，请检查链接是否完整（B 站可尝试去掉 /zh-Hans/ 这类语言前缀）。"
)


class ScanError(RuntimeError):
    """扫描失败（message 为可直接展示给用户的中文提示）。

    刻意不用裸 ``ValueError`` / ``subprocess`` 异常：UI 只需 ``except ScanError``
    并展示 ``str(exc)``，不需要知道底层是 yt-dlp、JSON 还是网络。
    """


def friendly_scan_error(exc: object) -> str:
    """把 yt-dlp / 网络异常翻译成用户能直接照做的中文提示。

    照抄旧项目 ``youtube_scanner.friendly_scan_error`` 的分类思路
    （那套标记是实测积累的），措辞改为平台无关。
    """
    text = str(exc or "").strip()
    lowered = text.casefold()
    if not lowered:
        return "扫描失败（没有拿到任何输出），请稍后重试。"
    if any(marker in lowered for marker in _AUTH_MARKERS):
        return (
            "该内容需要登录才能访问（可能是会员/私享内容，或触发了人机校验）。"
            "请配置 cookies.txt 后重试。"
        )
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return "站点返回访问过于频繁（429）。请等待几分钟后重试，或把扫描条数调小。"
    if any(marker in lowered for marker in _RISK_CONTROL_MARKERS):
        return (
            "B 站风控拦截（352/412）：请在「设置 → Cookies」配置 cookies.txt 后重试；"
            "扫合集不需要 Cookie，扫 UP 主主页需要。"
        )
    # 「这个链接认不出来」放在专属分类之后、404/网络之前：
    # 专属分类更具体（风控 / 登录 / 限流各有对策），不该被这条兜底抢走；
    # 但它比"不存在 / 网络不稳"更准确——链接形态错了，重试多少次都没用。
    # 以前这条落到函数末尾 ``return text[:400]``，用户看到英文原文
    # （典型触发：带语言前缀的 B 站链接 ``space.bilibili.com/zh-Hans/…``、
    #  把视频链接当主页粘）。
    if any(marker in lowered for marker in _UNSUPPORTED_URL_MARKERS):
        return _UNSUPPORTED_URL_HINT
    if any(marker in lowered for marker in _NOT_FOUND_MARKERS):
        return "该主页 / 频道 / 合集不存在，或已被删除、设为私享。请确认链接是否正确。"
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return f"连接超时或网络不稳定（可能是代理问题），请稍后重试。（{text[:200]}）"
    return text[:400]


# ---------------------------------------------------------------------------
# URL 规范化 / 识别
# ---------------------------------------------------------------------------


def _hostname(url: str) -> str:
    """取主机名，**容忍没有 scheme 的输入**（用户常直接粘贴 ``youtube.com/@x``）。"""
    parsed = urlparse(url if "://" in (url or "") else f"//{url or ''}")
    return (parsed.hostname or "").casefold()


def _with_scheme(url: str) -> str:
    text = (url or "").strip()
    if not text:
        return ""
    # 允许直接粘贴 ``@handle``（可带 /videos 等后缀），补成完整频道链接
    if text.startswith("@") and not text.startswith("//"):
        return "https://www.youtube.com/" + text
    if "//" not in text.split("?", 1)[0]:
        return "https://" + text
    return text


def is_youtube_host(url: str) -> bool:
    host = _hostname(url)
    return host in {"youtu.be", "youtube.com"} or host.endswith(_YOUTUBE_SUFFIX)


def youtube_video_id_of(url: str) -> str | None:
    """提取视频 id（Shorts / watch / youtu.be / embed / live 都支持）。"""
    parsed = urlparse(_with_scheme(url))
    host = (parsed.hostname or "").casefold()
    video_id = ""
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif host == "youtube.com" or host.endswith(_YOUTUBE_SUFFIX):
        parts = [part for part in parsed.path.split("/") if part]
        if parts and parts[0].casefold() in {"shorts", "embed", "live"} and len(parts) > 1:
            video_id = parts[1]
        elif parsed.path.rstrip("/").casefold() == "/watch":
            video_id = (parse_qs(parsed.query).get("v") or [""])[0]
    video_id = re.sub(r"[^A-Za-z0-9_-]", "", video_id)
    return video_id or None


def youtube_playlist_id_of(url: str) -> str | None:
    """提取播放列表 id（``list`` 查询参数）；``youtu.be`` 短链不带 list。"""
    if not is_youtube_host(url):
        return None
    parsed = urlparse(_with_scheme(url))
    if (parsed.hostname or "").casefold() == "youtu.be":
        return None
    raw = (parse_qs(parsed.query).get("list") or [""])[0].strip()
    if not raw or not _PLAYLIST_ID_RE.match(raw):
        return None
    return raw


def is_youtube_playlist_url(url: str) -> bool:
    """是否为「以播放列表为主体」的链接。

    ``/watch?v=xxx&list=PLyyy`` 这种**视频带所处列表**的链接不算：它的主体是
    那个视频，截取 list 会把用户没打算下载的整列表拉回来（旧项目踩过的坑）。
    """
    if youtube_playlist_id_of(url) is None:
        return False
    return urlparse(_with_scheme(url)).path.rstrip("/").casefold() != "/watch"


def _channel_identifier(segments: list[str]) -> tuple[str, str] | None:
    """从路径片段解析 ``(kind, identifier)``；kind ∈ channel/handle/user/legacy。"""
    if not segments:
        return None
    first = segments[0]
    lowered = first.casefold()
    if lowered == "channel" and len(segments) > 1 and _CHANNEL_ID_RE.match(segments[1]):
        return "channel", segments[1]
    if lowered == "user" and len(segments) > 1 and _LEGACY_USER_RE.match(segments[1]):
        return "user", segments[1]
    if lowered == "c" and len(segments) > 1 and _LEGACY_USER_RE.match(segments[1]):
        return "legacy", segments[1]
    if first.startswith("@") and _HANDLE_RE.match(first):
        return "handle", first
    if _CHANNEL_ID_RE.match(first):
        return "channel", first
    if lowered not in _RESERVED_FIRST_SEGMENTS and _LEGACY_USER_RE.match(first):
        return "legacy", first
    return None


#: B 站 space 链接的语言前缀（``/zh-Hans/96822050/lists/8416634``）。
#: yt-dlp 的 ``BilibiliCollectionListIE._VALID_URL`` 只认
#: ``space.bilibili.com/<mid>/lists/<sid>``，带前缀会直接 ``Unsupported URL``。
_BILIBILI_LANG_SEGMENT_RE = re.compile(r"^(?:zh|en|ja|ko)(?:[-_][A-Za-z]{2,4})?$")


def strip_bilibili_lang_prefix(url: str) -> str:
    """剥掉 B 站 space 链接的语言前缀（``/zh-Hans/``、``/zh-CN/``、``/en/`` …）。

    只对 ``space.bilibili.com`` 生效，且要求语言段后面紧跟**数字 mid**，
    避免误伤普通路径；``?type=season`` 之类的查询串原样保留。
    """
    parsed = urlparse(_with_scheme(url))
    if (parsed.hostname or "").casefold() != "space.bilibili.com":
        return url
    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) < 2:
        return url
    if not _BILIBILI_LANG_SEGMENT_RE.match(segments[0]) or not segments[1].isdigit():
        return url
    return urlunparse(parsed._replace(path="/" + "/".join(segments[1:])))


def normalize_profile_url(url: str) -> str:
    """把「频道 / 播放列表 / 其它站点主页」链接规范成可交给 yt-dlp 枚举的入口。

    - YouTube 频道：``/@handle``、``/channel/UCxxx``、``/user/x``、``/c/x``，
      统一剥掉页签后补 ``/videos``（yt-dlp 对 /videos 支持最好）
    - YouTube 播放列表：规范成 ``/playlist?list=<id>``
    - YouTube 视频链接：明确拒绝，提示去「视频下载」页
    - 其它站点（B 站 UP 主 / 合集 / 播放列表等）：只补 scheme，原样交给 yt-dlp
      （yt-dlp 自己有 extractor，猜错了反而会拼出「看似合法、实际 404」的地址）
    """
    raw = _with_scheme(url)
    if not raw:
        raise ScanError("请输入主页 / 频道 / 合集链接。")

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ScanError(
            "链接格式不正确。请粘贴形如 https://www.youtube.com/@handle 或 "
            "https://space.bilibili.com/123456/video 的主页链接。"
        )

    if not is_youtube_host(raw):
        # B 站 space 链接可能带 /zh-Hans/ 之类的语言前缀：yt-dlp 不认 → 先剥掉
        # （2026-11-15：带前缀实测 "Unsupported URL"，剥掉后即可正常枚举）
        return strip_bilibili_lang_prefix(raw)

    if _hostname(raw) == "youtu.be":
        raise ScanError("这是单个视频链接，请到「视频下载」页使用。这里需要主页 / 频道 / 合集链接。")
    path = parsed.path.rstrip("/").casefold()
    if path == "/watch" or parsed.path.startswith(("/shorts/", "/embed/", "/live/", "/clip/")):
        raise ScanError("这是单个视频链接，请到「视频下载」页使用。这里需要主页 / 频道 / 合集链接。")

    if is_youtube_playlist_url(raw):
        playlist_id = youtube_playlist_id_of(raw) or ""
        return f"https://www.youtube.com/playlist?list={playlist_id}"

    segments = [seg for seg in parsed.path.split("/") if seg]
    if segments and segments[-1].casefold() in _TAB_SUFFIXES:
        segments = segments[:-1]

    resolved = _channel_identifier(segments)
    if resolved is None:
        if not segments:
            raise ScanError("请输入具体频道主页，例如 https://www.youtube.com/@handle")
        raise ScanError(
            "无法从该链接识别出频道。请粘贴形如 https://www.youtube.com/@handle 或 "
            "https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx 的主页链接。"
        )

    kind, identifier = resolved
    base = {
        "channel": f"https://www.youtube.com/channel/{identifier}",
        "handle": f"https://www.youtube.com/{identifier}",
        "user": f"https://www.youtube.com/user/{identifier}",
    }.get(kind) or f"https://www.youtube.com/c/{identifier}"
    return base + "/videos"


def profile_slug(url: str) -> str:
    """给主页链接取一个适合做批次标识 / 文件夹名的短串（纯函数）。"""
    text = (url or "").strip()
    if not text:
        return "profile"
    if is_youtube_playlist_url(text):
        playlist_id = youtube_playlist_id_of(text) or ""
        return f"list_{playlist_id[:16]}" if playlist_id else "youtube_list"
    try:
        normalized = normalize_profile_url(text)
    except ScanError:
        normalized = _with_scheme(text)
    parsed = urlparse(normalized)
    segments = [seg for seg in parsed.path.split("/") if seg]
    host = (parsed.hostname or "").casefold()
    if not segments:
        return re.sub(r"[^0-9A-Za-z_.-]", "_", host) or "profile"
    if segments[0].casefold() in {"channel", "user", "c"} and len(segments) > 1:
        candidate = segments[1]
    elif host.startswith("space.") and len(segments) >= 2:
        # space.bilibili.com/<mid>/video → mid
        candidate = segments[0]
    else:
        candidate = segments[0]
    cleaned = re.sub(r"[^0-9A-Za-z_.-]", "_", candidate.lstrip("@")).strip("._")
    return (cleaned or host or "profile")[:40]


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MediaEntry:
    """扫描出的单条媒体条目（服务层与 UI 之间唯一的数据契约）。"""

    url: str
    title: str = ""
    #: 时长（秒）；flat 模式拿不到时为 ``None``，不要伪造成 0
    duration: float | None = None
    uploader: str = ""
    #: 附加信息：id / upload_date / view_count / availability / source / date_unknown
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """去重键：优先用站点 id，没有就退回规范化后的 URL。"""
        return str(self.extra.get("id") or self.url or "").strip()

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)

    @property
    def upload_date(self) -> str:
        return str(self.extra.get("upload_date") or "")

    @property
    def date_unknown(self) -> bool:
        return not self.upload_date

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "duration": self.duration,
            "uploader": self.uploader,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: object) -> "MediaEntry | None":
        if not isinstance(data, dict):
            return None
        url = str(data.get("url") or "").strip()
        if not url:
            return None
        raw_duration = data.get("duration")
        duration: float | None = None
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
            duration = float(raw_duration)
        extra = data.get("extra")
        return cls(
            url=url,
            title=str(data.get("title") or ""),
            duration=duration,
            uploader=str(data.get("uploader") or ""),
            extra=dict(extra) if isinstance(extra, dict) else {},
        )


def format_duration(seconds: float | None) -> str:
    """秒 → ``m:ss`` / ``h:mm:ss``；未知返回 ``--:--``（不要显示 0:00 误导用户）。"""
    if seconds is None:
        return "--:--"
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "--:--"
    if total <= 0:
        return "--:--"
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# ---------------------------------------------------------------------------
# yt-dlp JSON → MediaEntry 的适配层（纯函数，全部可离线单测）
# ---------------------------------------------------------------------------


def _iter_json_objects(text: str) -> list[dict]:
    """从混合输出里尽力取出 JSON 对象列表（警告行会混进 stdout）。

    三级兜底，顺序即优先级：
    1. 整段文本就是一个 JSON（``--dump-single-json`` 的正常输出）；
    2. 首 ``{`` 到末 ``}`` 的子串（前面有警告行时）；
    3. 逐行解析（``-j`` 的 JSONL 输出）。
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]

    start, end = stripped.find("{"), stripped.rfind("}")
    if 0 <= start < end:
        try:
            payload = json.loads(stripped[start : end + 1])
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            return [payload]

    objects: list[dict] = []
    for line in stripped.splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
    return objects


def extract_flat_entries(payload: object) -> list[dict]:
    """从 ``--flat-playlist --dump-single-json`` 输出里取出条目列表。

    兼容 ``{"entries": [...]}`` 与极端的 ``{"entries": {"items": [...]}}``；
    取不到就返回空列表，绝不抛异常。
    """
    if not isinstance(payload, dict):
        return []
    entries = payload.get("entries")
    if isinstance(entries, dict):
        entries = entries.get("items")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _is_available(entry: dict) -> bool:
    """过滤私享 / 已删除 / 会员专享等**不可下载**条目。"""
    for key in ("availability", "live_status"):
        value = str(entry.get(key) or "").casefold()
        if value in {"private", "premium_only", "subscriber_only", "needs_auth"}:
            return False
    if entry.get("is_private") or entry.get("_unavailable"):
        return False
    title = str(entry.get("title") or "").strip()
    return title not in {"[Private video]", "[Deleted video]", "[Removed]"}


def _duration_of(entry: dict) -> float | None:
    """取时长（秒）。优先 ``duration``，退回解析 ``duration_string``。"""
    raw = entry.get("duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) if raw > 0 else None
    text = str(entry.get("duration_string") or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if not all(part.isdigit() for part in parts) or not parts:
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return float(total) if total > 0 else None


def _upload_date_of(entry: dict) -> str:
    """取上传日期（``YYYY-MM-DD``）；拿不到返回空串（**不猜**）。"""
    stamp = entry.get("timestamp") or entry.get("release_timestamp")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            return datetime.fromtimestamp(float(stamp)).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            pass
    raw = str(entry.get("upload_date") or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return ""


def _clean_title(entry: dict) -> str:
    return re.sub(r"\s+", " ", str(entry.get("title") or "").strip())[:200]


def _entry_url(entry: dict, *, entry_id: str) -> str:
    """条目 URL：优先 ``webpage_url``，其次 ``url``，最后按 id 兜底。"""
    for key in ("webpage_url", "url"):
        value = str(entry.get(key) or "").strip()
        if value.startswith(("http://", "https://")):
            return value
    if entry_id and _VIDEO_ID_RE.match(entry_id):
        return f"https://www.youtube.com/watch?v={entry_id}"
    return ""


def build_entry(raw: dict, *, uploader_fallback: str = "") -> MediaEntry | None:
    """把一条 yt-dlp 记录（flat 或完整）转成 :class:`MediaEntry`。

    返回 ``None`` 表示该条不可用（私享 / 无 id / 无 URL），调用方直接跳过。
    """
    if not isinstance(raw, dict) or not _is_available(raw):
        return None
    entry_id = str(raw.get("id") or "").strip()
    url = _entry_url(raw, entry_id=entry_id)
    if not url:
        return None
    uploader = str(
        raw.get("uploader") or raw.get("channel") or raw.get("creator") or uploader_fallback
    ).strip()
    upload_date = _upload_date_of(raw)
    extra: dict[str, Any] = {
        "id": entry_id,
        "upload_date": upload_date,
        "source": "flat",
    }
    view_count = raw.get("view_count")
    if isinstance(view_count, (int, float)) and not isinstance(view_count, bool):
        extra["view_count"] = int(view_count)
    for key in ("availability", "live_status", "channel_url"):
        value = str(raw.get(key) or "").strip()
        if value:
            extra[key] = value
    if not upload_date:
        extra["date_unknown"] = True
    return MediaEntry(
        url=url,
        title=_clean_title(raw),
        duration=_duration_of(raw),
        uploader=uploader,
        extra=extra,
    )


def dedupe_entries(entries: Iterable[MediaEntry]) -> list[MediaEntry]:
    """按 :attr:`MediaEntry.key` 去重，保留**首次出现**的顺序。

    为什么必须去重：频道首屏与分页之间会重叠；合集里同一视频可能出现在
    多个分区。重复条目会让用户以为「怎么下载了两遍」。
    """
    seen: set[str] = set()
    unique: list[MediaEntry] = []
    for entry in entries:
        key = entry.key
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


def _parse_since(value: object) -> date | None:
    """把 ``since`` 归一成 ``date``；空值/非法值返回 ``None``（不过滤）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("/", "-").replace(".", "-")
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def apply_since(entries: Sequence[MediaEntry], since: object) -> list[MediaEntry]:
    """按上传日期过滤（``since`` 当天及之后保留）。

    日期未知的条目**保留**并标记 ``date_unknown``：flat 模式（尤其 YouTube）
    常常不给 upload_date，直接丢掉会把整页扫成空，比"多给几条"更糟。
    """
    boundary = _parse_since(since)
    if boundary is None:
        return list(entries)
    kept: list[MediaEntry] = []
    for entry in entries:
        stamp = entry.upload_date
        if not stamp:
            kept.append(entry)
            continue
        try:
            entry_date = datetime.strptime(stamp, "%Y-%m-%d").date()
        except ValueError:
            kept.append(entry)
            continue
        if entry_date >= boundary:
            kept.append(entry)
    return kept


def apply_order(entries: Sequence[MediaEntry], order: str) -> list[MediaEntry]:
    """排序。日期未知的条目排在最后（不参与时间比较），其余按所选口径。"""
    items = list(entries)
    if order == ORDER_OLDEST:
        return sorted(items, key=lambda item: (item.upload_date == "", item.upload_date))
    if order == ORDER_DURATION_DESC:
        return sorted(items, key=lambda item: (item.duration is None, -(item.duration or 0)))
    if order == ORDER_DURATION_ASC:
        return sorted(items, key=lambda item: (item.duration is None, item.duration or 0))
    if order == ORDER_TITLE:
        return sorted(items, key=lambda item: item.title.casefold())
    # 默认 newest：日期倒序，未知日期靠后
    return _sort_newest(items)


def _sort_newest(items: Sequence[MediaEntry]) -> list[MediaEntry]:
    """最新在前；日期未知的条目保持原有相对顺序排在最后。"""
    known = [item for item in items if item.upload_date]
    unknown = [item for item in items if not item.upload_date]
    known_sorted = sorted(known, key=lambda item: item.upload_date, reverse=True)
    return known_sorted + unknown


# ---------------------------------------------------------------------------
# 扫描器
# ---------------------------------------------------------------------------

StatusCallback = Callable[[str], None]


def _error_text(outcome: ProcessOutcome) -> str:
    """从子进程输出里挑出最能说明问题的一行。"""
    for line in reversed(outcome.lines):
        if "ERROR:" in line:
            return line.split("ERROR:", 1)[1].strip()
    if outcome.stderr_tail:
        tail = [line for line in outcome.stderr_tail.strip().splitlines() if line.strip()]
        if tail:
            return tail[-1][:400]
    return f"yt-dlp 退出码 {outcome.exit_code}"


def _is_permanent(error_text: str) -> bool:
    """命中这些标记说明重试无意义（登录墙 / 不存在 / 不支持的 URL）。"""
    lowered = (error_text or "").casefold()
    return any(marker in lowered for marker in _PERMANENT_MARKERS)


class ProfileScanner:
    """扫描主页 / 频道 / 合集，返回条目清单（不下载）。

    Args:
        runner_factory: 生成 ``ProcessRunner`` 的工厂（测试注入 fake）。
        timeout: 枚举阶段的超时（秒）。
        enrich_timeout: 元数据补全阶段的超时（秒）。
        retries: 失败重试次数（默认 1，即最多跑两次）。
        max_enrich: 一次补全最多处理的条目数。
        cookie_file / proxy: 透传给 yt-dlp（需要登录的站点用 cookies.txt）。
    """

    def __init__(
        self,
        *,
        runner_factory: Callable[[], ProcessRunner] | None = None,
        timeout: float = SCAN_TIMEOUT_SECONDS,
        enrich_timeout: float = ENRICH_TIMEOUT_SECONDS,
        retries: int = DEFAULT_RETRIES,
        retry_delay: float = RETRY_DELAY_SECONDS,
        max_enrich: int = MAX_ENRICH,
        cookie_file: str = "",
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self._runner_factory = runner_factory or ProcessRunner
        # 下限只挡"0 或负数"这种明显错误的值；生产用 120s，测试可传 0.1s
        self.timeout = max(0.05, float(timeout))
        self.enrich_timeout = max(0.05, float(enrich_timeout))
        self.retries = max(0, int(retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.max_enrich = max(0, int(max_enrich))
        self.cookie_file = str(cookie_file or "")
        self.proxy = str(proxy or "")
        #: 延迟解析结果（``None`` = 还没解析）。解析要 DNS/TCP，必须发生在扫描
        #: 线程里，不能在构造扫描器时（GUI 线程）做。
        self._resolved_proxy: str | None = None
        self._logger = logger or logging.getLogger("unifiedmedia.downloader.profile_scan")

    def effective_proxy(self) -> str:
        """本次扫描真正要交给 yt-dlp 的代理串（空串 = 直连）。

        - 未配置代理 → ``""``，一个 token 都不加（1.5.2 行为不变）；
        - ``socks5://`` 端口其实是 HTTP 监听 → 自动换成同端口 ``http://``；
        - 探测失败 → 回落原始串 + WARNING（不因为一次探测失败阻断扫描）。
        """
        if self._resolved_proxy is None:
            from app.services.downloader import proxy_routing

            self._resolved_proxy = proxy_routing.resolve_proxy_text(self.proxy)
        return self._resolved_proxy

    # -- 主流程 -----------------------------------------------------------
    def scan(
        self,
        url: str,
        limit: int = 20,
        order: str = ORDER_NEWEST,
        since: object = None,
        *,
        enrich: bool | None = None,
        on_status: StatusCallback | None = None,
    ) -> list[MediaEntry]:
        """扫描主页并返回条目清单。

        Args:
            url: 主页 / 频道 / 合集链接（可省略 scheme，可直接粘 ``@handle``）。
            limit: 条数上限（``0`` 表示不限）；截断发生在**站点侧**
                （``--playlist-end``），避免拉回整条频道。
            order: 见 :data:`ORDER_CHOICES`；``oldest`` 会同时反转站点取数方向。
            since: 起始日期（``YYYY-MM-DD`` / ``date`` / ``datetime``），空表示不过滤。
            enrich: 是否补全标题/时长/日期。``None`` = 自动（缺字段或给了
                ``since`` 时补全；YouTube 频道 flat 已带标题和时长，不会触发）。
            on_status: 进度文字回调（UI 用来显示"正在扫描…"）。

        Raises:
            ScanError: 链接不合法、超时、重试后仍失败，或该链接不是主页。
        """
        target = normalize_profile_url(url)
        order = order if order in ORDER_CHOICES else ORDER_NEWEST
        cap = max(0, int(limit or 0))
        self._emit(on_status, f"开始扫描：{target}")

        payload = self._fetch_payload(target, cap, order, on_status=on_status)
        entries = self._entries_from_payload(payload)
        if not entries:
            self._emit(on_status, "未从该主页取到任何条目")
            return []

        should_enrich = enrich if enrich is not None else self._needs_enrichment(entries, since)
        if should_enrich:
            entries = self._enrich(entries, on_status=on_status)

        entries = dedupe_entries(entries)
        entries = apply_since(entries, since)
        entries = apply_order(entries, order)
        if cap > 0:
            entries = entries[:cap]
        self._emit(on_status, f"扫描完成：{len(entries)} 条")
        return entries

    # -- 枚举 -------------------------------------------------------------
    def _fetch_payload(
        self, target: str, limit: int, order: str, *, on_status: StatusCallback | None
    ) -> dict:
        command = build_scan_command(
            target,
            limit=limit,
            reverse=order == ORDER_OLDEST,
            cookie_file=self.cookie_file,
            proxy=self.effective_proxy(),
        )
        error_text = ""
        for attempt in range(self.retries + 1):
            if attempt:
                self._emit(on_status, f"扫描失败，正在重试（第 {attempt} 次）…")
                if self.retry_delay:
                    time.sleep(self.retry_delay)
            outcome = self._run(command, self.timeout)
            if outcome is None:
                error_text = f"扫描超时（超过 {int(self.timeout)} 秒）"
                continue
            if outcome.cancelled:
                raise ScanError("扫描已取消。")
            if outcome.exit_code == 0:
                objects = _iter_json_objects("\n".join(outcome.lines))
                for payload in objects:
                    if isinstance(payload.get("entries"), (list, dict)):
                        return payload
                    # 单个视频（没有 entries）：交给 _entries_from_payload 报准确错误，
                    # 而不是笼统说"解析不了"
                    if str(payload.get("_type") or "").casefold() == "video":
                        return payload
                error_text = "yt-dlp 没有返回可解析的条目清单"
                continue
            error_text = _error_text(outcome)
            if _is_permanent(error_text):
                break
        raise ScanError(f"扫描失败：{friendly_scan_error(error_text)}")

    def _entries_from_payload(self, payload: dict) -> list[MediaEntry]:
        raw_entries = extract_flat_entries(payload)
        if not raw_entries:
            # 没有 entries 说明这是单个视频（或该主页确实为空）
            if str(payload.get("_type") or "").casefold() == "video":
                raise ScanError(
                    "该链接指向单个视频，不是主页 / 频道 / 合集。"
                    "请到「视频下载」页使用，或粘贴频道主页 / 合集链接。"
                )
            return []
        uploader_fallback = str(payload.get("uploader") or payload.get("channel") or "").strip()
        entries: list[MediaEntry] = []
        for raw in raw_entries:
            entry = build_entry(raw, uploader_fallback=uploader_fallback)
            if entry is not None:
                entries.append(entry)
        return entries

    @staticmethod
    def _needs_enrichment(entries: Sequence[MediaEntry], since: object) -> bool:
        """缺标题/时长，或用户要求按时间过滤（flat 常不带日期）时才补全。"""
        if not entries:
            return False
        if _parse_since(since) is not None:
            return True
        return any(not entry.title or entry.duration is None for entry in entries)

    # -- 补全 -------------------------------------------------------------
    def _enrich(
        self, entries: Sequence[MediaEntry], *, on_status: StatusCallback | None
    ) -> list[MediaEntry]:
        """用一次 ``yt-dlp -j --skip-download``（多 URL，JSONL）补齐标题/时长/日期。

        B 站 UP 主 flat 模式只给 id + url（实测），所以这一步是「标题+时长」
        能在 B 站落地的关键；补全失败时保留 flat 结果，不整体失败。
        """
        if self.max_enrich <= 0:
            return list(entries)
        targets = [entry for entry in entries if entry.url][: self.max_enrich]
        if not targets:
            return list(entries)
        self._emit(on_status, f"正在补全 {len(targets)} 条元数据…")
        command = build_scan_enrich_command(
            [entry.url for entry in targets],
            cookie_file=self.cookie_file,
            proxy=self.effective_proxy(),
        )
        outcome = self._run(command, self.enrich_timeout)
        if outcome is None or outcome.exit_code != 0 or outcome.cancelled:
            reason = "超时" if outcome is None else _error_text(outcome)
            self._logger.warning("元数据补全失败，保留 flat 结果：%s", reason)
            self._emit(on_status, f"元数据补全失败（{reason[:60]}），已保留标题为空的条目")
            return list(entries)

        detailed: dict[str, dict] = {}
        for raw in _iter_json_objects("\n".join(outcome.lines)):
            entry_id = str(raw.get("id") or "").strip()
            if entry_id:
                detailed[entry_id] = raw

        merged: list[MediaEntry] = []
        for entry in entries:
            raw = detailed.get(str(entry.extra.get("id") or ""))
            if raw is None:
                merged.append(entry)
                continue
            upgraded = build_entry(raw, uploader_fallback=entry.uploader)
            if upgraded is None:
                merged.append(entry)
                continue
            extra = dict(upgraded.extra)
            extra["source"] = "enriched"
            merged.append(
                MediaEntry(
                    url=entry.url,                      # 保留枚举阶段的规范 URL
                    title=upgraded.title or entry.title,
                    duration=upgraded.duration if upgraded.duration is not None else entry.duration,
                    uploader=upgraded.uploader or entry.uploader,
                    extra=extra,
                )
            )
        return merged

    # -- 子进程 -----------------------------------------------------------
    def _build_runner(self) -> ProcessRunner:
        """建 runner；工厂自调用导致的爆栈在这里转成可读错误（递归防护兜底）。

        1.5.0 的 ``downloader_page._make_scanner`` 因闭包晚绑定让工厂调回自己
        （没有终止条件 → ``RecursionError``）。根因已修，这里保证同类缺陷以后
        不会再以 1000 帧爆栈的形式逃到 UI，而是一句话中止本次扫描。
        """
        try:
            return self._runner_factory()
        except RecursionError:
            raise ScanError("扫描器工厂陷入自调用（内部缺陷），已中止本次扫描。") from None

    def _run(self, command: list[str], timeout: float) -> ProcessOutcome | None:
        """跑一条命令，带超时（``ProcessRunner`` 本身没有超时参数）。

        超时后调用 ``runner.cancel()`` 终止整棵进程树（yt-dlp 可能已拉起
        ffmpeg），返回 ``None`` 让调用方按"超时"处理。
        """
        runner = self._build_runner()
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                box["outcome"] = runner.run(command)
            except Exception as exc:  # noqa: BLE001 - 子进程异常统一转成可读错误
                box["error"] = exc

        worker = threading.Thread(target=target, name="profile-scan", daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            cancel = getattr(runner, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:  # noqa: BLE001 - 取消失败不应盖住超时原因
                    self._logger.warning("终止扫描进程失败", exc_info=True)
            worker.join(5.0)
            self._logger.warning("扫描超时：%.0f 秒", timeout)
            return None
        if "error" in box:
            raise ScanError(f"扫描失败：{friendly_scan_error(box['error'])}")
        outcome = box.get("outcome")
        return outcome if isinstance(outcome, ProcessOutcome) else None

    @staticmethod
    def _emit(callback: StatusCallback | None, message: str) -> None:
        if callback is None:
            return
        try:
            callback(message)
        except Exception:  # noqa: BLE001 - 回调异常不应中断扫描
            pass


def scan(
    url: str,
    limit: int = 20,
    order: str = ORDER_NEWEST,
    since: object = None,
    **kwargs: Any,
) -> list[MediaEntry]:
    """便捷入口：``scan(url, limit, order, since) -> list[MediaEntry]``。

    等价于 ``ProfileScanner(**kwargs).scan(...)``；需要注入 runner / 超时时用类。
    """
    scanner = ProfileScanner(**kwargs)
    return scanner.scan(url, limit=limit, order=order, since=since)

