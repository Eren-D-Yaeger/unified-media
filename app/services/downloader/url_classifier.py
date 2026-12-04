"""链接类型启发式分类（纯函数，不联网）。

职责：为"粘贴链接就自动下载"提供离线的 kind 初判——用户粘一个 URL 时，在**不发任何
请求**的前提下先猜它是视频还是图片，猜错了由下载服务在 yt-dlp 失败后用另一种 kind 兜底
重试一次。

为什么必须是纯函数：
1. 粘贴动作发生在 UI 线程，任何 I/O 或网络都会卡界面；
2. 判断结果只影响"先试哪种下载器"，判错有兜底，所以宁可简单可靠；
3. 调用方（服务层）不写 try/except，因此这里对外承诺**永不抛异常、永不做 I/O**。

为什么默认 ``VIDEO`` 而不是 ``IMAGE``：视频站远多于图站。虽然两个方向猜错都能靠兜底
救回来，但 VIDEO 作默认的整体命中率更高（B 站 / YouTube / 小红书笔记全是视频）。
"""

from __future__ import annotations

import enum
import os
import re
from urllib.parse import urlsplit


class LinkGuess(str, enum.Enum):
    """链接类型猜测结果。

    继承 ``str`` 是为了让结果既能直接和字符串常量比较，也能原样写进 settings / 日志，
    不需要调用方再转换一次。
    """

    VIDEO = "video"
    IMAGE = "image"


#: 图片直链扩展名。用 frozenset：判定前已统一 ``lower()``，成员判定 O(1)，
#: 且 frozenset 挡住"以后手改时重复追加一项"这类无意义改动。
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".avif",
        ".tif",
        ".tiff",
        ".heic",
        ".svg",
    }
)

#: 视频直链 / 清单扩展名。含 ``.m3u8``：HLS 清单是 yt-dlp 最常吃到的形态，
#: 虽然它本身不是视频文件，但交给视频下载器才是对的。
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".flv",
        ".avi",
        ".m4v",
        ".ts",
        ".m3u8",
    }
)

#: 图站白名单（按域名判定，含子域）。用 frozenset 表示"顺序无关、命中任意一个即 IMAGE"。
#: 这些站点的详情页 URL 里常常没有任何图片扩展名，只能靠域名认出来。
IMAGE_DOMAINS: frozenset[str] = frozenset(
    {
        "pixiv.net",
        "danbooru.donmai.us",
        "gelbooru.com",
        "safebooru.org",
        "yande.re",
        "konachan.com",
        "artstation.com",
        "deviantart.com",
        "flickr.com",
        "imgur.com",
        "500px.com",
        "unsplash.com",
        "pexels.com",
        "behance.net",
        "huaban.com",
        "duitang.com",
        "lofter.com",
        "pinterest.com",
        "pinimg.com",
        "gettyimages.com",
        "shutterstock.com",
        "photobucket.com",
        "smugmug.com",
        "weheartit.com",
    }
)

#: 图片路径特征（Pixiv 作品页 / Pinterest pin / 相册 / 插画页）。
#: 用 tuple 而不是 set：保持人读顺序，便于以后按命中频率调整，也方便日志里复现顺序。
#: 注意这里**故意不含** ``/explore/`` 之类泛路径——小红书笔记页就是 ``/explore/``，
#: 而它大概率是视频，判成 IMAGE 会让兜底多跑一次。
IMAGE_PATH_MARKERS: tuple[str, ...] = (
    "/artworks/",
    "/pin/",
    "/gallery/",
    "/galleries/",
    "/photos/",
    "/photo/",
    "/illust/",
)

#: 「这个站点/链接我根本处理不了」——只有这类错误值得换一种 kind 重试一次。
_UNSUPPORTED_KEYWORDS: tuple[str, ...] = (
    "unsupported url",
    "is not a valid url",
    "no suitable infoextractor",
    "unable to extract",
    "no video formats found",
    "unsupported site",
    "no media found",
    "there's no video",
    "there’s no video",  # 同一个报错的弯引号变体（部分终端的本地化输出）
    "no video in this",
    # 本仓库自己会把 "Unsupported URL" 译成中文再落进 task.error
    # （见 download_service._readable_error），所以这里必须认得那句中文，
    # 否则「智能下载」的换类型兜底会因为读到中文而静默失效。
    "不被下载引擎识别",
)

