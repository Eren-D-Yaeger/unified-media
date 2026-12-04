"""单元测试：链接类型启发式分类（app.services.downloader.url_classifier）。

覆盖点：``guess_kind`` 的五条规则逐条验证（扩展名 / 图站白名单全表 / 图片路径特征 /
默认 VIDEO）、边界与畸形输入、关键反例（小红书笔记、B 站、YouTube）、
``is_unsupported_error`` 的白名单与黑名单以及**判定顺序陷阱**、幂等性。
"""

from __future__ import annotations

import pytest

from app.services.downloader.url_classifier import (
    IMAGE_DOMAINS,
    IMAGE_EXTENSIONS,
    IMAGE_PATH_MARKERS,
    VIDEO_EXTENSIONS,
    LinkGuess,
    _UNSUPPORTED_KEYWORDS,
    guess_kind,
    guess_profile_kind,
    is_unsupported_error,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------
# 契约里的白名单全表（故意在测试里硬写一份，而不是从模块读：
# 模块里少写/写错一个域名时，从模块读的参数化是发现不了的）
# --------------------------------------------------------------------------
CONTRACT_IMAGE_DOMAINS: tuple[str, ...] = (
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
)

#: 每个域名配一条**中性路径**（不含图片扩展名、不含图片路径特征），
#: 这样命中只可能来自"域名规则"本身。
DOMAIN_CASES: tuple[tuple[str, str], ...] = (
    ("pixiv.net", "https://www.pixiv.net/users/12345"),
    ("danbooru.donmai.us", "https://danbooru.donmai.us/posts?tags=cat"),
    ("gelbooru.com", "https://gelbooru.com/index.php?page=post"),
    ("safebooru.org", "https://safebooru.org/index.php?id=1"),
    ("yande.re", "https://yande.re/post/show/123456"),
    ("konachan.com", "https://konachan.com/post/show/123456"),
    ("artstation.com", "https://www.artstation.com/artistname"),
    ("deviantart.com", "https://www.deviantart.com/someone"),
    ("flickr.com", "https://www.flickr.com/people/someone"),
    ("imgur.com", "https://imgur.com/user/abc"),
    ("500px.com", "https://500px.com/p/photographer"),
    ("unsplash.com", "https://unsplash.com/@someone"),
    ("pexels.com", "https://www.pexels.com/@someone"),
    ("behance.net", "https://www.behance.net/someone"),
    ("huaban.com", "https://huaban.com/boards/12345"),
    ("duitang.com", "https://www.duitang.com/people/12345/"),
    ("lofter.com", "https://someone.lofter.com/post/12345"),  # 子域形态
    ("pinterest.com", "https://www.pinterest.com/someone"),
    ("pinimg.com", "https://i.pinimg.com/originals/aa/bb/cc/x"),  # 子域形态
    ("gettyimages.com", "https://www.gettyimages.com/search/2/image?phrase=cat"),
    ("shutterstock.com", "https://www.shutterstock.com/search/cat"),
    ("photobucket.com", "https://photobucket.com/user/x"),
    ("smugmug.com", "https://someone.smugmug.com/Travel"),
    ("weheartit.com", "https://weheartit.com/someone"),
)


# --------------------------------------------------------------------------
# 规则 1：空值 / 非字符串 → VIDEO
# --------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "   ", "\t\n ", 0, 123, b"x.jpg", [], {}, object()])
def test_empty_or_non_string_is_video(value: object) -> None:
    """空值与非字符串一律 VIDEO，且不抛异常。"""
    assert guess_kind(value) is LinkGuess.VIDEO  # type: ignore[arg-type]


def test_empty_string_does_not_raise() -> None:
    """空串是最常见的粘贴事故（误触回车），必须安静地返回 VIDEO。"""
    assert guess_kind("") is LinkGuess.VIDEO


# --------------------------------------------------------------------------
# 规则 2：扩展名
# --------------------------------------------------------------------------
@pytest.mark.parametrize("extension", sorted(IMAGE_EXTENSIONS))
def test_image_extensions(extension: str) -> None:
    """每个图片扩展名都判 IMAGE。"""
    assert guess_kind(f"https://example.com/dir/file{extension}") is LinkGuess.IMAGE


@pytest.mark.parametrize("extension", sorted(VIDEO_EXTENSIONS))
def test_video_extensions(extension: str) -> None:
    """每个视频扩展名都判 VIDEO（哪怕站点未知名）。"""
    assert guess_kind(f"https://example.com/dir/file{extension}") is LinkGuess.VIDEO


def test_image_extension_is_case_insensitive() -> None:
    """扩展名大小写不敏感：Windows 上粘贴来的链接经常是大写。"""
    assert guess_kind("https://example.com/a.JPG") is LinkGuess.IMAGE
    assert guess_kind("https://example.com/a.Png") is LinkGuess.IMAGE
    assert guess_kind("https://example.com/a.WEBP") is LinkGuess.IMAGE


def test_image_extension_ignores_query_and_fragment() -> None:
    """扩展名判定要看 path，不能被 query / fragment 带偏。"""
    assert guess_kind("https://example.com/a.JPG?x=1#y") is LinkGuess.IMAGE
    assert guess_kind("https://example.com/a.jpg?v=2") is LinkGuess.IMAGE


def test_multi_dot_filename_uses_last_extension() -> None:
    """`a.tar.jpg` 取最后一段后缀。"""
    assert guess_kind("https://example.com/a.tar.jpg") is LinkGuess.IMAGE
    assert guess_kind("https://example.com/movie.2024.mp4") is LinkGuess.VIDEO


def test_extension_on_bare_host_without_scheme() -> None:
    """没有 scheme 的裸地址也要能认出扩展名。"""
    assert guess_kind("example.com/a.jpg") is LinkGuess.IMAGE
    assert guess_kind("a.jpg") is LinkGuess.IMAGE


def test_unknown_extension_falls_through_to_video() -> None:
    """不认识的后缀不给 IMAGE，落回默认 VIDEO。"""
    assert guess_kind("https://example.com/file.zip") is LinkGuess.VIDEO
    assert guess_kind("https://example.com/file.txt") is LinkGuess.VIDEO


# --------------------------------------------------------------------------
# 规则 3：图站白名单（全表参数化）
# --------------------------------------------------------------------------
def test_image_domain_whitelist_matches_contract() -> None:
    """模块里的白名单必须与任务契约完全一致（少一个/多一个都算漂移）。"""
    assert IMAGE_DOMAINS == frozenset(CONTRACT_IMAGE_DOMAINS)


@pytest.mark.parametrize(("domain", "url"), DOMAIN_CASES)
def test_image_domain_whitelist(domain: str, url: str) -> None:
    """白名单里每个图站都判 IMAGE（中性路径，命中只可能来自域名规则）。"""
    assert domain in IMAGE_DOMAINS
    assert guess_kind(url) is LinkGuess.IMAGE


@pytest.mark.parametrize(
    "url",
    [
        "https://WWW.PIXIV.NET/users/12345",  # 大写 host
        "https://www.pixiv.net.:443/users/12345",  # 结尾点 + 端口
        "https://user:pass@pixiv.net/users/12345",  # 带 userinfo
        "http://pixiv.net/users/12345",  # 非 https
    ],
)
def test_image_domain_normalization(url: str) -> None:
    """host 归一化：大写、结尾点、端口、userinfo 都不该影响命中。"""
    assert guess_kind(url) is LinkGuess.IMAGE


def test_image_domain_requires_segment_boundary() -> None:
    """裸 endswith 会把 notpixiv.net 误判成 pixiv.net，这里必须挡住。"""
    assert guess_kind("https://notpixiv.net/users/1") is LinkGuess.VIDEO
    assert guess_kind("https://pixiv.net.evil.example/users/1") is LinkGuess.VIDEO


def test_non_whitelisted_domain_defaults_to_video() -> None:
    """相似但不是白名单的域名落回 VIDEO。"""
    assert guess_kind("https://example.com/users/12345") is LinkGuess.VIDEO


# --------------------------------------------------------------------------
# 规则 4：图片路径特征
# --------------------------------------------------------------------------
@pytest.mark.parametrize("marker", IMAGE_PATH_MARKERS)
def test_image_path_markers_are_all_used(marker: str) -> None:
    """IMAGE_PATH_MARKERS 里每一项目都要真的被用上（非白名单域名）。"""
    assert guess_kind(f"https://example.com{marker}12345") is LinkGuess.IMAGE


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/artworks/998877",
        "https://example.com/ARTWORKS/998877",  # 大小写不敏感
        "https://example.com/pin/123456/",
        "https://example.com/pin/abcdefgh",
        "https://example.com/gallery/2024/07",
        "https://example.com/galleries/2024/07",
        "https://example.com/photos/vacation/day1",
        "https://example.com/photo/2024-07-01",
        "https://example.com/illust/77",
        "https://example.com/illust/77?x=1",
        "https://example.com/i/photo-1234",
        "https://example.com/i/abcdef",
    ],
)
def test_image_path_features(url: str) -> None:
    """非白名单站点也能靠路径特征认出来。"""
    assert guess_kind(url) is LinkGuess.IMAGE


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/i/",  # 空尾段
        "https://example.com/i/a",  # 尾段只有 1 个字符
        "https://example.com/i",  # 只有段本身
    ],
)
def test_slash_i_marker_requires_meaningful_tail(url: str) -> None:
    """`/i/` 要求后一段长度 > 1，否则噪声路由会被误判成图片。"""
    assert guess_kind(url) is LinkGuess.VIDEO


