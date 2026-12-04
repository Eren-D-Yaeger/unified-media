"""在线 API 翻译后端（``ApiTranslateBackend``）单测。

**全程离线**：只替换 ``translate_backend._urlopen``（模块内唯一的出网点），
不发任何真实请求，也不用真实 API Key（假 Key 统一 ``sk-test-0000``）。

覆盖的契约（与 Argos / opus 完全一致）：

* 返回列表长度与入参一致、``translate([]) == []``；
* **单条失败保留原文**（不抛异常，交给流水线判 ``failed``）；
* ``@S<n>@`` 行标识与 ``@G<k>@`` 术语占位符原样保留，缺失/重复/乱序即整条回退原文。
"""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import pytest

from app.services.player import translate_backend as tb
from app.services.player import translation_service as ts
from app.services.player.translate_backend import (
    BACKEND_API,
    BACKEND_WHISPER,
    ApiTranslateBackend,
    clean_api_output,
    resolve_backend,
    select_backend,
)

FAKE_KEY = "sk-test-0000"
BASE_URL = "http://127.0.0.1:3065/v1"
MODEL = "deepseek-v4.1-flash"


# ---------------------------------------------------------------------------
# 假 HTTP（不联网）
# ---------------------------------------------------------------------------
class _FakeResponse:
    """``urllib`` 响应的最小替身：只实现上下文管理 + ``read()``。"""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _completion_payload(content: str) -> bytes:
    """``/chat/completions`` 的正常响应体。"""
    return json.dumps(
        {
            "id": "chatcmpl-test",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: str | None = None,
    payload: bytes | None = None,
    error: BaseException | None = None,
) -> list[object]:
    """把 ``tb._urlopen`` 换成本地假响应；返回记录到的请求列表。"""
    seen: list[object] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _FakeResponse:
        seen.append(request)
        if error is not None:
            raise error
        body = payload if payload is not None else _completion_payload(content or "")
        return _FakeResponse(body)

    monkeypatch.setattr(tb, "_urlopen", fake_urlopen)
    return seen


def _http_error(code: int, detail: bytes = b'{"error":"invalid_api_key"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        f"{BASE_URL}/chat/completions", code, "error", None, io.BytesIO(detail)  # type: ignore[arg-type]
    )


def _install_routed(
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: str,
    models: tuple[str, ...] = (MODEL,),
) -> list[object]:
    """按 URL 分流：``/models`` 回模型清单，其余回 chat 响应（仍不联网）。"""
    seen: list[object] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _FakeResponse:
        seen.append(request)
        url = str(getattr(request, "full_url", ""))
        if url.endswith("/models"):
            return _FakeResponse(
                json.dumps({"data": [{"id": item} for item in models]}).encode("utf-8")
            )
        return _FakeResponse(_completion_payload(content))

    monkeypatch.setattr(tb, "_urlopen", fake_urlopen)
    return seen


def _backend(**kwargs: Any) -> ApiTranslateBackend:
    return ApiTranslateBackend(
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        model=MODEL,
        timeout_s=5.0,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 200 正常路径
# ---------------------------------------------------------------------------
def test_translate_keeps_markers_and_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    """标识顺序不变、``@G0@`` 术语占位符原样保留。"""
    source = "@S1@ 你好\n@S2@ 欢迎回来\n@S3@ @G0@ 订阅吧"
    translated = "@S1@ Hello\n@S2@ Welcome back\n@S3@ @G0@ please subscribe"
    _install(monkeypatch, content=translated)

    result = _backend().translate([source])

    assert result == [translated]
    # 顺序与占位符都必须原样
    assert [m for m in ("@S1@", "@S2@", "@S3@") if m in result[0]] == ["@S1@", "@S2@", "@S3@"]
    assert result[0].index("@S1@") < result[0].index("@S2@") < result[0].index("@S3@")
    assert "@G0@" in result[0]


def test_translate_returns_one_item_per_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """契约：返回长度与入参一致（窗口多行文本 = 一条）。"""
    _install(monkeypatch, content="@S1@ Hello")
    result = _backend().translate(["@S1@ 你好", "@S1@ 世界"])
    assert len(result) == 2


def test_translate_empty_input_returns_empty_without_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install(monkeypatch, content="@S1@ Hello")
    assert _backend().translate([]) == []
    assert seen == []  # 不该发请求


def test_translate_keeps_blank_item_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install(monkeypatch, content="@S1@ Hello")
    assert _backend().translate(["   "]) == ["   "]
    assert seen == []


# ---------------------------------------------------------------------------
# 模型"不听话"的清洗（前缀 / 代码块）
# ---------------------------------------------------------------------------
def test_model_added_translation_prefix_is_cleaned(monkeypatch: pytest.MonkeyPatch) -> None:
    """实测模型会自作主张加「译文：」，必须逐行剥掉。"""
    _install(monkeypatch, content="译文：@S1@ Hello\n译文：@S2@ World")

    result = _backend().translate(["@S1@ 你好\n@S2@ 世界"])

    assert result == ["@S1@ Hello\n@S2@ World"]
    assert "译文：" not in result[0]


def test_code_fence_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, content="```text\n@S1@ Hello\n@S2@ World\n```")

    result = _backend().translate(["@S1@ 你好\n@S2@ 世界"])

    assert result == ["@S1@ Hello\n@S2@ World"]
    assert "```" not in result[0]


def test_clean_api_output_does_not_touch_markers() -> None:
    """清洗只去外壳，**绝不动** ``@S<n>@``。"""
    assert clean_api_output("@S7@ Hello") == "@S7@ Hello"


# ---------------------------------------------------------------------------
# 标识缺失 / 重复 / 乱序 → 该条回退原文（不抛异常）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("returned", "why"),
    [
        ("@S1@ Hello", "缺 @S2@"),
        ("@S1@ Hello\n@S1@ World", "重复 @S1@"),
        ("@S2@ World\n@S1@ Hello", "顺序颠倒"),
        ("@S1@ Hello\n@S2@ World\n@S3@ Extra", "多出标识"),
    ],
)
def test_bad_markers_fall_back_to_source(
    monkeypatch: pytest.MonkeyPatch, returned: str, why: str
) -> None:
    """标识不一致 → 返回原文（流水线据此判 failed 并退化逐条），**绝不抛异常**。"""
    source = "@S1@ 你好\n@S2@ 世界"
    _install(monkeypatch, content=returned)

    result = _backend().translate([source])

    assert result == [source], why


