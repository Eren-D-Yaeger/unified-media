"""单元测试：抖音媒体地址筛选的纯逻辑（app.adapters.douyin_grabber）。

为什么单开一个文件：把「哪条 URL 该用」的判断抽成了**无 Qt 依赖**的纯函数
（``classify_media_url`` / ``pick_media_url`` / ``extract_aweme_id`` /
``normalize_title``），这部分不依赖 WebEngine、不依赖网络，可以稳定跑绿；
真正需要浏览器的部分在 ``tests/gui/test_douyin_grabber.py``。

样例 URL 取自实测抓包（``.smoke/media_urls.json``，参数已裁短但路径结构一致）。
"""

from __future__ import annotations

import pytest

from app.adapters.douyin_grabber import (
    AUDIO_TRACK_MARKER,
    MAX_CANDIDATES,
    PLAY_API_MARKER,
    classify_media_url,
    extract_aweme_id,
    normalize_title,
    pick_media_url,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------
# 实测样张（签名/时长参数已裁，路径与域名保留原样）
# --------------------------------------------------------------------------
PLAY_URL = (
    "https://www.douyin.com/aweme/v1/play/?aid=6383&biz_sign=NRPI1lC4AlkgB1YZ_o3JxvAfESRKvePE"
    "&video_id=v0200fg10000d1abcd&ratio=1080p&line=0"
)
DIRECT_FULL_URL = (
    "https://v26-web-prime.douyinvod.com/video/tos/cn/tos-cn-ve-15/o4AQpiGsGdksBvsdefcBNsA0gDi8ALWEa1AvIr/"
    "?a=6383&ch=26&cr=3&dr=0&lr=all&cd=0%7C0%7C0%7C3&cv=1&br=3941&bt=3941&cs=0&ds=4&ft=bvTKJbQQqU-mfDfyN"
)
VIDEO_TRACK_URL = (
    "https://v11-weba.douyinvod.com/f446d4a9a30466d7f7cd2df073a9609a/6af37100/video/tos/cn/"
    "tos-cn-vd-0026/ogOiGAf7AAaeBRSq7Ley0VGCQA0usIBZcA8zAm/media-video-avc1/?a=6383&br=3941"
)
AUDIO_TRACK_URL = (
    "https://v11-weba.douyinvod.com/ded788f63376bd62c0e0b465306ef4b1/6af37100/video/tos/cn/"
    "tos-cn-ve-15/ooB1eABHdDNfGAavrk9cDAsiAr0iIA1GAggAQa/media-audio-und-mp4a/?a=6383"
)
PAGE_URL = "https://www.douyin.com/video/7703885697157041448"
STATIC_URL = "https://p3-sign.douyinpic.com/tos-cn-i-dy/cover~tplv-dy-aweme-images:q75.webp"


# --------------------------------------------------------------------------
# classify_media_url
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (PLAY_URL, "play"),
        (DIRECT_FULL_URL, "direct"),
        (VIDEO_TRACK_URL, "direct"),
        (AUDIO_TRACK_URL, ""),  # 纯音频轨：绝不作为候选
        (PAGE_URL, ""),
        (STATIC_URL, ""),
        ("", ""),
        (None, ""),
    ],
)
def test_classify_media_url(url: str | None, expected: str) -> None:
    assert classify_media_url(url) == expected


def test_classify_ignores_case() -> None:
    """抖音的请求参数大小写可能变，匹配必须大小写无关。"""
    assert classify_media_url("https://WWW.DOUYIN.COM/AWEME/V1/PLAY/?aid=6383") == "play"
    assert classify_media_url("https://x.douyinvod.com/VIDEO/TOS/cn/abc.mp4") == "direct"


def test_classify_audio_excluded_even_with_play_marker() -> None:
    """音频轨优先排除：音轨 URL 同样带 video/tos，顺序错了就会下到没画面的文件。"""
    assert AUDIO_TRACK_MARKER in AUDIO_TRACK_URL
    assert classify_media_url(AUDIO_TRACK_URL) == ""


def test_vod_without_tos_path_is_not_a_candidate() -> None:
    """只有 douyinvod 域名、不带 video/tos 的（封面/探测请求）不算媒体。"""
    assert classify_media_url("https://v11-weba.douyinvod.com/stat/probe?x=1") == ""