# --------------------------------------------------------------------------
# 规则 5：默认 VIDEO
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/",
        "https://example.com/watch",
        "https://example.com/v/abc123",
        "https://vimeo.com/123456789",
        "https://www.douyin.com/video/7300000000000000000",
        "https://www.kuaishou.com/short-video/3xabc123",
    ],
)
def test_default_is_video(url: str) -> None:
    """无法判断的链接一律 VIDEO。"""
    assert guess_kind(url) is LinkGuess.VIDEO


# --------------------------------------------------------------------------
# 关键反例（回归保护）
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # 小红书笔记页有 /explore/ 泛路径，必须是 VIDEO（教程/图文都可能，但视频更多）
        ("https://www.xiaohongshu.com/explore/65abc123", LinkGuess.VIDEO),
        ("https://www.xiaohongshu.com/discovery/item/65abc123", LinkGuess.VIDEO),
        ("https://www.bilibili.com/video/BV1xx411c7mD", LinkGuess.VIDEO),
        ("https://www.bilibili.com/video/BV1xx411c7mD/?spm_id_from=333.999", LinkGuess.VIDEO),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", LinkGuess.VIDEO),
        ("https://youtu.be/dQw4w9WgXcQ", LinkGuess.VIDEO),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", LinkGuess.VIDEO),
        # 反方向：真图片链接不能被判成视频
        ("https://i.imgur.com/a.jpg", LinkGuess.IMAGE),
        ("https://pbs.twimg.com/media/ABC123.jpg", LinkGuess.IMAGE),
    ],
)
def test_key_regressions(url: str, expected: LinkGuess) -> None:
    """真实站点的关键样本，判错会直接让用户多点一次"重试"。"""
    assert guess_kind(url) is expected