# ---------------------------------------------------------------------------
# HTTP / 网络 / 响应结构异常 → 保留原文
# ---------------------------------------------------------------------------
def test_401_keeps_source_and_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, error=_http_error(401))
    backend = _backend()

    assert backend.translate(["@S1@ 你好"]) == ["@S1@ 你好"]
    assert backend.last_stats.get("ok") is False


def test_429_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, error=_http_error(429, b'{"error":"rate limited"}'))
    assert _backend().translate(["你好"]) == ["你好"]


def test_timeout_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """超时走 ``_describe_network_error``，同样只回原文。"""
    _install(monkeypatch, error=TimeoutError("timed out"))
    backend = _backend()

    assert backend.translate(["@S1@ 你好"]) == ["@S1@ 你好"]
    assert "超时" in str(backend.last_stats.get("error", ""))


def test_non_json_response_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """被代理/登录页拦截时返回 HTML —— 不能崩，只能回原文。"""
    _install(monkeypatch, payload=b"<html><body>login required</body></html>")
    backend = _backend()

    assert backend.translate(["@S1@ 你好"]) == ["@S1@ 你好"]
    assert "JSON" in str(backend.last_stats.get("error", ""))


def test_missing_choices_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, payload=json.dumps({"id": "x", "object": "chat.completion"}).encode())
    backend = _backend()

    assert backend.translate(["@S1@ 你好"]) == ["@S1@ 你好"]
    assert "choices" in str(backend.last_stats.get("error", ""))


def test_empty_content_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, content="")
    assert _backend().translate(["@S1@ 你好"]) == ["@S1@ 你好"]


def test_connection_refused_keeps_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, error=ConnectionRefusedError("Connection refused"))
    backend = _backend()

    assert backend.translate(["你好"]) == ["你好"]
    assert "连接" in str(backend.last_stats.get("error", ""))


# ---------------------------------------------------------------------------
# probe()
# ---------------------------------------------------------------------------
def test_probe_401_reports_invalid_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, error=_http_error(401))

    availability = _backend().probe()

    assert availability.available is False
    assert "Key" in availability.reason