def test_play_marker_is_the_documented_string() -> None:
    assert PLAY_API_MARKER in PLAY_URL


# --------------------------------------------------------------------------
# pick_media_url
# --------------------------------------------------------------------------
def test_pick_prefers_play_api_over_direct() -> None:
    """一等候选（aweme/v1/play）永远优先，哪怕它是后到的。"""
    chosen = pick_media_url([DIRECT_FULL_URL, VIDEO_TRACK_URL, PLAY_URL])
    assert chosen == PLAY_URL


def test_pick_falls_back_to_direct_when_no_play() -> None:
    assert pick_media_url([DIRECT_FULL_URL, VIDEO_TRACK_URL]) == DIRECT_FULL_URL


def test_pick_prefers_full_media_over_video_track() -> None:
    """顺序反过来也要选完整媒体（视频轨没有音轨）。"""
    assert pick_media_url([VIDEO_TRACK_URL, DIRECT_FULL_URL]) == DIRECT_FULL_URL


def test_pick_uses_video_track_only_as_last_resort() -> None:
    assert pick_media_url([VIDEO_TRACK_URL]) == VIDEO_TRACK_URL


def test_pick_ignores_audio_track() -> None:
    assert pick_media_url([AUDIO_TRACK_URL]) == ""
    assert pick_media_url([AUDIO_TRACK_URL, PLAY_URL]) == PLAY_URL
    assert pick_media_url([AUDIO_TRACK_URL, DIRECT_FULL_URL]) == DIRECT_FULL_URL


def test_pick_handles_empty_input() -> None:
    assert pick_media_url([]) == ""
    assert pick_media_url(()) == ""
    assert pick_media_url(None) == ""
    assert pick_media_url([PAGE_URL, STATIC_URL]) == ""


def test_pick_returns_first_play_when_several() -> None:
    second = PLAY_URL.replace("video_id=v0200fg10000d1abcd", "video_id=v0200fg10000d1abce")
    assert pick_media_url([PLAY_URL, second]) == PLAY_URL


def test_pick_result_is_always_one_of_inputs() -> None:
    urls = [AUDIO_TRACK_URL, VIDEO_TRACK_URL, STATIC_URL, PAGE_URL, DIRECT_FULL_URL, PLAY_URL]
    assert pick_media_url(urls) in urls


def test_max_candidates_is_bounded() -> None:
    """候选池必须有上限（拦截器依赖它防止无限增长）。"""
    assert 1 <= MAX_CANDIDATES <= 500


# --------------------------------------------------------------------------
# extract_aweme_id
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.douyin.com/video/7703885697157041448", "7703885697157041448"),
        ("https://www.douyin.com/video/7703885697157041448/?previous_page=app_code_link", "7703885697157041448"),
        ("https://www.douyin.com/discover?modal_id=7558890731587980553", "7558890731587980553"),
        ("https://v.douyin.com/iAbCdEf/", ""),
        ("", ""),
        (None, ""),
        ("https://www.douyin.com/user/MS4wLjABAAAA", ""),
    ],
)
def test_extract_aweme_id(url: str | None, expected: str) -> None:
    assert extract_aweme_id(url) == expected


def test_extract_aweme_id_from_redirected_url() -> None:
    """短链 302 后的最终地址才带 id（抓取完成时用它回填）。"""
    final = "https://www.douyin.com/video/7703885697157041448?vid=7703885697157041448"
    assert extract_aweme_id(final) == "7703885697157041448"


# --------------------------------------------------------------------------
# normalize_title
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("今天吃点啥 - 抖音", "今天吃点啥"),
        ("今天吃点啥-抖音", "今天吃点啥"),
        ("今天吃点啥 — 抖音", "今天吃点啥"),
        ("今天吃点啥 | 抖音", "今天吃点啥"),
        ("今天吃点啥 - 抖音 ", "今天吃点啥"),
        ("抖音", "抖音"),  # 只有「抖音」两字时不能整条被吃掉
        ("", ""),
        (None, ""),
        ("标题里有 抖音 但不在结尾", "标题里有 抖音 但不在结尾"),
    ],
)
def test_normalize_title(raw: str | None, expected: str) -> None:
    assert normalize_title(raw) == expected


def test_normalize_title_does_not_strip_inner_marker() -> None:
    assert normalize_title("在抖音看视频 - 抖音") == "在抖音看视频"
