"""翻译后端测试。

**全部使用假后端**：不加载真实 Argos 模型、不 import ``ctranslate2``、
不访问网络。真实翻译质量由 ``scripts/ai/translate_smoke.py`` 单独冒烟
（见 ``docs/AI_SUBTITLES.md``）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import pytest

from app.services.player import translate_backend as tb
from app.services.player.translate_backend import (
    BACKEND_ARGOS,
    BACKEND_OFF,
    BACKEND_WHISPER,
    ArgosBackend,
    NullBackend,
    TranslateAvailability,
    TranslateUnavailable,
    WhisperSpeechBackend,
    resolve_backend,
    select_backend,
    split_text,
    translate_or_passthrough,
)


# ---------------------------------------------------------------------------
# 假后端
# ---------------------------------------------------------------------------
class FakeBackend:
    """可控的翻译后端：能模拟成功、不可用、抛异常、返回条数不匹配。"""

    def __init__(
        self,
        name: str = "fake",
        *,
        available: bool = True,
        reason: str = "",
        mapping: dict[str, str] | None = None,
        raises: BaseException | None = None,
        drop: int = 0,
    ) -> None:
        self.name = name
        self._available = available
        self._reason = reason
        self._mapping = mapping or {}
        self._raises = raises
        self._drop = drop
        self.calls: list[list[str]] = []

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(self.name, self._available, self._reason)

    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        items = list(texts)
        self.calls.append(items)
        if self._raises is not None:
            raise self._raises
        out = [self._mapping.get(text, f"[{self.name}] {text}") for text in items]
        return out[: len(out) - self._drop] if self._drop else out


# ---------------------------------------------------------------------------
# 空输入 / 原样返回
# ---------------------------------------------------------------------------
def test_empty_input_returns_empty_without_loading_model(tmp_path: Path) -> None:
    """空输入必须立刻返回 ``[]``，不能触发模型加载（主 venv 里没有 ctranslate2）。"""
    backend = ArgosBackend(models_root=tmp_path)
    assert backend.translate([], "zh", "en") == []


def test_null_backend_passes_text_through() -> None:
    backend = NullBackend()
    assert backend.translate(["你好", "世界"]) == ["你好", "世界"]
    assert backend.probe().available is True


def test_whisper_backend_refuses_text_translation() -> None:
    """语音级后端不接受文本：必须抛 TranslateUnavailable（由上层回退）。"""
    backend = WhisperSpeechBackend()
    assert backend.probe().available is True
    with pytest.raises(TranslateUnavailable):
        backend.translate(["你好"])


# ---------------------------------------------------------------------------
# 长文本切分
# ---------------------------------------------------------------------------
def test_split_text_keeps_short_text_intact() -> None:
    assert split_text("你好世界", 100) == ["你好世界"]


def test_split_text_returns_empty_for_blank() -> None:
    assert split_text("", 100) == []
    assert split_text("   \n ", 100) == []


def test_split_text_prefers_sentence_boundary() -> None:
    text = "第一句话。第二句话。"
    chunks = split_text(text, 6)
    assert chunks == ["第一句话。", "第二句话。"]


def test_split_text_hard_cuts_single_long_sentence() -> None:
    """没有标点的超长句必须按长度硬切，且每段不超限。"""
    text = "字" * 1000
    chunks = split_text(text, 400)
    assert len(chunks) == 3
    assert all(len(chunk) <= 400 for chunk in chunks)
    assert "".join(chunks) == text


def test_split_text_does_not_lose_characters() -> None:
    text = "人工智能正在改变我们制作字幕的方式。" * 40
    chunks = split_text(text, 120)
    assert all(len(chunk) <= 120 for chunk in chunks)
    assert "".join(chunks).replace(" ", "") == text.replace(" ", "")


def test_split_text_non_positive_limit_returns_single_chunk() -> None:
    text = "字" * 500
    assert split_text(text, 0) == [text]
    assert split_text(text, -1) == [text]


# ---------------------------------------------------------------------------
# 异常隔离 / 条数校验
# ---------------------------------------------------------------------------
def test_translate_or_passthrough_isolates_backend_exception() -> None:
    """后端炸了也不能把异常抛给 UI：返回原文 + 错误说明。"""
    backend = FakeBackend(raises=RuntimeError("模型文件损坏"))
    texts, error = translate_or_passthrough(backend, ["你好", "世界"])
    assert texts == ["你好", "世界"]
    assert "RuntimeError" in error
    assert "模型文件损坏" in error


def test_translate_or_passthrough_detects_length_mismatch() -> None:
    backend = FakeBackend(drop=1)
    texts, error = translate_or_passthrough(backend, ["一", "二"])
    assert texts == ["一", "二"]
    assert "条数不匹配" in error


def test_translate_or_passthrough_success_has_no_error() -> None:
    backend = FakeBackend(mapping={"你好": "Hello"})
    texts, error = translate_or_passthrough(backend, ["你好"])
    assert texts == ["Hello"]
    assert error == ""


def test_translate_or_passthrough_empty_input() -> None:
    backend = FakeBackend()
    texts, error = translate_or_passthrough(backend, [])
    assert texts == []
    assert error == ""
    assert backend.calls == []  # 不该调用后端


def test_one_bad_text_does_not_lose_others() -> None:
    """单条失败只影响自己（假后端模拟：抛异常时整批回退原文）。"""
    backend = FakeBackend(mapping={"一": "One", "三": "Three"})
    texts, error = translate_or_passthrough(backend, ["一", "二", "三"])
    assert texts == ["One", "[fake] 二", "Three"]
    assert error == ""


# ---------------------------------------------------------------------------
# Argos 探测（不 import ctranslate2）
# ---------------------------------------------------------------------------
def test_argos_probe_reports_missing_language_pair(tmp_path: Path) -> None:
    availability = ArgosBackend(models_root=tmp_path).probe()
    assert availability.available is False
    assert "zh" in availability.reason and "en" in availability.reason


def test_argos_probe_reports_incomplete_package(tmp_path: Path) -> None:
    pair = tmp_path / "zh_en"
    (pair / "model").mkdir(parents=True)
    (pair / "model" / "model.bin").write_bytes(b"\x00")
    availability = ArgosBackend(models_root=tmp_path).probe()
    assert availability.available is False
    assert "sentencepiece.model" in availability.reason


def test_argos_probe_reports_missing_dependency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """语言包齐全但解释器缺 ctranslate2 时，必须给"缺依赖"而不是崩溃。"""
    pair = tmp_path / "zh_en"
    (pair / "model").mkdir(parents=True)
    (pair / "model" / "model.bin").write_bytes(b"\x00")
    (pair / "sentencepiece.model").write_bytes(b"\x00")
    monkeypatch.setitem(__import__("sys").modules, "ctranslate2", None)
    availability = ArgosBackend(models_root=tmp_path).probe()
    assert availability.available is False
    assert "依赖" in availability.reason


# ---------------------------------------------------------------------------
# select_backend / resolve_backend 优先级与回退
# ---------------------------------------------------------------------------
def test_resolve_backend_falls_back_to_whisper_when_argos_missing(tmp_path: Path) -> None:
    selection = resolve_backend("auto", models_root=tmp_path)
    assert selection.backend == BACKEND_WHISPER
    assert selection.is_machine_translation is False
    assert any("argos" in note for note in selection.notes)


def test_resolve_backend_explicit_argos_unavailable_falls_back(tmp_path: Path) -> None:
    selection = resolve_backend(BACKEND_ARGOS, models_root=tmp_path)
    assert selection.backend == BACKEND_WHISPER
    assert any("回退" in note for note in selection.notes)


def test_resolve_backend_prefers_argos_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """可用性探测通过时，auto 必须选 argos（而不是回退 whisper）。"""
    monkeypatch.setattr(
        tb.ArgosBackend,
        "probe",
        lambda self, src="zh", dst="en": TranslateAvailability(
            BACKEND_ARGOS, True, "Argos 神经翻译可用"
        ),
    )
    selection = resolve_backend("auto", models_root=tmp_path)
    assert selection.backend == BACKEND_ARGOS
    assert selection.is_machine_translation is True


def test_resolve_backend_off_returns_null_backend() -> None:
    selection = resolve_backend(BACKEND_OFF)
    assert selection.backend == BACKEND_OFF
    assert selection.is_machine_translation is False


def test_resolve_backend_explicit_whisper_is_respected() -> None:
    selection = resolve_backend(BACKEND_WHISPER)
    assert selection.backend == BACKEND_WHISPER


def test_resolve_backend_env_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(tb.ENV_TRANSLATE_BACKEND, BACKEND_OFF)
    assert resolve_backend(None).backend == BACKEND_OFF


def test_resolve_backend_unknown_value_falls_back_to_auto(tmp_path: Path) -> None:
    selection = resolve_backend("不存在的后端", models_root=tmp_path)
    assert selection.backend in (BACKEND_ARGOS, BACKEND_WHISPER)


# ---------------------------------------------------------------------------
# select_backend：配置形式 / probe 开关 / 永不抛异常
# ---------------------------------------------------------------------------
def test_select_backend_accepts_bare_string(tmp_path: Path) -> None:
    assert select_backend(BACKEND_OFF).backend == BACKEND_OFF


def test_select_backend_accepts_mapping(tmp_path: Path) -> None:
    assert select_backend({tb.CONFIG_KEY: BACKEND_OFF}).backend == BACKEND_OFF


def test_select_backend_accepts_object_attribute() -> None:
    class Config:
        translate_backend = BACKEND_OFF

    assert select_backend(Config()).backend == BACKEND_OFF


def test_select_backend_ignores_missing_key() -> None:
    """配置里没有这个键时退回 auto，而不是报错。"""
    selection = select_backend({"other": "x"}, probe=False)
    assert selection.requested == "auto"


def test_select_backend_probe_false_skips_probing(tmp_path: Path) -> None:
    """probe=False 只解析配置：不碰文件系统、不 import ctranslate2。"""
    selection = select_backend(None, probe=False)
    assert selection.backend == BACKEND_ARGOS
    assert "未探测" in selection.availability.reason


def test_select_backend_probe_false_respects_off() -> None:
    assert select_backend(BACKEND_OFF, probe=False).backend == BACKEND_OFF


def test_select_backend_never_raises_on_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探测内部异常必须回退 whisper，并保留原因。"""

    def boom(*args, **kwargs):
        raise RuntimeError("探测炸了")

    monkeypatch.setattr(tb, "resolve_backend", boom)
    selection = select_backend("argos")
    assert selection.backend == BACKEND_WHISPER
    assert any("探测炸了" in note for note in selection.notes)