#: 「不是 kind 的问题」——画质不可用 / 网络 / 登录态 / HTTP 状态 / 加密内容。
#: 换 kind 重试只会再失败一次，白耗一次网络，所以必须先于白名单命中。
_NON_RETRY_KEYWORDS: tuple[str, ...] = (
    # 画质不可用：换图片更没用
    "requested format is not available",
    # 视频本身被删/下架
    "this video is unavailable",
    # 登录态：需要 cookie / 会员 / 年龄验证
    "sign in",
    "login",
    "cookies",
    # 网络层：换 kind 也是同样的网络
    "timed out",
    "timeout",
    "connection",
    # HTTP 状态：是权限或限流问题，不是解析不了链接
    "http error 403",
    "http error 404",
    "http error 429",
    # 加密内容：任何 kind 都拿不到明文
    "drm",
    "protected",
)


def _manual_split(text: str) -> tuple[str, str]:
    """``urlsplit`` 给不出 host 时的手工切分，返回 ``(host, path)``。

    为什么需要：用户粘贴的经常是 ``example.com/a.jpg`` 这种没有 scheme 的裸地址，
    ``urlsplit`` 会把它整体当成 path，于是拿不到 host、图站白名单就失效了。
    """
    # 手工切分拿不到结构，只能先把 fragment / query 砍掉
    stripped = text.split("#", 1)[0].split("?", 1)[0]
    if "://" in stripped:
        stripped = stripped.split("://", 1)[1]
    if "/" in stripped:
        head, rest = stripped.split("/", 1)
        path = "/" + rest
    else:
        # 没有斜杠说明整串都是"最后一个段"，当 path 用（如裸文件名 a.jpg）
        head, path = "", stripped
    # 去掉 userinfo 与端口，只留主机名
    host = head.split("@")[-1].split(":")[0]
    # 主机名至少得像个域名，否则宁可不认，避免把 "not a url" 当域名
    if " " in host or "." not in host:
        host = ""
    return host.lower(), path


def _host_and_path(text: str) -> tuple[str, str]:
    """取 ``(host, path)``；解析不出来就退回手工切分。"""
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        path = parts.path or ""
        # host 为空但 path 不像绝对路径 → 大概率是"裸地址"，再手工看一眼
        if host or path.startswith("/") or not path:
            return host, path
    except ValueError:
        # 极少数畸形输入（如未闭合的 IPv6 括号）会让 urlsplit 抛 ValueError
        pass
    return _manual_split(text)


def _extension_of(path: str) -> str:
    """取 path 最后一个 ``/`` 之后文件名的小写扩展名（无扩展名返回空串）。"""
    basename = path.rsplit("/", 1)[-1]
    # splitext 已处理 "a.tar.jpg" 这类多段后缀，只取最后一段
    return os.path.splitext(basename)[1].lower()


def _matches_image_domain(host: str) -> bool:
    """host 是否命中图站白名单（含子域）。"""
    if not host:
        return False
    # 去掉 www. 与结尾的点：这两种写法对判定没有信息量
    normalized = host.rstrip(".")
    if normalized.startswith("www."):
        normalized = normalized[len("www.") :]
    for domain in IMAGE_DOMAINS:
        # 用 ".domain" 前缀匹配而不是裸 endswith，避免 "notpixiv.net" 这类误命中
        if normalized == domain or normalized.endswith("." + domain):
            return True
    return False


def _has_i_image_marker(path: str) -> bool:
    """path 里是否有独立成段的 ``/i/`` 图片特征（如 ``/i/photo-123``）。

    要求后一段长度 > 1：``/i/`` 空尾段和 ``/i/a`` 这种单字符占位太像路由噪声，
    误判成 IMAGE 只会让兜底白跑一次。
    """
    segments = [segment for segment in path.lower().split("/") if segment]
    for index, segment in enumerate(segments[:-1]):
        if segment == "i" and len(segments[index + 1]) > 1:
            return True
    return False