# --------------------------------------------------------------------------
# 边界与畸形输入
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "not a url",
        "https://",
        "http://",
        "://",
        "aHR0cHM6Ly9leGFtcGxlLmNvbS9hLmpwZw==",  # Base64 垃圾
        "?x=1",
        "#frag",
        "   https://example.com/?q=   ",
    ],
)
def test_malformed_urls_do_not_raise(url: str) -> None:
    """畸形输入永不抛异常，且落回 VIDEO。"""
    assert guess_kind(url) is LinkGuess.VIDEO


def test_very_long_url() -> None:
    """超长 URL（浏览器粘贴上限附近的量级）不崩，且规则照常生效。"""
    long_name = "a" * 5000
    assert guess_kind(f"https://example.com/{long_name}.jpg") is LinkGuess.IMAGE
    assert guess_kind(f"https://example.com/{long_name}") is LinkGuess.VIDEO


def test_url_with_port() -> None:
    """带端口不影响扩展名与域名判定。"""
    assert guess_kind("https://example.com:8443/a.jpg") is LinkGuess.IMAGE
    assert guess_kind("https://www.pixiv.net:443/users/12345") is LinkGuess.IMAGE


def test_link_guess_is_str_enum() -> None:
    """LinkGuess 继承 str，结果可直接与字符串比较。"""
    assert LinkGuess.IMAGE == "image"
    assert LinkGuess.VIDEO == "video"


# --------------------------------------------------------------------------
# is_unsupported_error
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "error",
    [
        "ERROR: Unsupported URL: https://x.com/a",
        "ERROR: 'abc' is not a valid URL",
        "ERROR: No suitable InfoExtractor for URL 'https://x.com/a'",
        "ERROR: Unable to extract video data",
        "ERROR: No video formats found",
        "ERROR: Unsupported site: example.com",
        "ERROR: No media found at https://x.com/a",
        "ERROR: There's no video in this page",
        "ERROR: No video in this link",
        "ERROR: no suitable infoextractor",  # 小写变体
    ],
)
def test_unsupported_error_whitelist(error: str) -> None:
    """这些报错说明"链接类型搞错了"，值得换一种 kind 再试一次。"""
    assert is_unsupported_error(error) is True


