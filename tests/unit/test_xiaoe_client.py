"""小鹅通 HTTP 契约层：6 个端点 / 3 种 Body 编码 / 错误归一 / DRM 前置拦截。

全部用 ``_FakeSession`` 驱动：不发任何真实请求（真实接口需账号，一律 BLOCKED）。
"""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs

import pytest

from app.services.downloader.xiaoe_service import (
    ENDPOINTS,
    XiaoeClient,
    XiaoeError,
    XiaoeErrorCode,
    XiaoeLesson,
    parse_course_url,
)

pytestmark = pytest.mark.unit

HOST = "https://xet.example.cn"
APP_ID = "app_test"
COURSE_ID = "course_abc"
COURSE_URL = f"{HOST}/p/course/ecourse/{COURSE_ID}?app_id={APP_ID}&sub_course_list_mode=0"
COOKIE = "ko_token=SECRET-TOKEN; colla_login=1"

PATH = {name: spec.path for name, spec in ENDPOINTS.items()}


class _FakeResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


class _FakeSession:
    """按 URL 后缀匹配响应；记录每个请求的 body / headers。"""

    def __init__(self, mapping: dict[str, object]) -> None:
        self.mapping = mapping
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> _FakeResponse:  # noqa: ANN401
        self.calls.append({"url": url, **kwargs})
        for suffix, value in self.mapping.items():
            if url.endswith(suffix):
                if isinstance(value, Exception):
                    raise value
                if isinstance(value, _FakeResponse):
                    return value
                return _FakeResponse(value)
        raise AssertionError(f"未预期的接口调用：{url}")

    def urls(self) -> list[str]:
        return [str(call["url"]).replace(HOST, "") for call in self.calls]

    def body_of(self, suffix: str) -> dict[str, str]:
        for call in self.calls:
            if str(call["url"]).endswith(suffix):
                raw = call["data"]
                assert isinstance(raw, (bytes, bytearray))
                return {
                    key: values[0]
                    for key, values in parse_qs(raw.decode(), keep_blank_values=True).items()
                }
        raise AssertionError(f"没有调用 {suffix}")


def _client(session: _FakeSession, *, min_interval: float = 0.4, cookie: str = COOKIE) -> XiaoeClient:
    return XiaoeClient(
        parse_course_url(COURSE_URL),
        cookie,
        min_interval=min_interval,
        session=session,
        sleep=lambda seconds: None,
    )


def _lesson(**kwargs: object) -> XiaoeLesson:  # noqa: ANN401
    data = {
        "chapter_index": 1,
        "chapter_title": "第一章",
        "lesson_index": 1,
        "title": "第1讲",
        "resource_id": "v_1",
        "resource_type": 3,
    }
    data.update(kwargs)
    return XiaoeLesson(**data)  # type: ignore[arg-type]


COURSE_DETAIL_OK = {
    "code": 0,
    "data": {"course_Info": {"title": "测试课程", "is_permission": 1}},
}


# ---------------------------------------------------------------------------
# E1 / E2 / E3：form 编码（bizData[k] 展开）
# ---------------------------------------------------------------------------
def test_course_detail_uses_form_encoding() -> None:
    session = _FakeSession({PATH["course_detail"]: COURSE_DETAIL_OK})
    assert _client(session).fetch_course(COURSE_ID) == ("测试课程", 1)

    call = session.calls[0]
    headers = call["headers"]
    assert headers["Content-Type"].startswith("application/x-www-form-urlencoded")
    assert headers["Origin"] == HOST
    # 接口用课程页做 Referer（不是 host 根）
    assert headers["Referer"] == COURSE_URL
    assert headers["Cookie"] == COOKIE
    body = session.body_of(PATH["course_detail"])
    assert body == {"bizData[app_id]": APP_ID, "bizData[course_id]": COURSE_ID}


def test_course_detail_without_permission_field() -> None:
    session = _FakeSession(
        {PATH["course_detail"]: {"code": 0, "data": {"course_Info": {"title": "X"}}}}
    )
    _title, permission = _client(session).fetch_course(COURSE_ID)
    assert permission == -1   # 字段缺失 = 不是 1 = 无权限


