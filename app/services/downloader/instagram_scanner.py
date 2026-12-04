"""Instagram 主页扫描器（gallery-dl 枚举作品，不下载）。

移植自上游 ``youtube-batch-downloader`` 的 ``profile_scanner.py`` Instagram 部分
（``is_instagram_host`` / ``normalize_instagram_profile_url`` /
``InstagramProfileScanner`` / ``aggregate_gallery_items``），按本项目架构重写：

职责边界
- Instagram 主页 / 作品链接的规范化与 username / shortcode 解析；
- 用 gallery-dl 的消息流枚举主页作品，聚合成 :class:`MediaEntry`
  （与 :class:`app.services.downloader.profile_scanner.ProfileScanner` **同形状**
  的 ``scan(url, limit, order, since, on_status)`` 契约，上层按站点分派即可）；
- 底层异常（登录态失效 / 限流 / 网络）转成可读中文，绝不把裸异常抛给 UI；
- 登录态 cookies.txt 的默认路径与导入校验。

设计原则（与上游一致）
- 扫描用 gallery-dl，下载用现有图片管线，两者职责分离；
- gallery-dl 缺失 / 版本过低不抛 ImportError，只在扫描时给出可照做的提示；
- **不许静默降级成匿名**：拿不到登录态时宁可报错，也不返回空列表让用户以为
  "这个博主没有作品"（上游 ``7b5fbec`` 修的就是这个）。
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlparse

from app.bootstrap.paths import default_home
from app.services.downloader.profile_scanner import (
    ORDER_CHOICES,
    ORDER_NEWEST,
    MediaEntry,
    ScanError,
    StatusCallback,
    apply_order,
    apply_since,
    dedupe_entries,
)

__all__ = [
    "PLATFORM_INSTAGRAM",
    "MIN_GALLERY_DL_VERSION",
    "InstagramScanError",
    "InstagramProfileScanner",
    "is_instagram_host",
    "normalize_instagram_profile_url",
    "instagram_profile_username",
    "normalize_instagram_work_url",
    "instagram_work_id",
    "is_instagram_profile_url",
    "is_instagram_scan_target",
    "is_instagram_work_url",
    "default_instagram_cookie_file",
    "import_instagram_cookies",
    "cookie_file_has_instagram_login",
    "gallery_dl_version",
    "gallery_dl_status",
    "friendly_instagram_error",
    "friendly_instagram_media_error",
    "aggregate_post_messages",
    "build_work_url",
]

PLATFORM_INSTAGRAM = "instagram"

#: Instagram 图片通路依赖的最低 gallery-dl 版本（对齐上游 requirements.txt）。
MIN_GALLERY_DL_VERSION: tuple[int, ...] = (1, 30)

_INSTAGRAM_SUFFIX = ".instagram.com"

#: 主页用户名允许字符（Instagram 规则：字母数字点下划线，≤30）。
_USERNAME_RE = re.compile(r"[A-Za-z0-9._]{1,30}\Z")

#: 作品路径：/reel/<sc>/、/reels/<sc>/、/p/<sc>/、/tv/<sc>/
_WORK_PATH_RE = re.compile(r"^/(reel|reels|p|tv)/([A-Za-z0-9_-]+)", re.IGNORECASE)

#: 保留一级路径：命中即「不是博主主页」。
_RESERVED_FIRST_SEGMENTS: frozenset[str] = frozenset(
    {
        "p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct",
        "about", "developer", "legal", "api", "web", "graphql", "oauth",
        "challenge", "emails", "session", "privacy", "terms", "help", "nametag",
        "music", "topics", "locations", "invites", "your_activity", "reels_audio",
        "ar", "reels_audio_page",
    }
)

_VIDEO_EXTENSIONS: frozenset[str] = frozenset({"mp4", "mov", "webm", "mkv", "m4v"})

#: cookies.txt 默认位置（相对数据根）：``<数据根>/cookies/instagram-cookies.txt``。
_COOKIE_SUBDIR = "cookies"
_COOKIE_FILE_NAME = "instagram-cookies.txt"


class InstagramScanError(ScanError):
    """Instagram 扫描失败（message 为可直接展示给用户的中文提示）。

    继承 :class:`ScanError`：UI 只需 ``except ScanError`` 就同时兜住两个站点，
    不必知道这次扫描走的是 yt-dlp 还是 gallery-dl。
    """


# ---------------------------------------------------------------------------
# 版本 / 可用性
# ---------------------------------------------------------------------------


def gallery_dl_version() -> tuple[int, ...] | None:
    """当前环境里 gallery-dl 的版本元组；未安装返回 ``None``。"""
    try:
        from gallery_dl import version as gdl_version  # 延迟导入：未装不影响主程序启动
    except Exception:  # noqa: BLE001 - 任何导入异常都算"不可用"
        return None
    raw = str(getattr(gdl_version, "__version__", "") or "").strip()
    numbers = re.findall(r"\d+", raw)
    if not numbers:
        return None
    return tuple(int(part) for part in numbers[:3])


def gallery_dl_status() -> tuple[bool, str]:
    """``(可用, 说明)``；说明里是版本号或中文原因（供设置页 / 报错文案使用）。"""
    version = gallery_dl_version()
    if version is None:
        return False, "未安装 gallery-dl"
    text = ".".join(str(part) for part in version)
    if version < MIN_GALLERY_DL_VERSION:
        want = ".".join(str(part) for part in MIN_GALLERY_DL_VERSION)
        return False, f"gallery-dl 版本过低（{text}，需要 >= {want}）"
    return True, text


def _require_gallery_dl() -> tuple[Any, Any]:
    """拿到 ``(config, extractor)`` 模块；不可用时抛可读错误。"""
    try:
        from gallery_dl import config as gdl_config
        from gallery_dl import extractor as gdl_extractor
    except Exception:  # noqa: BLE001 - ImportError 之外也可能是依赖缺失
        raise InstagramScanError(
            "缺少 Instagram 扫描组件（gallery-dl）。请在项目虚拟环境里执行 "
            "pip install \"gallery-dl>=1.30\" 后重试。"
        ) from None
    usable, detail = gallery_dl_status()
    if not usable:
        raise InstagramScanError(
            f"Instagram 扫描组件不可用：{detail}。"
            "请执行 pip install \"gallery-dl>=1.30\" 升级后重试。"
        )
    return gdl_config, gdl_extractor


# ---------------------------------------------------------------------------
# 错误 → 中文
# ---------------------------------------------------------------------------

_LOGIN_MARKERS: tuple[str, ...] = (
    "login page", "redirect to login", "login required", "not logged in",
    "authrequired", "authentication", "authorization", "unauthorized",
    "challenge page", "checkpoint", "checkpoint_required", "please log in",
)
_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "429", "rate limit", "rate-limit", "too many requests", "too many request",
    "feedback_required", "please wait a few minutes", "try again later",
)
_NO_COOKIE_HINT = (
    "请在「设置 → Cookies」点「导入 Instagram cookies.txt」，"
    "在已登录的浏览器里导出 Instagram 的 cookies.txt（Netscape 格式）后重试。"
)
_NETWORK_MARKERS: tuple[str, ...] = (
    "timed out", "timeout", "connection", "connect", "proxy", "ssl",
    "temporary failure", "name or service not known", "getaddrinfo",
    "network is unreachable", "connection refused", "connection reset",
)
_NOT_FOUND_MARKERS: tuple[str, ...] = ("404", "not found", "does not exist", "no such")


def friendly_instagram_error(exc: object) -> str:
    """把 gallery-dl / 网络异常翻译成用户能直接照做的中文提示。

    分类顺序即优先级：登录 → 限流 → 不存在 → 网络。登录排第一是因为
    Instagram 匿名访问的**表现**和"主页为空"一模一样，若被网络文案抢走，
    用户会一直以为是自己网络的问题。
    """
    text = str(exc or "").strip()
    lowered = text.casefold()
    if not lowered:
        return "Instagram 扫描失败（没有拿到任何输出），请稍后重试。"
    if any(marker in lowered for marker in _LOGIN_MARKERS):
        return (
            "Instagram 需要登录才能看到该主页内容（当前登录态缺失或已失效）。"
            + _NO_COOKIE_HINT
        )
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return (
            "Instagram 返回访问过于频繁（限流）。请等待 5–15 分钟后重试，"
            "或把「最多条数」调小；反复出现请重新导出 cookies.txt。"
        )
    if any(marker in lowered for marker in _NOT_FOUND_MARKERS):
        return "该 Instagram 主页 / 作品不存在、已删除或设为私享。请确认链接是否正确。"
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return f"连接 Instagram 超时或网络不稳定（可能是代理问题），请稍后重试。（{text[:200]}）"
    return f"Instagram 扫描失败：{text[:300]}"


#: yt-dlp 在 Instagram 视频上"拿不到格式"时的英文特征
_FORMAT_MARKERS: tuple[str, ...] = (
    "requested format is not available",
    "no video formats found",
    "no formats found",
    "there is no video",
    "no video could be found",
    "unable to extract",
    "unsupported url",
)


def friendly_instagram_media_error(text: str) -> str:
    """Instagram **视频**下载（yt-dlp 通路）失败的翻译。

    只翻译三类会被用户看到的失败：登录墙、没有可用格式、限流。认不出来的
    **原样返回**（保留 yt-dlp 原文，方便排查），但绝不把裸异常抛给 UI。
    """
    raw = str(text or "").strip()
    lowered = raw.casefold()
    if not lowered:
        return "Instagram 视频下载失败（没有拿到任何输出），请稍后重试。"
    if any(marker in lowered for marker in _LOGIN_MARKERS):
        return (
            "Instagram 视频需要登录才能下载（当前登录态缺失或已失效）。" + _NO_COOKIE_HINT
        )
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return (
            "Instagram 返回访问过于频繁（限流）。请等待 5–15 分钟后重试，"
            "或把「最多条数」调小；反复出现请重新导出 cookies.txt。"
        )
    if any(marker in lowered for marker in _FORMAT_MARKERS):
        return (
            "该 Instagram 作品没有可下载的视频格式：可能是图文作品（请走图片通路），"
            "或登录态不足导致只返回了图片。建议先在「设置 → Cookies」导入含 sessionid "
            "的 Instagram cookies.txt 后重试。"
        )
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return f"连接 Instagram 超时或网络不稳定（可能是代理问题），请稍后重试。（{raw[:200]}）"
    return raw


# ---------------------------------------------------------------------------
# URL 规范化 / 识别
# ---------------------------------------------------------------------------


def _hostname(url: str) -> str:
    text = (url or "").strip()
    parsed = urlparse(text if "://" in text else f"//{text}")
    return (parsed.hostname or "").casefold()


def _with_scheme(url: str) -> str:
    text = (url or "").strip()
    if not text:
        return ""
    if "//" not in text.split("?", 1)[0]:
        return "https://" + text
    return text


def is_instagram_host(url: str) -> bool:
    """host 是否 instagram.com 或其子域（按段边界判定）。"""
    host = _hostname(url)
    if not host:
        return False
    return host == "instagram.com" or host.endswith(_INSTAGRAM_SUFFIX)


def normalize_instagram_profile_url(url: str) -> str:
    """把主页链接规范成 ``https://www.instagram.com/<username>/``。

    不是 Instagram 链接、作品链接、功能页面、用户名非法时抛
    :class:`InstagramScanError`（message 可直接展示）。
    """
    raw = _with_scheme(url)
    if not raw:
        raise InstagramScanError("请输入 Instagram 博主主页链接。")
    if not is_instagram_host(raw):
        raise InstagramScanError(
            "这不是 Instagram 链接。这里需要输入博主主页链接，"
            "例如 https://www.instagram.com/username/"
        )

    parsed = urlparse(raw)
    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments:
        raise InstagramScanError(
            "请输入具体博主主页，例如 https://www.instagram.com/username/"
        )
    if _WORK_PATH_RE.match(parsed.path):
        raise InstagramScanError(
            "这是 Instagram 作品链接，不是主页。作品请用「图片下载」页签下载。"
        )

    first = segments[0]
    if first.casefold() in _RESERVED_FIRST_SEGMENTS:
        raise InstagramScanError(
            "这是 Instagram 功能页面，不是博主主页。请粘贴形如 "
            "https://www.instagram.com/username/ 的主页链接。"
        )
    username = first.lstrip("@")
    if not _USERNAME_RE.match(username):
        raise InstagramScanError("主页链接中的用户名不合法，请检查后重试。")
    return f"https://www.instagram.com/{username}/"


def instagram_profile_username(url: str) -> str:
    """从主页链接中提取 username（先做规范化校验）。"""
    return urlparse(normalize_instagram_profile_url(url)).path.strip("/")


def is_instagram_profile_url(url: str) -> bool:
    """该链接是否是 **Instagram 博主主页本体**（``/username/``，不含子页 / 作品）。

    判据与 ``url_classifier.guess_profile_kind`` 的 ``"instagram"`` 分支**一致**：
    路径只剩一段合法用户名。``/nasa/reels/`` 这类子页返回 ``False``——
    提交预检靠这个函数决定"要不要把链接从视频下载里拦下来"，
    与"扫描器能不能处理"是两个问题（后者见 :func:`is_instagram_scan_target`）。
    """
    try:
        username = instagram_profile_username(url)
    except InstagramScanError:
        return False
    segments = [seg for seg in urlparse(_with_scheme(url)).path.split("/") if seg]
    return len(segments) == 1 and segments[0].lstrip("@") == username


def is_instagram_scan_target(url: str) -> bool:
    """能否交给 Instagram 扫描器处理（允许 ``/nasa/reels/`` 这类子页）。

    子页会被 :func:`normalize_instagram_profile_url` 归一成 ``/nasa/``；
    单条作品（``/p/`` ``/reel/``）**不是**主页，返回 ``False``。
    """
    if not is_instagram_host(url) or instagram_work_id(url) is not None:
        return False
    return bool([seg for seg in urlparse(_with_scheme(url)).path.split("/") if seg])


def normalize_instagram_work_url(url: str) -> str:
    """把作品链接规范成 ``https://www.instagram.com/<p|reel>/<shortcode>/``。

    非 Instagram 链接、非作品链接原样返回（不误改别的站点）。
    """
    if not is_instagram_host(url):
        return url
    parsed = urlparse(_with_scheme(url))
    match = _WORK_PATH_RE.match(parsed.path)
    if not match:
        return url
    kind = match.group(1).casefold()
    kind = "reel" if kind in {"reel", "reels"} else kind
    return f"https://www.instagram.com/{kind}/{match.group(2)}/"


def instagram_work_id(url: str) -> str | None:
    """作品 shortcode；非 Instagram 作品返回 ``None``。"""
    if not is_instagram_host(url):
        return None
    match = _WORK_PATH_RE.match(urlparse(_with_scheme(url)).path)
    return match.group(2) if match else None


def is_instagram_work_url(url: str) -> bool:
    """该链接是否是 Instagram 单条作品（``/p/`` ``/reel/`` ``/tv/``）。"""
    return instagram_work_id(url) is not None


# ---------------------------------------------------------------------------
# 登录态（cookies.txt）路径与导入
# ---------------------------------------------------------------------------


def default_instagram_cookie_file() -> Path:
    """``<数据根>/cookies/instagram-cookies.txt``（Netscape 格式）。"""
    return Path(default_home()) / _COOKIE_SUBDIR / _COOKIE_FILE_NAME


def parse_netscape_cookies(text: str) -> list[tuple[str, str, str]]:
    """解析 Netscape cookies.txt → ``[(domain, name, value), ...]``。

    只认 7 列制表符行；``#HttpOnly_`` 前缀按 Netscape 规范剥掉后照常解析
    （浏览器导出的 sessionid 常常是 HttpOnly，忽略它等于"导入后还是没登录"）。
    """
    records: list[tuple[str, str, str]] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#HttpOnly_"):
            stripped = stripped[len("#HttpOnly_"):]
        elif stripped.startswith("#"):
            continue
        fields = stripped.split("\t")
        if len(fields) < 7:
            continue
        domain, _flag, _path, _secure, _expires, name, value = fields[:7]
        if not name:
            continue
        records.append((str(domain).strip(), str(name).strip(), str(value).strip()))
    return records


def cookie_file_has_instagram_login(path: str | Path | None) -> bool:
    """该 cookies.txt 是否含**可用的** Instagram 登录态（需要有 sessionid）。"""
    cookie_path = Path(path) if path else None
    if cookie_path is None or not cookie_path.is_file():
        return False
    try:
        text = cookie_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    for domain, name, value in parse_netscape_cookies(text):
        if not str(domain).lstrip(".").casefold().endswith("instagram.com"):
            continue
        if name == "sessionid" and value:
            return True
    return False


def import_instagram_cookies(
    source: str | Path, destination: str | Path | None = None
) -> Path:
    """校验并导入一份 Instagram cookies.txt，返回落地路径。

    校验规则（照 gallery-dl ``InstagramExtractor.cookies_names``）：
    必须是 Netscape 7 列格式，且含 ``instagram.com`` 域下非空的 ``sessionid``。
    校验不过抛 :class:`InstagramScanError`，不会写坏目标文件。
    """
    src = Path(source)
    if not src.is_file():
        raise InstagramScanError(f"找不到 cookies.txt：{src}")
    try:
        text = src.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise InstagramScanError(f"读取 cookies.txt 失败：{exc}") from None
    records = parse_netscape_cookies(text)
    if not records:
        raise InstagramScanError(
            "这份文件不是 Netscape 格式的 cookies.txt（应为 7 列制表符分隔）。"
            "请用浏览器的 cookies 导出扩展重新导出。"
        )
    if not cookie_file_has_instagram_login(src):
        raise InstagramScanError(
            "这份 cookies.txt 里没有 Instagram 的 sessionid（或已过期）。"
            "请在已登录 instagram.com 的浏览器里重新导出，并确认包含 instagram.com 域。"
        )
    target = Path(destination) if destination is not None else default_instagram_cookie_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != target.resolve():
        target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# gallery-dl 消息流 → MediaEntry
# ---------------------------------------------------------------------------


def _first_value(mapping: dict, *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return default


def _shortcode_of(kwdict: dict) -> str:
    value = _first_value(kwdict, "post_shortcode", "shortcode", "sidecar_shortcode")
    return str(value or "").strip()


def is_video_media(kwdict: dict) -> bool:
    """单条 media 记录是否属于视频（gallery-dl 字段判据，与上游一致）。"""
    if not isinstance(kwdict, dict):
        return False
    if kwdict.get("video_url"):
        return True
    extension = str(kwdict.get("extension") or "").lstrip(".").casefold()
    if extension in _VIDEO_EXTENSIONS:
        return True
    return str(kwdict.get("type") or "").casefold() == "reel"


def build_work_url(kwdict: dict, shortcode: str) -> str:
    """从 gallery-dl 记录构造作品页 URL。"""
    raw = str(kwdict.get("post_url") or "").strip()
    if raw and is_instagram_host(raw) and instagram_work_id(raw):
        return normalize_instagram_work_url(raw)
    prefix = "reel" if str(kwdict.get("type") or "").casefold() == "reel" else "p"
    return f"https://www.instagram.com/{prefix}/{shortcode}/"


def _publish_stamp(value: object) -> tuple[str, str]:
    """gallery-dl 的 ``date`` → ``(YYYY-MM-DD, YYYY-MM-DD HH:MM)``。

    ``upload_date`` 必须是 ``%Y-%m-%d``：``apply_since`` / ``apply_order``
    按这个格式解析，喂别的格式会让"起始日期"过滤静默失效。
    """
    moment: datetime | None = None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            moment = None
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("/", "-")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                moment = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
    if moment is None:
        return "", ""
    return moment.strftime("%Y-%m-%d"), moment.strftime("%Y-%m-%d %H:%M")


def _clean_title(kwdict: dict) -> str:
    description = str(_first_value(kwdict, "description", "title", default="") or "")
    first_line = description.strip().splitlines()[0] if description.strip() else ""
    return re.sub(r"\s+", " ", first_line).strip()


def _iter_file_records(messages: Iterable[Any]) -> Iterable[tuple[str, dict]]:
    """只吐出「带 URL 的 media 消息」的 ``(直链, kwdict)``。

    gallery-dl 的消息形态是 ``(Message.Url, url, kwdict)``；这里按形状判定
    （第 2 项是非空字符串、第 3 项是 dict），测试里可以直接塞普通元组，
    不必 import gallery_dl 的枚举。直链必须一起返回：图片适配器要靠它下载，
    而 kwdict 里**没有**当前媒体的 URL（只有 display_url 等元数据）。
    """
    for message in messages:
        if not isinstance(message, (tuple, list)) or len(message) < 3:
            continue
        url, kwdict = message[1], message[-1]
        if not isinstance(url, str) or not url.strip():
            continue
        if not isinstance(kwdict, dict):
            continue
        yield url, kwdict


def aggregate_post_messages(
    messages: Iterable[Any],
    *,
    username: str = "",
    limit: int = 0,
    stop_event: threading.Event | None = None,
    on_item: Callable[[MediaEntry], None] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> list[MediaEntry]:
    """把 gallery-dl 的 media 消息流聚合成**按作品去重**的条目列表。

    - 同一 ``post_shortcode`` 的多条 media 合并成一条（多图作品 = 1 条）；
    - 纯图片 / 纯视频 / 混合都保留，用 ``extra["media_type"]`` 区分；
    - ``limit > 0`` 时达到条数立即停止迭代（不抓完整个主页再截断）；
    - 消息流中途抛异常**不吞**：交给调用方决定"保留已得结果"还是报错。
    """
    cap = max(0, int(limit or 0))
    items: list[MediaEntry] = []
    current_key: str | None = None
    current_first: dict = {}
    current_images = 0
    current_videos = 0
    reached_limit = False

    def emit(callback: Callable[[Any], None] | None, value: Any) -> None:
        if callback is None:
            return
        try:
            callback(value)
        except Exception:  # noqa: BLE001 - 回调异常不应中断扫描
            pass

    def commit() -> None:
        nonlocal reached_limit
        if current_key is None:
            return
        stamp, readable = _publish_stamp(
            _first_value(current_first, "date", "post_date", default=None)
        )
        media_type = (
            "mixed"
            if current_images and current_videos
            else ("video" if current_videos else "image")
        )
        entry = MediaEntry(
            url=build_work_url(current_first, current_key),
            title=_clean_title(current_first),
            duration=None,
            uploader=str(
                _first_value(current_first, "username", "user", default=username)
                or username
            ),
            extra={
                "id": current_key,
                "platform": PLATFORM_INSTAGRAM,
                "post_id": str(_first_value(current_first, "post_id", "media_id", default="") or ""),
                "media_type": media_type,
                "image_count": current_images,
                "video_count": current_videos,
                "upload_date": stamp,
                "publish_time": readable,
                "source": "instagram",
            },
        )
        items.append(entry)
        emit(on_item, entry)
        emit(on_progress, len(items))
        if cap > 0 and len(items) >= cap:
            reached_limit = True

    for kwdict in (record for _url, record in _iter_file_records(messages)):
        if reached_limit or (stop_event is not None and stop_event.is_set()):
            break
        key = _shortcode_of(kwdict)
        if not key:
            continue
        if key != current_key:
            commit()
            if reached_limit:
                break
            current_key = key
            current_first = kwdict
            current_images = 0
            current_videos = 0
        if is_video_media(kwdict):
            current_videos += 1
        else:
            current_images += 1
    if not reached_limit:
        commit()
    return items


# ---------------------------------------------------------------------------
# 扫描器
# ---------------------------------------------------------------------------


class InstagramProfileScanner:
    """用 gallery-dl 枚举 Instagram 主页作品，返回 ``list[MediaEntry]``。

    Args:
        message_provider: 注入点——``callable(profile_url) -> Iterable[message]``。
            默认走 gallery-dl；测试注入假消息流（**不需要真实网络**）。
        cookie_file: Netscape cookies.txt 路径（空 = 未配置登录态）。
        proxy: 代理地址（透传给 gallery-dl）。
        timeout: 单次请求超时（秒，gallery-dl 的 ``extractor.timeout``）。
        sleep_request: 请求间隔（秒）；``None`` = 用 gallery-dl 默认值。
    """

    def __init__(
        self,
        *,
        message_provider: Callable[[str], Iterable[Any]] | None = None,
        cookie_file: str = "",
        proxy: str = "",
        timeout: float = 60.0,
        sleep_request: float | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._message_provider = message_provider
        self.cookie_file = str(cookie_file or "")
        self.proxy = str(proxy or "")
        #: 延迟解析结果（``None`` = 还没解析；见 :meth:`_effective_proxy`）。
        self._resolved_proxy: str | None = None
        self.timeout = max(5.0, float(timeout or 60.0))
        self.sleep_request = sleep_request
        self._logger = logger or logging.getLogger("unifiedmedia.downloader.instagram_scan")

    def _effective_proxy(self) -> str:
        """本次扫描真正要交给 gallery-dl 的代理串（延迟解析 + 记忆化）。

        解析要 DNS/TCP，只在**真正要跑 gallery-dl** 时做（扫描线程里），
        构造扫描器时不碰网络。空串直接返回空串，一行配置都不加。
        """
        proxy = str(self.proxy or "")
        if not proxy:
            return ""
        if self._resolved_proxy is None:
            from app.services.downloader import proxy_routing

            self._resolved_proxy = proxy_routing.resolve_proxy_text(proxy)
        return self._resolved_proxy

    # -- 主流程 -----------------------------------------------------------
    def scan(
        self,
        url: str,
        limit: int = 0,
        order: str = ORDER_NEWEST,
        since: object = None,
        *,
        enrich: bool | None = None,  # 与 ProfileScanner 签名对齐；gallery-dl 已带全字段
        on_status: StatusCallback | None = None,
    ) -> list[MediaEntry]:
        """扫描主页并返回条目清单（与 ``ProfileScanner.scan`` 同契约）。

        Raises:
            InstagramScanError: 链接不合法、组件缺失、登录态缺失/失效、
                限流、网络失败，或"匿名拿到空结果"（**绝不静默降级**）。
        """
        username = instagram_profile_username(url)
        order = order if order in ORDER_CHOICES else ORDER_NEWEST
        cap = max(0, int(limit or 0))
        self._emit(on_status, f"开始扫描 Instagram：{username}")

        cookie_path = self._validated_cookie_file()
        self._emit(
            on_status,
            "已读取 Instagram 登录态" if cookie_path else "未配置 Instagram 登录态（匿名访问）",
        )

        provider = self._message_provider or self._gallery_dl_messages
        try:
            messages = provider(f"https://www.instagram.com/{username}/posts/")
        except InstagramScanError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转中文，绝不让裸异常逃到 UI
            raise InstagramScanError(f"无法启动 Instagram 主页扫描：{friendly_instagram_error(exc)}") from None

        items: list[MediaEntry] = []
        interrupted = ""
        try:
            items = aggregate_post_messages(
                messages, username=username, limit=cap, on_progress=lambda count: self._emit(
                    on_status, f"已获取 {count} 条作品"
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单个作品解析失败不整体失败
            interrupted = friendly_instagram_error(exc)
            if items:
                self._emit(on_status, f"扫描中断，已保留已获取的 {len(items)} 条：{interrupted}")
            else:
                raise InstagramScanError(interrupted) from None

        if not items:
            # ★ 反向验证锚点：这里**必须**抛错，不能 `return []`。
            #   Instagram 匿名访问会被重定向到登录页，空列表会让用户以为博主没作品。
            if not cookie_path:
                raise InstagramScanError(
                    "没有从该主页取到任何作品，且当前未配置 Instagram 登录态。"
                    "Instagram 主页在匿名访问下会被重定向到登录页，扫描结果不可信。"
                    + _NO_COOKIE_HINT
                )
            if interrupted:
                raise InstagramScanError(interrupted)
            self._emit(on_status, "未从该主页取到任何作品（主页可能为空）")
            return []

        items = dedupe_entries(items)
        items = apply_since(items, since)
        items = apply_order(items, order)
        if cap > 0:
            items = items[:cap]
        self._emit(on_status, f"扫描完成：{len(items)} 条")
        return items

    # -- 登录态 -----------------------------------------------------------
    def _validated_cookie_file(self) -> str:
        """配置了 cookies.txt 就必须真的存在；配了坏路径要立刻报，不要走到网络。"""
        if not self.cookie_file:
            return ""
        path = Path(self.cookie_file)
        if not path.is_file():
            raise InstagramScanError(
                f"已配置的 Instagram cookies.txt 不存在：{path}。"
                "请在「设置 → Cookies」重新导入，或清空该设置后重试。"
            )
        if not cookie_file_has_instagram_login(path):
            raise InstagramScanError(
                f"已配置的 cookies.txt 里没有可用的 Instagram sessionid：{path}。"
                "请重新导出 Instagram 登录态后再次导入。"
            )
        return str(path)

    # -- gallery-dl 通路 --------------------------------------------------
    def _gallery_dl_messages(self, profile_url: str) -> Iterable[Any]:
        """默认消息来源：配置 gallery-dl 后返回主页 extractor（可迭代）。"""
        gdl_config, gdl_extractor = _require_gallery_dl()
        # 配置必须在构造 extractor **之前**设置：gallery-dl 在 __init__ 里读配置。
        if self.cookie_file:
            gdl_config.set(("extractor",), "cookies", self.cookie_file)
        # 与 yt-dlp 扫描走**同一套**代理判定：socks5 不通 → 同端口 HTTP；
        # 探测失败 → 原始串 + WARNING（不在这里拦死扫描）。空串 → 不加任何配置。
        proxy = self._effective_proxy()
        if proxy:
            gdl_config.set((), "proxy", proxy)
            gdl_config.set(("extractor",), "proxy", proxy)
        if self.sleep_request is not None:
            gdl_config.set(("extractor", "instagram"), "sleep-request", self.sleep_request)
        gdl_config.set(("extractor",), "timeout", self.timeout)
        try:
            extractor_instance = gdl_extractor.find(profile_url)
        except Exception as exc:  # noqa: BLE001 - gallery-dl 内部异常统一转中文
            raise InstagramScanError(f"无法启动 Instagram 主页扫描：{friendly_instagram_error(exc)}") from None
        if extractor_instance is None:
            raise InstagramScanError("无法识别该 Instagram 主页链接，请确认地址是否正确。")
        return extractor_instance

    @staticmethod
    def _emit(callback: Callable[[str], None] | None, message: str) -> None:
        if callback is None:
            return
        try:
            callback(message)
        except Exception:  # noqa: BLE001 - 回调异常不应中断扫描
            pass


def scan(url: str, limit: int = 0, order: str = ORDER_NEWEST, since: object = None, **kwargs: Any) -> Sequence[MediaEntry]:
    """便捷入口：等价于 ``InstagramProfileScanner(**kwargs).scan(...)``。"""
    return InstagramProfileScanner(**kwargs).scan(url, limit=limit, order=order, since=since)