def _matches_image_path(path: str) -> bool:
    """path 是否命中图片路径特征。"""
    if not path:
        return False
    lowered = path.lower()
    if any(marker in lowered for marker in IMAGE_PATH_MARKERS):
        return True
    return _has_i_image_marker(path)


def guess_kind(url: str) -> LinkGuess:
    """根据 URL 猜下载类型。无法判断时返回 LinkGuess.VIDEO。

    永不抛异常：None / 空串 / 畸形 URL 一律返回 VIDEO。
    """
    # 整个函数兜底 try：调用方（UI 粘贴回调、服务层）不写 try/except，
    # 这里漏一个异常出去就是一次界面崩溃，代价远大于"猜错一次 kind"。
    try:
        if not isinstance(url, str):
            return LinkGuess.VIDEO
        text = url.strip()
        if not text:
            return LinkGuess.VIDEO

        host, path = _host_and_path(text)

        # 规则 2：扩展名最可靠——直接指向一个具体文件，不需要理解站点结构
        extension = _extension_of(path)
        if extension in IMAGE_EXTENSIONS:
            return LinkGuess.IMAGE
        if extension in VIDEO_EXTENSIONS:
            return LinkGuess.VIDEO

        # 规则 3：图站详情页（/artworks/123、/users/xxx）通常没有扩展名，只能认域名
        if _matches_image_domain(host):
            return LinkGuess.IMAGE

        # 规则 4：非白名单站点上的图片路径特征
        if _matches_image_path(path):
            return LinkGuess.IMAGE
    except Exception:  # noqa: BLE001 - 契约要求永不抛异常，兜底优于崩溃
        return LinkGuess.VIDEO

    # 规则 5：默认视频（视频站远多于图站，兜底命中率更高）
    return LinkGuess.VIDEO


# ---------------------------------------------------------------------------
# 「主页 / 合集 / 播放列表」形态判定（批量入口，不是单个视频）
# ---------------------------------------------------------------------------

#: B 站「个人空间」域名。合集与 UP 主主页都挂在这里，而单个视频页在
#: ``www.bilibili.com``——两条判据的 host 天然不同，这是"host 命中"那一半的由来。
_BILIBILI_SPACE_HOST = "space.bilibili.com"

#: B 站合集在**路径**上的两种写法（第三种 ``?sid=`` 看 query，见常量下方说明）：
#: 1. ``space.bilibili.com/<mid>/lists/<sid>?type=season``（合集/season）
#: 2. ``space.bilibili.com/<mid>/channel/collectiondetail?sid=<sid>``（频道合集）
_BILIBILI_COLLECTION_PATH_MARKERS: tuple[str, ...] = (
    "/lists/",
    "/channel/collectiondetail",
)

#: 语言前缀段（``zh-Hans`` / ``zh-CN`` / ``en`` 这类）。B 站会把站内语言写进路径，
#: 例如 ``space.bilibili.com/zh-Hans/96822050``。判定前必须跳掉它，否则
#: "紧接着的那一段才是 mid" 这个前提不成立，带前缀的主页链接就认不出来
#: （这类链接同时会让 yt-dlp 报 Unsupported URL）。
_LANG_SEGMENT_RE = re.compile(r"[a-z]{2,3}(?:-[a-z]{2,4})?\Z")

#: YouTube 频道 id 形态：``UC`` + 22 位。注意 ``UC`` 是**大小写敏感**的，
#: 所以匹配前不能把路径整体 lower()，否则 ``/channel/UCxxxx`` 永远匹配不上。
_YT_CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}\Z")

#: Instagram 用户名允许字符（字母数字点下划线，≤30）。
_INSTAGRAM_USERNAME_RE = re.compile(r"[A-Za-z0-9._]{1,30}\Z")