def test_course_detail_empty_data_is_auth_expired() -> None:
    session = _FakeSession({PATH["course_detail"]: {"code": 0, "data": {}}})
    with pytest.raises(XiaoeError) as info:
        _client(session).fetch_course(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.AUTH_EXPIRED


def test_version_id() -> None:
    session = _FakeSession({PATH["version_id"]: {"code": 0, "data": {"resource_id": "ver_9"}}})
    assert _client(session).resolve_version_id(COURSE_ID) == "ver_9"


def test_version_id_empty_is_auth_expired() -> None:
    session = _FakeSession({PATH["version_id"]: {"code": 0, "data": {"resource_id": ""}}})
    with pytest.raises(XiaoeError) as info:
        _client(session).resolve_version_id(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.AUTH_EXPIRED
    assert "登录状态已失效" in str(info.value)


def test_catalog_request_parameters() -> None:
    chapters = [{"chapter_title": "第一章", "resource_id": "chap_1"}]
    session = _FakeSession({PATH["catalog"]: {"code": 0, "data": {"list": chapters}}})
    client = _client(session)
    assert client.fetch_chapters(COURSE_ID, "ver_9") == chapters
    body = session.body_of(PATH["catalog"])
    assert body["bizData[p_id]"] == "0"
    assert body["bizData[resource_id]"] == "ver_9"
    assert body["bizData[page_size]"] == "200"
    assert body["bizData[order]"] == "asc"
    assert body["bizData[page]"] == "1"
    assert body["bizData[sub_course_id]"] == ""
    assert body["bizData[is_display_auth_sections]"] == "0"

    assert client.fetch_lessons(COURSE_ID, "ver_9", "chap_1") == chapters
    # 第二次目录调用必须带章 ID（p_id 从 "0" 变成章 ID）
    second = parse_qs(bytes(session.calls[-1]["data"]).decode())
    assert second["bizData[p_id]"] == ["chap_1"]


# ---------------------------------------------------------------------------
# E4 + E5：视频
# ---------------------------------------------------------------------------
def test_play_url_is_raw_json_and_play_sign_is_list() -> None:
    video = {
        "code": 0,
        "data": {
            "user_id": "u_1",
            "video_info": {"play_sign": "SIGN123", "is_drm": 0},
        },
    }
    play = {
        "code": 0,
        "data": {
            "SIGN123": {
                "default_play": "720p_hls",
                "play_list": {"720p_hls": {"play_url": "https://cdn/main.m3u8?sig=1"}},
            }
        },
    }
    session = _FakeSession({PATH["video_detail"]: video, PATH["play_url"]: play})
    media = _client(session).resolve_video(_lesson())
    assert media.url == "https://cdn/main.m3u8?sig=1"
    assert media.quality == "720p_hls"
    assert media.is_drm == 0

    play_call = session.calls[-1]
    payload = json.loads(bytes(play_call["data"]).decode())
    assert "bizData" not in payload                       # 裸 JSON，不包 bizData
    assert payload["play_sign"] == ["SIGN123"]            # 数组
    assert payload["play_line"] == "A"
    assert payload["opr_sys"] == "Win32"
    assert payload["org_app_id"] == APP_ID
    assert payload["user_id"] == "u_1"


def test_quality_prefers_default_play() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S", "is_drm": 0}}}
    play = {
        "code": 0,
        "data": {
            "S": {
                "default_play": "480p_mp4",
                "play_list": {
                    "720p_hls": {"play_url": "https://cdn/a.m3u8"},
                    "480p_mp4": {"play_url": "https://cdn/a.mp4"},
                },
            }
        },
    }
    media = _client(_FakeSession({PATH["video_detail"]: video, PATH["play_url"]: play})).resolve_video(_lesson())
    assert media.url == "https://cdn/a.mp4"
    assert media.quality == "480p_mp4"


def test_quality_falls_back_to_hls_without_default() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S", "is_drm": 0}}}
    play = {
        "code": 0,
        "data": {
            "S": {
                "play_list": {
                    "480p_mp4": {"play_url": "https://cdn/a.mp4"},
                    "720p_hls": {"play_url": "https://cdn/b.m3u8"},
                }
            }
        },
    }
    media = _client(_FakeSession({PATH["video_detail"]: video, PATH["play_url"]: play})).resolve_video(_lesson())
    assert media.url == "https://cdn/b.m3u8"


def test_quality_falls_back_to_any_tier() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S", "is_drm": 0}}}
    play = {"code": 0, "data": {"S": {"play_list": {"mp3": {"play_url": "https://cdn/a.mp3"}}}}}
    media = _client(_FakeSession({PATH["video_detail"]: video, PATH["play_url"]: play})).resolve_video(_lesson())
    assert media.url == "https://cdn/a.mp3"


def test_missing_play_sign_reports_signature() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {}}}
    session = _FakeSession({PATH["video_detail"]: video})
    with pytest.raises(XiaoeError) as info:
        _client(session).resolve_video(_lesson())
    assert info.value.code is XiaoeErrorCode.PARSE
    assert "播放签名" in str(info.value)
    assert session.urls() == [PATH["video_detail"]]     # 没有继续请求播放地址


# ---------------------------------------------------------------------------
# A8 DRM 前置拦截（合规 P2）
# ---------------------------------------------------------------------------
def test_drm_blocks_before_play_url_request() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S", "is_drm": 1}}}
    session = _FakeSession({PATH["video_detail"]: video})
    client = _client(session)
    with pytest.raises(XiaoeError) as info:
        client.resolve_video(_lesson())
    assert info.value.code is XiaoeErrorCode.DRM_BLOCKED
    # 断言：被拦截时**没有**发出任何播放地址（下载）请求
    assert client.play_url_requests == 0
    assert session.urls() == [PATH["video_detail"]]


