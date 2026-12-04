"""1.3.0 回归：源语言 == 目标语言时必须跳过，而不是"全部失败"。

背景：``translate_src`` 默认已改为 ``auto``、``translate_dst`` 默认 ``zh``，
所以**中文视频走默认设置**必然命中 zh→zh。不拦的话模型把原文吐回来，
流水线按"译文==原文"判 failed，用户看到"失败 2/3"会以为功能坏了。

这里直接构造 ``TranslationService(backend=...)``（构造函数接受后端实例），
绕开 ``create()`` 的语言包校验——本用例只关心"同语言是否被正确跳过"。
"""

from __future__ import annotations

import pytest

from app.services.player import translate_backend as tb
from app.services.player.translation_service import (
    CUE_SKIPPED,
    TranslationOptions,
    TranslationService,
    parse_srt,
)


def _srt(*lines: str) -> str:
    body = ""
    for index, line in enumerate(lines, start=1):
        body += f"{index}\n00:00:0{index},000 --> 00:00:0{index},900\n{line}\n\n"
    return body


class _CountingBackend:
    """最小可用后端；记录调用次数，译文加前缀便于断言。"""

    name = "counting"

    def __init__(self) -> None:
        self.calls = 0

    def probe(self, src: str = "zh", dst: str = "en"):
        return tb.TranslateAvailability("counting", True, "ok")

    def translate(self, texts, src: str = "zh", dst: str = "en"):
        self.calls += 1
        return ["[t] " + str(t) for t in texts]


def _service(backend: _CountingBackend, src: str, dst: str) -> TranslationService:
    return TranslationService(
        backend=backend, options=TranslationOptions(window=8), src=src, dst=dst
    )


@pytest.mark.parametrize(
    ("src", "dst", "lines"),
    [
        ("zh", "zh", ["大家好。", "今天测试。"]),
        ("en", "en", ["Hello everyone.", "Let's start."]),
        ("auto", "zh", ["大家好。", "今天测试。"]),  # auto 判成 zh，与目标相同
    ],
)
def test_same_language_is_skipped_not_failed(src, dst, lines) -> None:
    backend = _CountingBackend()
    result = _service(backend, src, dst).translate_cues(
        parse_srt(_srt(*lines)), src=src, dst=dst
    )

    assert backend.calls == 0, "同语言不应调用后端"
    assert result.stats.failed == 0, "跳过不是失败"
    assert result.stats.skipped == len(lines)
    assert all(cue.status == CUE_SKIPPED for cue in result.cues)
    assert [cue.text for cue in result.cues] == lines
    assert any("相同" in warning for warning in result.warnings)


def test_different_language_still_translates() -> None:
    """对照：语言不同时照常翻译，守卫不能把所有情况都跳过。"""
    backend = _CountingBackend()
    result = _service(backend, "ja", "zh").translate_cues(
        parse_srt(_srt("こんにちは。")), src="ja", dst="zh"
    )

    assert backend.calls >= 1
    assert result.stats.skipped == 0
    assert result.stats.translated == 1
    assert result.cues[0].text.startswith("[t] ")


def test_detected_auto_source_is_reported() -> None:
    """auto 命中同语言时也要把判定结果写进统计，便于 UI 显示"识别为：中文"。"""
    backend = _CountingBackend()
    result = _service(backend, "auto", "zh").translate_cues(
        parse_srt(_srt("大家好。")), src="auto", dst="zh"
    )
    assert result.stats.detected_src == "zh"