#: Instagram 作品路径（``/p/<code>``、``/reel/<code>``、``/tv/<code>``）：
#: 指向单个作品，**不是**主页批量入口。
_INSTAGRAM_WORK_PATH_RE = re.compile(r"^/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+", re.IGNORECASE)

#: Instagram 的保留一级路径（功能页 / 登录页 / 话题页…），命中就不是博主主页。
_INSTAGRAM_RESERVED_SEGMENTS: frozenset[str] = frozenset(
    {
        "p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct",
        "about", "developer", "legal", "api", "web", "graphql", "oauth",
        "challenge", "emails", "session", "privacy", "terms", "help", "nametag",
        "music", "topics", "locations", "invites", "your_activity", "reels_audio",
    }
)


def _host_is(host: str, domain: str) -> bool:
    """host 是否等于 ``domain`` 或是它的子域（按段边界判定）。

    用 ``==`` 或 ``endswith("." + domain)`` 而不是裸 ``endswith``：
    否则 ``notspace.bilibili.com`` / ``youtube.com.evil.example`` 都会被误命中。
    """
    if not host:
        return False
    normalized = host.rstrip(".")
    return normalized == domain or normalized.endswith("." + domain)


def _host_path_query(text: str) -> tuple[str, str, str]:
    """取 ``(host, path, query)``；解析不出来就退回手工切分。

    比 :func:`_host_and_path` 多返回 query：B 站合集还有 ``?sid=`` 这一种形态，
    只看 path 认不出来。
    """
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        path = parts.path or ""
        if host or path.startswith("/") or not path:
            return host, path, parts.query or ""
    except ValueError:
        # 畸形输入（未闭合的 IPv6 括号等）会抛 ValueError，退回手工切分
        pass
    host, path = _manual_split(text)
    # 手工切分只给 host/path，query 从原文补（``_manual_split`` 会先砍掉它）
    head = text.split("#", 1)[0]
    query = head.split("?", 1)[1] if "?" in head else ""
    return host, path, query


def _segments_without_lang(path: str) -> list[str]:
    """路径分段（小写），并跳掉开头的语言前缀（``zh-Hans`` 之类）。"""
    segments = [segment for segment in path.lower().split("/") if segment]
    if segments and _LANG_SEGMENT_RE.match(segments[0]):
        return segments[1:]
    return segments


