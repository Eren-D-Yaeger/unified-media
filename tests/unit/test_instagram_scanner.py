"""Instagram 主页扫描器 / URL 识别 / 登录态导入（全部离线）。

铁律：这些用例**不许**访问真实 instagram.com。gallery-dl 的通路一律通过注入
``message_provider`` 换成假消息流；只有"组件不可用"那类用例会真的 import
gallery-dl 并读到本机版本（不联网）。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

import pytest

from app.services.downloader import instagram_scanner as scanner_mod
from app.services.downloader.instagram_scanner import (
    InstagramProfileScanner,
    InstagramScanError,
    aggregate_post_messages,
    cookie_file_has_instagram_login,
    default_instagram_cookie_file,
    friendly_instagram_error,
    gallery_dl_status,
    gallery_dl_version,
    import_instagram_cookies,
    instagram_profile_username,
    instagram_work_id,
    is_instagram_profile_url,
    is_instagram_scan_target,
    is_instagram_work_url,
    normalize_instagram_profile_url,
    normalize_instagram_work_url,
)
from app.services.downloader.profile_scanner import (
    ORDER_NEWEST,
    ORDER_OLDEST,
    MediaEntry,
    ScanError,
)
from app.services.downloader.url_classifier import guess_profile_kind


# ---------------------------------------------------------------------------
# 假 gallery-dl 消息流
# ---------------------------------------------------------------------------


def msg(url: str, shortcode: str, **extra: object) -> tuple[int, str, dict]:
    """一条 gallery-dl ``Message.Url``（形状与真实消息一致：类型 3 + URL + kwdict）。"""
    kwdict: dict = {"post_shortcode": shortcode, "username": "nasa"}
    kwdict.update(extra)
    return (3, url, kwdict)


def make_messages(count: int = 3, *, images: int = 1) -> list[tuple[int, str, dict]]:
    messages: list[tuple[int, str, dict]] = []
    for index in range(count):
        code = f"CODE{index}"
        for image in range(images):
            messages.append(
                msg(
                    f"https://scontent.cdninstagram.com/{code}_{image}.jpg",
                    code,
                    description=f"作品 {index}\n第二行",
                    date=datetime(2024, 1, index + 1, 12, 0),
                )
            )
    return messages


def cookie_file_at(tmp_path: Path, sessionid: str = "sess-123") -> Path:
    path = tmp_path / "instagram-cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        f".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\t{sessionid}\n"
        ".instagram.com\tTRUE\t/\tTRUE\t0\tds_user_id\t42\n",
        encoding="utf-8",
    )
    return path


def scanner(messages=None, *, cookie_file: str = "", provider=None) -> InstagramProfileScanner:
    if provider is None:
        payload = messages if messages is not None else []
        provider = lambda _url, _payload=payload: iter(_payload)  # noqa: E731
    return InstagramProfileScanner(message_provider=provider, cookie_file=cookie_file)


# ---------------------------------------------------------------------------
# 1) URL 识别：主页 / 作品 / reel / 带参数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/nasa/",
        "https://www.instagram.com/nasa",
        "https://instagram.com/nasa/",
        "https://www.instagram.com/nasa/?hl=zh-cn",
        "https://www.instagram.com/nasa?utm_source=x&hl=en",
        "www.instagram.com/nasa/",
        "https://WWW.INSTAGRAM.COM/NASA/",
        "https://www.instagram.com/@nasa/",
    ],
)
def test_profile_url_routes_to_instagram_profile(url: str) -> None:
    """主页（含 ?hl= 参数 / 大小写 / 无 scheme）必须路由成 instagram。"""
    assert guess_profile_kind(url) == "instagram"
    assert is_instagram_profile_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/p/Cabc123XYZ/",
        "https://www.instagram.com/reel/Cabc123XYZ/",
        "https://www.instagram.com/reels/Cabc123XYZ/",
        "https://www.instagram.com/tv/Cabc123XYZ/",
        "https://www.instagram.com/p/Cabc123XYZ/?hl=zh-cn",
        "https://www.instagram.com/explore/tags/nasa/",
        "https://www.instagram.com/accounts/login/",
        "https://www.instagram.com/",
        "https://www.instagram.com/nasa/reels/",
        "https://notinstagram.com/nasa/",
        "https://instagram.com.evil.example/nasa/",
    ],
)
def test_works_and_function_pages_are_not_profiles(url: str) -> None:
    """作品 / reel / 功能页 / 相似域名一律不是主页批量入口（返回空串）。"""
    assert guess_profile_kind(url) == ""
    assert is_instagram_profile_url(url) is False


def test_scan_target_accepts_profile_sub_pages_but_not_works() -> None:
    """扫描目标比"主页本体"宽松：/nasa/reels/ 可扫（归一成 /nasa/），作品不可。"""
    assert is_instagram_scan_target("https://www.instagram.com/nasa/") is True
    assert is_instagram_scan_target("https://www.instagram.com/nasa/reels/") is True
    assert is_instagram_scan_target("https://www.instagram.com/p/ABC/") is False
    assert is_instagram_scan_target("https://example.com/nasa/") is False


def test_non_instagram_routing_unchanged() -> None:
    """新规则不许影响 B 站 / YouTube 的既有判定。"""
    assert guess_profile_kind("https://space.bilibili.com/96822050") == "space"
    assert guess_profile_kind("https://space.bilibili.com/96822050/lists/8416634") == "collection"
    assert guess_profile_kind("https://www.youtube.com/@NASA") == "playlist"
    assert guess_profile_kind("https://www.bilibili.com/video/BV1xx411c7mD") == ""
    assert guess_profile_kind("https://example.com/nasa/") == ""


def test_work_url_normalization_and_id() -> None:
    """作品 URL 规范化 / shortcode 提取（reels 归一到 reel）。"""
    assert instagram_work_id("https://www.instagram.com/p/ABC123/") == "ABC123"
    assert instagram_work_id("https://www.instagram.com/reels/ABC123/?x=1") == "ABC123"
    assert instagram_work_id("https://www.instagram.com/nasa/") is None
    assert instagram_work_id("https://example.com/p/ABC/") is None
    assert (
        normalize_instagram_work_url("https://www.instagram.com/reels/ABC123/?hl=en")
        == "https://www.instagram.com/reel/ABC123/"
    )
    assert is_instagram_work_url("https://www.instagram.com/tv/ABC/") is True


def test_profile_username_and_invalid_urls() -> None:
    assert instagram_profile_username("https://www.instagram.com/nasa/?hl=zh-cn") == "nasa"
    with pytest.raises(InstagramScanError) as work_err:
        normalize_instagram_profile_url("https://www.instagram.com/p/ABC123/")
    assert "作品" in str(work_err.value)
    with pytest.raises(InstagramScanError) as host_err:
        normalize_instagram_profile_url("https://example.com/nasa/")
    assert "Instagram" in str(host_err.value)
    with pytest.raises(InstagramScanError):
        normalize_instagram_profile_url("https://www.instagram.com/")


# ---------------------------------------------------------------------------
# 2) 扫描器：假消息流解析
# ---------------------------------------------------------------------------


def test_scan_parses_entries_ids_and_urls() -> None:
    """3 个作品（第一个 2 图、第二个 1 视频）→ 3 条，id / URL / 计数都对。"""
    messages = [
        msg("https://cdn/1.jpg", "AAA", description="第一行\n第二行"),
        msg("https://cdn/2.jpg", "AAA", description="第一行\n第二行"),
        msg("https://cdn/3.jpg", "BBB"),
        msg("https://cdn/4.mp4", "CCC", video_url="https://cdn/4.mp4", extension="mp4"),
    ]
    entries = scanner(messages).scan("https://www.instagram.com/nasa/")
    assert len(entries) == 3
    assert [entry.extra["id"] for entry in entries] == ["AAA", "BBB", "CCC"]
    assert entries[0].url == "https://www.instagram.com/p/AAA/"
    assert entries[0].title == "第一行"
    assert entries[0].uploader == "nasa"
    assert entries[0].extra["image_count"] == 2
    assert entries[0].extra["media_type"] == "image"
    assert entries[1].extra["image_count"] == 1
    assert entries[2].extra["media_type"] == "video"
    assert entries[2].url == "https://www.instagram.com/p/CCC/"
    # 日期格式必须是 apply_since/apply_order 认的 %Y-%m-%d
    assert entries[0].extra["upload_date"] == ""
    assert all(isinstance(entry, MediaEntry) for entry in entries)


def test_scan_carousel_and_dates() -> None:
    entries = scanner(make_messages(2, images=2)).scan("https://www.instagram.com/nasa/")
    assert len(entries) == 2  # 多图作品合并成一条
    assert [entry.extra["image_count"] for entry in entries] == [2, 2]
    # 默认 newest：第二条作品（01-02）排在前
    assert [entry.extra["upload_date"] for entry in entries] == ["2024-01-02", "2024-01-01"]


def test_scan_limit_stops_iterating_early() -> None:
    """limit 必须**边扫边停**，不能抓完整个主页再截断。"""
    consumed: list[str] = []

    def provider(_url: str):
        for index in range(50):
            code = f"CODE{index}"
            consumed.append(code)
            yield msg(f"https://cdn/{code}.jpg", code)

    entries = scanner(provider=provider).scan("https://www.instagram.com/nasa/", limit=2)
    assert len(entries) == 2
    assert consumed == ["CODE0", "CODE1", "CODE2"]  # 第 3 条只为"提交第 2 条"被读一次


def test_scan_order_and_since_filter() -> None:
    messages = make_messages(3)
    newest = scanner(messages).scan("https://www.instagram.com/nasa/", order=ORDER_NEWEST)
    oldest = scanner(messages).scan("https://www.instagram.com/nasa/", order=ORDER_OLDEST)
    assert [entry.extra["id"] for entry in newest] == ["CODE2", "CODE1", "CODE0"]
    assert [entry.extra["id"] for entry in oldest] == ["CODE0", "CODE1", "CODE2"]
    filtered = scanner(messages).scan("https://www.instagram.com/nasa/", since="2024-01-02")
    assert [entry.extra["id"] for entry in filtered] == ["CODE2", "CODE1"]


def test_scan_dedupes_same_shortcode() -> None:
    """同一 shortcode 的重复消息只出一条（gallery-dl 分段返回会重复）。"""
    messages = [
        msg("https://cdn/1.jpg", "AAA"),
        msg("https://cdn/1.jpg", "AAA", date=datetime(2024, 1, 1)),
    ]
    entries = scanner(messages).scan("https://www.instagram.com/nasa/")
    assert len(entries) == 1


# ---------------------------------------------------------------------------
# 3) 错误映射（登录 / 限流 / 网络 / 组件）
# ---------------------------------------------------------------------------


def test_login_required_error_is_chinese() -> None:
    def provider(_url: str):
        raise RuntimeError("HTTP redirect to login page (https://www.instagram.com/accounts/login/)")

    with pytest.raises(ScanError) as err:
        scanner(provider=provider).scan("https://www.instagram.com/nasa/")
    text = str(err.value)
    assert "登录" in text and "cookies.txt" in text
    assert "redirect to login" not in text  # 不许把英文原文丢给用户


def test_rate_limit_error_is_chinese() -> None:
    def provider(_url: str):
        raise RuntimeError("429 Too Many Requests - rate limit hit")

    with pytest.raises(ScanError) as err:
        scanner(provider=provider).scan("https://www.instagram.com/nasa/")
    assert "限流" in str(err.value) or "频繁" in str(err.value)


def test_network_error_is_chinese() -> None:
    def provider(_url: str):
        raise RuntimeError("HTTPSConnectionPool: Read timed out. (timeout=60)")

    with pytest.raises(ScanError) as err:
        scanner(provider=provider).scan("https://www.instagram.com/nasa/")
    text = str(err.value)
    assert "超时" in text or "网络" in text


def test_friendly_instagram_error_prioritizes_login_over_network() -> None:
    """登录态失效常伴随连接层错误，登录文案必须优先（否则用户只去查网络）。"""
    text = friendly_instagram_error("login page redirect (connection reset)")
    assert "登录" in text


def test_gallery_dl_unavailable_gives_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """未安装 / 版本过低 → 明确中文报错，不许崩。"""
    monkeypatch.setattr(scanner_mod, "gallery_dl_version", lambda: None)
    usable, detail = gallery_dl_status()
    assert usable is False
    assert "gallery-dl" in detail
    with pytest.raises(InstagramScanError) as err:
        scanner_mod._require_gallery_dl()
    assert "gallery-dl" in str(err.value) and "1.30" in str(err.value)

    monkeypatch.setattr(scanner_mod, "gallery_dl_version", lambda: (1, 20, 0))
    usable, detail = gallery_dl_status()
    assert usable is False and "版本过低" in detail
    with pytest.raises(InstagramScanError) as old_err:
        scanner_mod._require_gallery_dl()
    assert "1.30" in str(old_err.value)


def test_gallery_dl_installed_version_is_at_least_min() -> None:
    """本机 venv 必须满足 >=1.30（依赖没装上时这条立刻红）。"""
    version = gallery_dl_version()
    assert version is not None, "venv 里没装 gallery-dl"
    assert version >= (1, 30)


# ---------------------------------------------------------------------------
# 4) 反向验证：不许静默降级为匿名
# ---------------------------------------------------------------------------


def test_anonymous_empty_result_raises_instead_of_empty_list() -> None:
    """★ 反向验证：把"匿名 → 返回空列表"的降级逻辑放回去，这条必须变红。

    Instagram 匿名访问会被重定向到登录页，gallery-dl 可能安静地返回 0 条；
    若扫描器此时 ``return []``，用户看到的是"这个博主没有作品"——最坑的行为。
    """
    with pytest.raises(InstagramScanError) as err:
        scanner([]).scan("https://www.instagram.com/nasa/")  # 没配 cookie + 空结果
    text = str(err.value)
    assert "登录" in text
    assert "cookies.txt" in text


def test_empty_profile_with_cookie_returns_empty_list(tmp_path: Path) -> None:
    """配了登录态 + 真的没有作品 → 空列表是正常结果（与上一条构成对照）。"""
    cookie = cookie_file_at(tmp_path)
    entries = scanner([], cookie_file=str(cookie)).scan("https://www.instagram.com/nasa/")
    assert entries == []


def test_configured_but_missing_cookie_file_errors(tmp_path: Path) -> None:
    """设置了路径但文件不存在：立刻报错，不要走到网络。"""
    missing = tmp_path / "nope.txt"
    with pytest.raises(InstagramScanError) as err:
        scanner([], cookie_file=str(missing)).scan("https://www.instagram.com/nasa/")
    assert "不存在" in str(err.value)


def test_configured_cookie_file_without_sessionid_errors(tmp_path: Path) -> None:
    path = tmp_path / "others.txt"
    path.write_text(".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tabc\n", encoding="utf-8")
    with pytest.raises(InstagramScanError) as err:
        scanner([], cookie_file=str(path)).scan("https://www.instagram.com/nasa/")
    assert "sessionid" in str(err.value)


# ---------------------------------------------------------------------------
# 5) 登录态导入（cookies.txt）
# ---------------------------------------------------------------------------


def test_import_cookies_accepts_httponly_sessionid(tmp_path: Path) -> None:
    """浏览器导出的 sessionid 常带 ``#HttpOnly_`` 前缀，导入后必须认。"""
    source = tmp_path / "exported.txt"
    source.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc123\n",
        encoding="utf-8",
    )
    target = tmp_path / "cookies" / "instagram-cookies.txt"
    result = import_instagram_cookies(source, target)
    assert result == target
    assert target.is_file()
    assert cookie_file_has_instagram_login(target) is True