def test_probe_missing_key_is_reported_without_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install(monkeypatch, payload=b'{"data":[]}')
    availability = ApiTranslateBackend(api_key="", base_url=BASE_URL, model=MODEL).probe()

    assert availability.available is False
    assert "Key" in availability.reason
    assert seen == []


def test_probe_unknown_model_names_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"}]}')

    availability = ApiTranslateBackend(
        api_key=FAKE_KEY, base_url=BASE_URL, model="no-such-model"
    ).probe()

    assert availability.available is False
    assert "no-such-model" in availability.reason
    assert "deepseek-v4.1-flash" in availability.reason  # 顺带列出可用模型


def test_probe_success_lists_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"},{"id":"hy4"}]}')

    availability = _backend().probe()

    assert availability.available is True
    assert MODEL in availability.reason


def test_key_is_masked_in_describe() -> None:
    """Key 不出现在 describe/repr 里（日志安全）。"""
    backend = _backend()
    described = str(backend.describe())
    assert FAKE_KEY not in described
    assert FAKE_KEY not in repr(backend.settings)


# ---------------------------------------------------------------------------
# 接进选择链（默认不外发字幕）
# ---------------------------------------------------------------------------
def test_select_backend_api_returns_api(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"}]}')

    selection = select_backend(
        {"translate_backend": "api", "api_key": FAKE_KEY, "api_base_url": BASE_URL}
    )

    assert selection.backend == BACKEND_API
    assert selection.availability.available is True


def test_select_backend_api_without_key_is_unavailable_but_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式选了 API 却不可用 → **不偷偷换成本地**（否则用户以为在联网翻）。"""
    seen = _install(monkeypatch, payload=b'{"data":[]}')

    selection = select_backend({"translate_backend": "api"})

    assert selection.backend == BACKEND_API
    assert selection.availability.available is False
    assert "Key" in selection.availability.reason
    assert seen == []


def test_auto_never_picks_api_by_default(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``api_in_auto`` 默认 False：本地全不可用也**不**自动上云。"""
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"}]}')

    selection = resolve_backend(
        "auto", models_root=tmp_path, config={"api_key": FAKE_KEY, "api_base_url": BASE_URL}
    )

    assert selection.backend == BACKEND_WHISPER
    assert any("api_in_auto=False" in note for note in selection.notes)


def test_auto_picks_api_when_explicitly_enabled(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式打开 ``api_in_auto`` 后才允许 auto 兜底到在线 API。"""
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"}]}')

    selection = resolve_backend(
        "auto",
        models_root=tmp_path,
        config={"api_key": FAKE_KEY, "api_base_url": BASE_URL, "api_in_auto": True},
    )

    assert selection.backend == BACKEND_API


# ---------------------------------------------------------------------------
# 接进 TranslationService.create()
# ---------------------------------------------------------------------------
def _api_config() -> dict[str, Any]:
    return {
        "translate_backend": "api",
        "api_key": FAKE_KEY,
        "api_base_url": BASE_URL,
        "api_model": MODEL,
    }


def test_translation_service_create_builds_api_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """api 路径在**主进程**直接跑，不需要子进程。"""
    _install(monkeypatch, payload=b'{"data":[{"id":"deepseek-v4.1-flash"}]}')

    service = ts.TranslationService.create(config=_api_config())

    assert service.backend_name == BACKEND_API
    assert isinstance(service.backend, ApiTranslateBackend)


def test_translation_service_create_reports_invalid_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Key 不对时一次说清，而不是跑完整份字幕再报"每条都失败"。"""
    _install(monkeypatch, error=_http_error(401))

    with pytest.raises(ts.TranslateUnavailable) as excinfo:
        ts.TranslationService.create(config=_api_config())

    message = str(excinfo.value)
    assert "Key" in message
    assert "401" in message


def test_translation_service_pipeline_translates_through_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端：流水线（窗口/标识/写回）走 API 后端也能出译文。"""
    _install_routed(monkeypatch, content="@S1@ Hello there")
    service = ts.TranslationService.create(config=_api_config())

    cue = ts.SubtitleCue(index=1, start_ms=0, end_ms=1000, text="你好")
    result = service.translate_cues([cue])

    assert result.translated_cues()[0].text == "Hello there"
    assert not result.failed_cues