def test_drm_field_missing_is_fail_closed() -> None:
    """is_drm 字段缺失 = 不可判定 = 拦截（绝不默认放行）。"""
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S"}}}
    session = _FakeSession({PATH["video_detail"]: video})
    with pytest.raises(XiaoeError) as info:
        _client(session).resolve_video(_lesson())
    assert info.value.code is XiaoeErrorCode.DRM_BLOCKED
    assert session.urls() == [PATH["video_detail"]]


def test_allow_drm_is_config_only_escape_hatch() -> None:
    video = {"code": 0, "data": {"user_id": "u", "video_info": {"play_sign": "S", "is_drm": 1}}}
    play = {"code": 0, "data": {"S": {"play_list": {"720p_hls": {"play_url": "https://cdn/a.m3u8"}}}}}
    session = _FakeSession({PATH["video_detail"]: video, PATH["play_url"]: play})
    media = _client(session).resolve_video(_lesson(), allow_drm=True)
    assert media.url == "https://cdn/a.m3u8"
    assert media.is_drm == 1


# ---------------------------------------------------------------------------
# E6：文档（bizData JSON）
# ---------------------------------------------------------------------------
def test_document_uses_bizdata_json() -> None:
    payload = {
        "code": 0,
        "data": {"file_url": "https://cdn/file.pdf", "file_name": "讲义.pdf", "is_download": 1},
    }
    session = _FakeSession({PATH["document"]: payload})
    url, name = _client(session).resolve_document(_lesson(resource_type=51))
    assert (url, name) == ("https://cdn/file.pdf", "讲义.pdf")

    call = session.calls[0]
    assert call["headers"]["Content-Type"] == "application/json"
    body = json.loads(bytes(call["data"]).decode())
    assert body == {"bizData": {"resource_id": "v_1", "product_id": ""}}


def test_document_without_url_reports_missing_address() -> None:
    session = _FakeSession({PATH["document"]: {"code": 0, "data": {"file_url": ""}}})
    with pytest.raises(XiaoeError) as info:
        _client(session).resolve_document(_lesson(resource_type=51))
    assert "没有拿到文件地址" in str(info.value)


# ---------------------------------------------------------------------------
# 错误归一
# ---------------------------------------------------------------------------
def test_http_error_becomes_network_error() -> None:
    session = _FakeSession({PATH["course_detail"]: _FakeResponse("boom", status=503)})
    with pytest.raises(XiaoeError) as info:
        _client(session).fetch_course(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.NETWORK
    assert "HTTP 503" in str(info.value)


def test_non_json_body_means_auth_expired() -> None:
    """掉登录时接口返回登录页 HTML（不是 401），必须识别。"""
    session = _FakeSession({PATH["course_detail"]: _FakeResponse("<html>login</html>")})
    with pytest.raises(XiaoeError) as info:
        _client(session).fetch_course(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.AUTH_EXPIRED
    assert "非 JSON" in str(info.value)


def test_network_exception_becomes_network_error() -> None:
    session = _FakeSession({PATH["course_detail"]: RuntimeError("connection reset")})
    with pytest.raises(XiaoeError) as info:
        _client(session).fetch_course(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.NETWORK
    assert "网络异常" in str(info.value)


def test_business_code_error() -> None:
    session = _FakeSession(
        {PATH["version_id"]: {"code": 40001, "message": "参数错误", "data": {}}}
    )
    with pytest.raises(XiaoeError) as info:
        _client(session).resolve_version_id(COURSE_ID)
    assert info.value.code is XiaoeErrorCode.PARSE
    assert "code=40001" in str(info.value)
    assert "参数错误" in str(info.value)


# ---------------------------------------------------------------------------
# 限速 / 头
# ---------------------------------------------------------------------------
def test_api_interval_floor_is_enforced() -> None:
    client = XiaoeClient(parse_course_url(COURSE_URL), COOKIE, min_interval=0.0, session=_FakeSession({}))
    assert client._min_interval == pytest.approx(0.4)


def test_throttle_sleeps_between_requests() -> None:
    sleeps: list[float] = []
    session = _FakeSession({PATH["version_id"]: {"code": 0, "data": {"resource_id": "v"}}})
    client = XiaoeClient(
        parse_course_url(COURSE_URL), COOKIE, min_interval=0.4, session=session,
        sleep=sleeps.append,
    )
    client.resolve_version_id(COURSE_ID)
    client._last_call = time.monotonic()      # 模拟"刚刚调用过"
    client.resolve_version_id(COURSE_ID)
    assert sleeps and sleeps[-1] > 0.35


def test_cookie_header_omitted_when_empty() -> None:
    client = XiaoeClient(parse_course_url(COURSE_URL), "", min_interval=0.4, session=_FakeSession({}))
    assert "Cookie" not in client.headers("application/json")


def test_proxy_is_passed_through() -> None:
    session = _FakeSession({PATH["version_id"]: {"code": 0, "data": {"resource_id": "v"}}})
    client = XiaoeClient(
        parse_course_url(COURSE_URL), COOKIE, proxy="http://127.0.0.1:7890", session=session
    )
    client.resolve_version_id(COURSE_ID)
    assert session.calls[0]["proxies"] == {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
    }