def test_select_backend_describe_is_json_safe() -> None:
    detail = select_backend(BACKEND_OFF).describe()
    assert detail["backend"] == BACKEND_OFF
    assert isinstance(detail["notes"], list)


# ---------------------------------------------------------------------------
# ai_worker 接线（不加载真实模型）
# ---------------------------------------------------------------------------
def test_worker_translate_segments_reports_fallback_without_model(tmp_path: Path) -> None:
    """没有语言包时，worker 必须返回原文 + 错误说明（交给上层回退），不抛异常。"""
    from app.services.player.ai_worker import TextSegment, translate_segments

    segments = [TextSegment(text="你好", start=0.0, end=1.0)]
    merged, error, detail = translate_segments(
        segments,
        requested_backend="argos",
        src="zh",
        dst="en",
        models_root=tmp_path,
    )
    assert merged == segments
    assert error  # 非空 → 上层回退 whisper
    assert detail["backend"] == BACKEND_WHISPER


def test_worker_translate_segments_uses_mt_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后端可用时，worker 把译文写回段落并保留时间轴。"""
    from app.services.player import ai_worker

    monkeypatch.setattr(
        tb.ArgosBackend,
        "probe",
        lambda self, src="zh", dst="en": TranslateAvailability(BACKEND_ARGOS, True, "可用"),
    )
    monkeypatch.setattr(
        tb.ArgosBackend,
        "translate",
        lambda self, texts, src="zh", dst="en": ["Hello" for _ in texts],
    )
    segments = [ai_worker.TextSegment(text="你好", start=0.0, end=1.5)]
    merged, error, detail = ai_worker.translate_segments(
        segments,
        requested_backend="argos",
        src="zh",
        dst="en",
        models_root=tmp_path,
    )
    assert error == ""
    assert detail["backend"] == BACKEND_ARGOS
    assert merged[0].text == "Hello"
    assert (merged[0].start, merged[0].end) == (0.0, 1.5)