@pytest.mark.parametrize(
    ("content", "keyword"),
    [
        ("this is not a cookie file\n", "Netscape"),
        (".instagram.com\tTRUE\t/\tTRUE\t0\tds_user_id\t42\n", "sessionid"),
    ],
)
def test_import_cookies_rejects_bad_files(tmp_path: Path, content: str, keyword: str) -> None:
    source = tmp_path / "bad.txt"
    source.write_text(content, encoding="utf-8")
    target = tmp_path / "cookies" / "instagram-cookies.txt"
    with pytest.raises(InstagramScanError) as err:
        import_instagram_cookies(source, target)
    assert keyword in str(err.value)
    assert not target.exists()  # 校验不过不许写出半个文件


def test_default_cookie_file_path_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = default_instagram_cookie_file()
    assert path.name == "instagram-cookies.txt"
    assert path.parent.name == "cookies"


# ---------------------------------------------------------------------------
# 6) 纯函数：聚合器 + 停止事件
# ---------------------------------------------------------------------------


def test_aggregate_honours_stop_event() -> None:
    """停止事件置位后不再消费消息流（最多读一条用于进入循环）。"""
    stop = threading.Event()
    stop.set()
    consumed: list[int] = []

    def messages():
        for index in range(5):
            consumed.append(index)
            yield msg(f"https://cdn/{index}.jpg", f"CODE{index}")

    items = aggregate_post_messages(messages(), stop_event=stop)
    assert items == []
    assert len(consumed) <= 1