@pytest.mark.parametrize(
    "error",
    [
        "ERROR: Requested format is not available",
        "ERROR: This video is unavailable",
        "ERROR: Sign in to confirm your age",
        "ERROR: Login required",
        "ERROR: Use --cookies-from-browser to authenticate",
        "ERROR: Read timed out",
        "ERROR: timeout while fetching page",
        "ERROR: Connection reset by peer",
        "ERROR: HTTP Error 403: Forbidden",
        "ERROR: HTTP Error 404: Not Found",
        "ERROR: HTTP Error 429: Too Many Requests",
        "ERROR: This media is DRM protected",
        "ERROR: Content is protected by copyright",
    ],
)
def test_non_retry_error_blacklist(error: str) -> None:
    """这些不是 kind 的问题，换 kind 只会再失败一次。"""
    assert is_unsupported_error(error) is False


@pytest.mark.parametrize(
    "error",
    [
        # 顺序陷阱：黑名单关键词在后半段，白名单关键词在前半段
        "ERROR: Unable to extract player config (cookies required)",
        "ERROR: No suitable InfoExtractor; connection refused",
        "ERROR: Unsupported URL because login page returned HTTP Error 403",
        "ERROR: No video formats found; requested format is not available",
        "ERROR: Unable to extract data, read timed out",
    ],
)
def test_blacklist_wins_over_whitelist(error: str) -> None:
    """判定顺序：先黑名单后白名单。否则这些会误判成"可重试"。"""
    assert is_unsupported_error(error) is False


@pytest.mark.parametrize("value", [None, "", "   ", 0, 123, b"unsupported url", [], object()])
def test_unsupported_error_empty_or_non_string(value: object) -> None:
    """空值与非字符串一律 False，且不抛异常。"""
    assert is_unsupported_error(value) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "error",
    [
        "ERROR: something odd happened",
        "WARNING: falling back to generic extractor",
        "unable",  # 只有半个关键词
    ],
)
def test_unknown_error_is_not_unsupported(error: str) -> None:
    """认不出来的报错不触发重试（保守：重试要花一次网络）。"""
    assert is_unsupported_error(error) is False


# --------------------------------------------------------------------------
# 幂等
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://i.imgur.com/a.jpg",
        "https://www.xiaohongshu.com/explore/65abc123",
        "",
        None,
    ],
)
def test_guess_kind_is_idempotent(url: object) -> None:
    """同一输入连调两次结果相同（纯函数，无内部状态）。"""
    first = guess_kind(url)  # type: ignore[arg-type]
    second = guess_kind(url)  # type: ignore[arg-type]
    assert first is second


@pytest.mark.parametrize(
    "error",
    [
        "ERROR: Unsupported URL: https://x.com/a",
        "ERROR: Requested format is not available",
        "ERROR: Unable to extract player config (cookies required)",
        "",
    ],
)
def test_is_unsupported_error_is_idempotent(error: str) -> None:
    """同一报错连判两次结果相同。"""
    assert is_unsupported_error(error) is is_unsupported_error(error)