def guess_profile_kind(url: str) -> str:
    """判断 URL 是不是「主页 / 合集 / 播放列表」这类**批量入口**而非单个视频。

    返回值只有四种：

    - ``"collection"``：B 站合集。判据 = host 是 ``space.bilibili.com`` **且**
      路径含 ``/lists/``（``/96822050/lists/8416634?type=season``）**或**含
      ``/channel/collectiondetail`` **或** query 含 ``sid=``。
    - ``"space"``：B 站 UP 主主页。判据 = host 是 ``space.bilibili.com`` **且**
      去掉语言前缀后**只剩一段纯数字**（``/96822050``）；
      ``/96822050/video``、``/96822050/index.html`` 这类带后缀的都**不算**。
    - ``"playlist"``：YouTube 播放列表 / 频道。判据 = host 是 YouTube **且**
      （路径是 ``/playlist`` 且 query 有 ``list=``）**或**（首段以 ``@`` 开头）
      **或**（``/channel/UC`` + 22 位频道 id）。
    - ``"instagram"``：Instagram **博主主页**。判据 = host 是 Instagram **且**
      路径去掉空段后**只剩一段**合法用户名（``/nasa/``、``/nasa?hl=zh-cn``），
      且这一段不在保留路径表里；``/p/<code>``、``/reel/<code>``、``/reels/``、
      ``/explore/`` 这些作品页 / 功能页一律**不**算。
    - ``""``：不是批量入口（单视频页、短链、任意其它站点、畸形输入）。

    **为什么判据必须是 host + 路径特征双命中**：只认路径会把
    ``www.bilibili.com/video/BVxxx``、``b23.tv/xxx`` 短链、以及任意站点上恰好
    含 ``/lists/`` 的页面一起误判成合集——用户粘一个单视频却被引导去扫主页，
    比原始问题更难理解。只认 host 也不行：``space.bilibili.com`` 下既可能是合集，
    也可能是单个视频页（``/96822050/video``）。

    契约与 :func:`guess_kind` 一致：**永不抛异常、永不做 I/O**。
    调用方是 UI 的提交前预检（跑在主线程上），畸形输入返回 ``""``。
    """
    # 整个函数兜底 try：预检在提交路径上，漏一个异常出去就是一次界面崩溃，
    # 代价远大于"认不出一个主页链接"（认不出只是退回原来的行为）。
    try:
        if not isinstance(url, str):
            return ""
        text = url.strip()
        if not text:
            return ""

        host, path, query = _host_path_query(text)
        lowered_path = path.lower()
        lowered_query = query.lower()

        # 规则 1：B 站合集 / 主页（都只可能挂在 space.bilibili.com 上）
        if _host_is(host, _BILIBILI_SPACE_HOST):
            if any(marker in lowered_path for marker in _BILIBILI_COLLECTION_PATH_MARKERS):
                return "collection"
            if "sid=" in lowered_query:
                return "collection"
            segments = _segments_without_lang(lowered_path)
            # 规则 2：UP 主主页 = 去掉语言前缀后只剩一段纯数字 mid
            if len(segments) == 1 and segments[0].isdigit():
                return "space"
            return ""

        # 规则 3：YouTube 播放列表 / 频道（同样要求 host 是 YouTube）
        if _host_is(host, "youtube.com"):
            # 这里用**原始大小写**分段：``/channel/UC…`` 的 ``UC`` 不能小写
            segments = [segment for segment in path.split("/") if segment]
            if segments and segments[0].lower() == "playlist" and "list=" in lowered_query:
                return "playlist"
            if segments and segments[0].startswith("@") and len(segments[0]) > 1:
                return "playlist"
            if (
                len(segments) >= 2
                and segments[0].lower() == "channel"
                and _YT_CHANNEL_ID_RE.match(segments[1])
            ):
                return "playlist"
            return ""

        # 规则 4：Instagram 博主主页（``/username/``）
        # 作品页（``/p/<code>``、``/reel/<code>``）属于单个作品，交给「图片下载」，
        # 不能被引导到主页批量——否则用户粘一条作品链接却被告知"去扫主页"。
        # query 一律忽略：``?hl=zh-cn`` 之类的界面语言参数不改变链接语义。
        if _host_is(host, "instagram.com"):
            if _INSTAGRAM_WORK_PATH_RE.match(path):
                return ""
            segments = [segment for segment in path.split("/") if segment]
            if len(segments) != 1:
                return ""
            username = segments[0].lstrip("@")
            if username.casefold() in _INSTAGRAM_RESERVED_SEGMENTS:
                return ""
            if not _INSTAGRAM_USERNAME_RE.match(username):
                return ""
            return "instagram"
    except Exception:  # noqa: BLE001 - 契约要求永不抛异常，兜底优于崩溃
        return ""
    return ""


def is_unsupported_error(error: str) -> bool:
    """判断 yt-dlp 的报错是否属于「这个站点/链接我根本处理不了」。

    只有这类错误才值得换一种 kind 重试一次；画质不可用、网络超时、
    需要登录、被墙这类**不该**触发重试。永不抛异常。
    """
    try:
        if not isinstance(error, str):
            return False
        lowered = error.lower()
        if not lowered.strip():
            return False

        # 顺序敏感：先查"不该重试"的黑名单。
        # 否则 "Unable to extract ... cookies required" 会因为命中
        # "unable to extract" 被判成可重试，白打一次网络再失败一次。
        for keyword in _NON_RETRY_KEYWORDS:
            if keyword in lowered:
                return False

        for keyword in _UNSUPPORTED_KEYWORDS:
            if keyword in lowered:
                return True
    except Exception:  # noqa: BLE001 - 契约要求永不抛异常
        return False
    return False