# --------------------------------------------------------------------------
# guess_profile_kind：主页 / 合集 / 播放列表（批量入口，不是单个视频）
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # ---- B 站合集：三种形态，含带语言前缀的写法（用户最常粘的那种）----
        (
            "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season",
            "collection",
        ),
        ("https://space.bilibili.com/96822050/lists/8416634?type=season", "collection"),
        ("https://space.bilibili.com/96822050/lists/8416634", "collection"),
        (
            "https://space.bilibili.com/96822050/channel/collectiondetail?sid=12345",
            "collection",
        ),
        # 只靠 ?sid= 的合集形态
        ("https://space.bilibili.com/96822050?sid=12345", "collection"),
        # ---- B 站 UP 主主页 ----
        ("https://space.bilibili.com/96822050", "space"),
        ("https://space.bilibili.com/zh-Hans/96822050", "space"),
        ("https://space.bilibili.com/96822050/", "space"),
        ("space.bilibili.com/96822050", "space"),  # 无 scheme 的裸地址
        # ---- YouTube 播放列表 / 频道 ----
        ("https://www.youtube.com/playlist?list=PL1234567890abcdef", "playlist"),
        ("https://www.youtube.com/@NASA", "playlist"),
        ("https://www.youtube.com/@NASA/videos", "playlist"),
        ("https://www.youtube.com/channel/UCabc1234567890123456789", "playlist"),
        ("https://youtube.com/@handle", "playlist"),
    ],
)
def test_profile_kind_detected(url: str, expected: str) -> None:
    """该认成批量入口的必须认出来（含 zh-Hans 前缀这种最坑的写法）。"""
    assert guess_profile_kind(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        # ---- 关键反例：单视频页 / 短链 / 列表页后缀，一个都不能误判 ----
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://www.bilibili.com/video/BV1xx411c7mD/?spm_id_from=333.999",
        "https://space.bilibili.com/96822050/video",          # 列表页，不是主页
        "https://space.bilibili.com/zh-Hans/96822050/video",  # 同上（带语言前缀）
        "https://space.bilibili.com/96822050/favlist",
        "https://b23.tv/abc123",                              # B 站短链
        "https://youtu.be/dQw4w9WgXcQ",                       # YouTube 单视频短链
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        # watch 带了 list= 也不是播放列表页（真正的播放列表是 /playlist?list=）
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1234567890abcdef",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/c/SomeChannel",              # 旧式 /c/ 不在契约内
        "https://www.youtube.com/user/someone",
        "https://example.com/lists/12345",                    # 路径像，host 不对
        "https://example.com/@someone",                       # 路径像，host 不对
        "https://vimeo.com/123456789",
        "https://space.bilibili.com/zh-Hans",                 # 只有语言前缀，没有 mid
    ],
)
def test_single_video_and_lookalikes_are_empty(url: str) -> None:
    """判据必须 host + 路径双命中：这些都不是批量入口，返回空串。"""
    assert guess_profile_kind(url) == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://notspace.bilibili.com/96822050",       # 裸 endswith 会误命中
        "https://space.bilibili.com.evil.example/96822050",
        "https://youtube.com.evil.example/@someone",
        "https://notyoutube.com/@someone",
    ],
)
def test_profile_kind_requires_segment_boundary(url: str) -> None:
    """域名按段边界判定：相似域名不能被当成真的 B 站空间 / YouTube。"""
    assert guess_profile_kind(url) == ""


@pytest.mark.parametrize(
    "value",
    ["", "   ", "\t\n ", None, 0, 123, b"x", [], {}, object()],
)
def test_profile_kind_empty_or_non_string_is_empty(value: object) -> None:
    """空值与非字符串返回空串，且**不抛异常**（契约与 guess_kind 一致）。"""
    assert guess_profile_kind(value) == ""  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    [
        "not a url",
        "https://",
        "://",
        "space.bilibili.com",          # 只有域名，没有 mid
        "space.bilibili.com/abc",      # mid 不是数字
        "?sid=1",
        "#frag@x",
        "aHR0cHM6Ly9leGFtcGxlLmNvbQ==",  # Base64 垃圾
        "https://space.bilibili.com/" + "a" * 3000,  # 超长非数字段
    ],
)
def test_profile_kind_malformed_does_not_raise(url: str) -> None:
    """畸形输入永不抛异常；认不出来就返回空串（退回原来的行为）。"""
    assert guess_profile_kind(url) == ""


def test_profile_kind_returns_plain_str_and_is_idempotent() -> None:
    """返回的是普通 str（调用方直接与 '' 比较），且纯函数无状态。"""
    url = "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season"
    first = guess_profile_kind(url)
    assert isinstance(first, str)
    assert guess_profile_kind(url) == first


def test_profile_kind_is_case_insensitive_on_host_and_path() -> None:
    """host 大小写不敏感（用户从浏览器复制的域名常带大写）。"""
    assert guess_profile_kind("https://SPACE.BILIBILI.COM/96822050") == "space"
    assert (
        guess_profile_kind("https://Space.Bilibili.com/96822050/LISTS/8416634")
        == "collection"
    )


def test_unsupported_url_hint_survives_translation() -> None:
    """中文译文的 marker 必须在白名单里，否则"智能下载"的换类型兜底会静默失效。

    具体链路：``download_service._error_from_outcome`` 把 ``Unsupported URL``
    译成中文写进 ``task.error`` → ``_should_fallback`` 再拿它去调
    ``is_unsupported_error``。翻译后认不出来 = 兜底永远不触发。
    """
    hint = "该链接不被下载引擎识别。若这是主页/合集/播放列表，请用「主页批量」页签。"
    assert "不被下载引擎识别" in " ".join(_UNSUPPORTED_KEYWORDS)
    assert is_unsupported_error(hint) is True
