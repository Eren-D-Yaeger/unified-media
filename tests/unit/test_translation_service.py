"""统一翻译服务单测（纯逻辑，零 Qt）。

覆盖四类风险：

1. **时间轴**：``parse(build(parse(x))) == parse(x)``，且原时间轴行逐字节不变；
2. **映射**：标识缺失/重复/乱序/越界一律退化为逐条翻译，绝不写错位置；
3. **术语**：占位符保护 → 还原；占位符丢失要重译并记 warning；
4. **校验**：空译/未翻译 → 重试 → 仍失败则保留原文并标 ``failed``（不装成功）。
"""

from __future__ import annotations

import re

import pytest

from app.services.player.translate_backend import TranslateUnavailable
from app.services.player.translation_service import (
    BUILTIN_GLOSSARY,
    CUE_FAILED,
    CUE_OK,
    CUE_SKIPPED,
    CUE_SUSPECT,
    MSG_NO_MODEL,
    Glossary,
    SubtitleCue,
    TranslationOptions,
    TranslationService,
    TranslationStats,
    build_srt,
    build_windows,
    format_timestamp_ms,
    format_window_request,
    normalize_glossary,
    parse_srt,
    parse_timestamp_ms,
    parse_window_response,
)

pytestmark = pytest.mark.unit

SRT = (
    "1\n"
    "00:00:01,000 --> 00:00:03,500\n"
    "你好，世界。\n"
    "\n"
    "2\n"
    "0:00:04.20 --> 00:00:06,000\n"
    "如果喜欢这期内容，请点赞并订阅频道。\n"
    "\n"
    "3\n"
    "00:00:07,000 --> 00:00:09,000\n"
    "我们下期再见。\n"
)

_LINE = re.compile(r"(@S\d+@)\s*(.*)")


class FakeBackend:
    """最小翻译后端：保留 ``@S<i>@`` 标识，模拟"乖"的模型。

    Args:
        mode: ``good`` 正常；``drop`` 吞掉标识；``echo`` 原样返回（未翻译）；
            ``empty`` 返回空串；``boom`` 抛异常；``reorder`` 打乱标识顺序。
    """

    name = "fake"

    def __init__(self, mode: str = "good") -> None:
        self.mode = mode
        self.calls: list[list[str]] = []

    def probe(self, src: str = "zh", dst: str = "en"):  # pragma: no cover - 协议要求
        raise NotImplementedError

    def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
        self.calls.append(list(texts))
        results: list[str] = []
        for text in texts:
            if self.mode == "boom":
                raise RuntimeError("模型崩了")
            if self.mode == "empty":
                results.append("")
                continue
            if self.mode == "echo":
                results.append(str(text))
                continue
            lines: list[str] = []
            for line in str(text).splitlines():
                match = _LINE.match(line)
                if match and self.mode != "drop":
                    lines.append(f"{match.group(1)} [en] {match.group(2)}")
                else:
                    lines.append(f"[en] {re.sub(r'@S[0-9]+@', '', line).strip()}")
            if self.mode == "reorder":
                lines.reverse()
            results.append("\n".join(lines))
        return results


def make_service(mode: str = "good", *, options: TranslationOptions | None = None, glossary=None) -> tuple[TranslationService, FakeBackend]:
    backend = FakeBackend(mode)
    service = TranslationService(
        backend,
        glossary=Glossary(glossary if glossary is not None else {"点赞": "like"}),
        options=options or TranslationOptions(window=4),
    )
    return service, backend


# ---------------------------------------------------------------------------
# 1. SRT 解析 / 重建（时间轴逐字节）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "content",
    [
        SRT,
        SRT.replace("\n", "\r\n"),
        "\ufeff" + SRT,
        "1\n1:02:03.4 --> 1:02:05.999\n单数字小时与点号分隔\n",
        "00:00:01,000 --> 00:00:02,000\n没有序号块\n",
        "1\n00:00:01,000 --> 00:00:02,000\n\n2\n00:00:03,000 --> 00:00:04,000\n有内容\n",
    ],
)
def test_parse_build_roundtrip_is_stable(content: str) -> None:
    """``parse(build(parse(x))) == parse(x)`` —— 时间轴永不被改写。"""
    first = parse_srt(content)
    assert first, "样例应当能解析出字幕"
    second = parse_srt(build_srt(first))
    assert second == first


def test_parse_preserves_raw_timestamp_bytes() -> None:
    cues = parse_srt(SRT)
    assert [cue.timestamp for cue in cues] == [
        "00:00:01,000 --> 00:00:03,500",
        "0:00:04.20 --> 00:00:06,000",  # 单数字小时 + 点号 + 两位毫秒，原样保留
        "00:00:07,000 --> 00:00:09,000",
    ]
    assert [cue.start_ms for cue in cues] == [1000, 4200, 7000]
    assert [cue.end_ms for cue in cues] == [3500, 6000, 9000]
    # 重建后时间轴行逐字节一致
    rebuilt = build_srt(cues)
    assert "0:00:04.20 --> 00:00:06,000" in rebuilt


def test_build_srt_renumber_only_when_asked() -> None:
    cues = [
        SubtitleCue(index=7, start_ms=0, end_ms=1000, text="a", timestamp="00:00:00,000 --> 00:00:01,000"),
        SubtitleCue(index=9, start_ms=1000, end_ms=2000, text="b", timestamp="00:00:01,000 --> 00:00:02,000"),
    ]
    assert build_srt(cues).startswith("7\n")
    assert build_srt(cues, renumber=True).startswith("1\n")


def test_timestamp_helpers() -> None:
    assert parse_timestamp_ms("00:00:01,500") == 1500
    assert parse_timestamp_ms("01:02:03.004") == 3_723_004
    assert parse_timestamp_ms("乱码") == 0
    assert format_timestamp_ms(3_723_004) == "01:02:03,004"


def test_empty_and_broken_srt_returns_no_cues() -> None:
    assert parse_srt("") == []
    assert parse_srt("只有文字没有时间轴") == []
    assert build_srt([]) == ""


# ---------------------------------------------------------------------------
# 2. 窗口 / 请求拼装 / 响应映射
# ---------------------------------------------------------------------------
def test_build_windows_groups_with_context() -> None:
    windows = build_windows(10, 4, 1)
    assert [(w.target_start, w.target_end) for w in windows] == [(0, 4), (4, 8), (8, 10)]
    assert (windows[0].line_start, windows[0].line_end) == (0, 5)
    assert (windows[1].line_start, windows[1].line_end) == (3, 9)
    assert (windows[2].line_start, windows[2].line_end) == (7, 10)


def test_build_windows_edge_cases() -> None:
    assert build_windows(0, 4, 1) == []
    assert len(build_windows(3, 8, 1)) == 1
    assert [(w.line_start, w.line_end) for w in build_windows(3, 8, 0)] == [(0, 3)]


def test_format_window_request_keeps_one_line_per_cue() -> None:
    request = format_window_request(["第一句", "第二句"], [4, 5])
    assert request == "@S4@ 第一句\n@S5@ 第二句"
    with pytest.raises(ValueError):
        format_window_request(["a"], [1, 2])


def test_parse_window_response_maps_by_marker() -> None:
    text = "@S4@ Hello.\n@S5@ World.\n@S6@ Bye."
    assert parse_window_response(text, [4, 5, 6], [5], "at") == {
        4: "Hello.",
        5: "World.",
        6: "Bye.",
    }


@pytest.mark.parametrize(
    "text, target_ids",
    [
        ("@S4@ Hello.\n@S5@ World.", [5, 6]),  # 目标缺条
        ("@S4@ Hello.\n@S4@ Again.\n@S5@ World.", [4]),  # 标识重复
        ("@S6@ Bye.\n@S5@ World.\n@S4@ Hello.", [4]),  # 乱序
        ("@S4@ Hello.\n@S9@ 外星标识", [9]),  # 请求里没有的标识
        ("完全没有标识的一整段译文", [4]),  # 标识全丢
    ],
)
def test_parse_window_response_rejects_bad_mapping(text: str, target_ids: list[int]) -> None:
    assert parse_window_response(text, [4, 5, 6], target_ids, "at") is None


def test_parse_window_response_tolerates_spacing() -> None:
    text = "@ S4 @ Hello.\n@S5 @ World."
    assert parse_window_response(text, [4, 5], [4, 5], "at") == {4: "Hello.", 5: "World."}


# ---------------------------------------------------------------------------
# 3. 术语表
# ---------------------------------------------------------------------------
def test_normalize_glossary_drops_invalid_and_sorts_longest_first() -> None:
    cleaned = normalize_glossary({"点赞": "like", "": "x", "赞": "thumbs", "空": "", "同": "同"})
    assert cleaned == {"点赞": "like", "赞": "thumbs"}
    assert list(cleaned) == ["点赞", "赞"]


def test_glossary_protect_and_restore() -> None:
    glossary = Glossary({"点赞": "like", "订阅": "subscribe"})
    protected = glossary.protect("如果喜欢，请点赞并订阅频道。")
    assert "点赞" not in protected.text
    assert "@G0@" in protected.text or "@G1@" in protected.text
    restored, missing = glossary.restore(f"{protected.text} 已完成", protected.placeholders)
    assert missing == []
    assert "like" in restored and "subscribe" in restored


def test_glossary_restore_reports_missing_placeholder() -> None:
    glossary = Glossary({"点赞": "like"})
    protected = glossary.protect("请点赞")
    restored, missing = glossary.restore("Please do it.", protected.placeholders)
    assert missing == ["@G0@"]
    assert restored == "Please do it."


def test_glossary_restore_tolerates_spacing() -> None:
    glossary = Glossary({"点赞": "like"})
    protected = glossary.protect("请点赞")
    number = protected.placeholders[next(iter(protected.placeholders))]
    assert number == "like"
    restored, missing = glossary.restore("Please @ G0 @ now.", protected.placeholders)
    assert missing == []
    assert restored == "Please like now."


def test_glossary_restore_replaces_every_occurrence() -> None:
    """同一术语在源句里出现两遍 → 译文里两处都要还原（实测会漏掉第二处）。"""
    glossary = Glossary({"字幕": "subtitle"})
    protected = glossary.protect("双语字幕和原文字幕都要保留。")
    restored, missing = glossary.restore(
        "Bilingual @G0@ and original @G0@ must be kept.", protected.placeholders
    )
    assert missing == []
    assert "@G0@" not in restored
    assert restored.count("subtitle") == 2


def test_glossary_restore_pads_ascii_word_boundaries() -> None:
    """中文里紧贴占位符的写法，还原后要补空格（``Zhipuofficial`` → ``Zhipu official``）。"""
    glossary = Glossary({"智谱": "Zhipu"})
    protected = glossary.protect("这份文档来自智谱的官方仓库。")
    restored, missing = glossary.restore(
        "This document comes from @G0@official warehouse.", protected.placeholders
    )
    assert missing == []
    assert "Zhipu official" in restored


def test_parse_window_response_strips_duplicated_marker() -> None:
    """模型偶尔把标识写两遍（``@S6@S6@``），不能把残渣留在译文里。"""
    text = "@S5@ Hello.\n@S6@S6@ Goodbye."
    parsed = parse_window_response(text, [5, 6], [6], "at")
    assert parsed == {5: "Hello.", 6: "Goodbye."}


def test_glossary_json_roundtrip(tmp_path) -> None:
    glossary = Glossary({"点赞": "like", "弹幕": "bullet comments"})
    path = tmp_path / "glossary.json"
    glossary.save(path)
    loaded = Glossary()
    assert loaded.load(path) is True
    assert loaded.terms == glossary.terms
    assert Glossary.from_json("{不是 json").terms == {}
    assert Glossary.from_json("[]").terms == {}
    assert loaded.load(tmp_path / "缺失.json") is False


def test_glossary_set_remove_clear() -> None:
    glossary = Glossary()
    assert glossary.set("点赞", "like") is True
    assert glossary.set("点赞", "like") is False
    assert glossary.set("点赞", "点赞") is True  # 目标==源 → 删除
    assert len(glossary) == 0
    glossary.set("a", "b")
    assert glossary.remove("a") is True
    assert glossary.remove("a") is False
    glossary.set("c", "d")
    glossary.clear()
    assert len(glossary) == 0


def test_builtin_glossary_contains_like_case() -> None:
    assert BUILTIN_GLOSSARY["点赞"] == "like"


# ---------------------------------------------------------------------------
# 4. 服务：映射 / 退化 / 校验 / 重试
# ---------------------------------------------------------------------------
def test_context_mode_translates_and_keeps_timeline() -> None:
    service, _backend = make_service()
    cues = parse_srt(SRT)
    result = service.translate_cues(cues)

    assert result.stats.total == 3
    assert result.stats.translated == 3
    assert result.stats.failed == 0
    assert result.stats.degraded == 0
    # 时间轴一个字节都没动
    assert [cue.cue for cue in result.cues] == cues
    assert [cue.to_cue().timestamp for cue in result.cues] == [cue.timestamp for cue in cues]
    # 每条译文都对应自己那条（不错位）
    for item in result.cues:
        assert item.text.startswith("[en]")
    assert "我们下期再见" in result.cues[2].text
    assert "你好" in result.cues[0].text
    # 术语生效
    assert "like" in result.cues[1].text


def test_legacy_mode_skips_glossary_and_context() -> None:
    service, backend = make_service(options=TranslationOptions.legacy())
    result = service.translate_cues(parse_srt(SRT))

    assert result.stats.windows == 1
    assert "@G0@" not in result.cues[1].text
    assert "点赞" in result.cues[1].text  # 旧行为：术语没生效
    # 旧行为一次批量请求，每行没有标识
    assert all("@S" not in text for text in backend.calls[0])


def test_marker_loss_degrades_to_per_cue_without_misalignment() -> None:
    service, _backend = make_service("drop")
    result = service.translate_cues(parse_srt(SRT))

    assert result.stats.degraded == 1
    assert result.stats.windows == 1
    assert any("退化" in warning or "映射失败" in warning for warning in result.warnings)
    # 不错位：第 3 条仍然是"我们下期再见"的译文
    assert "我们下期再见" in result.cues[2].text


def test_reordered_markers_degrade() -> None:
    service, _ = make_service("reorder")
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.degraded == 1
    assert "我们下期再见" in result.cues[2].text


def test_untranslated_output_is_failed_and_original_kept() -> None:
    service, _ = make_service("echo")
    result = service.translate_cues(parse_srt(SRT))

    assert result.stats.failed >= 1
    first = result.cues[0]
    assert first.status == CUE_FAILED
    assert first.text == first.source_text  # 保留原文，不装成功


def test_empty_output_is_failed() -> None:
    service, _ = make_service("empty")
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.failed == 3
    assert [cue.text for cue in result.cues] == [cue.text for cue in parse_srt(SRT)]


def test_backend_exception_keeps_original_text() -> None:
    service, _ = make_service("boom")
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.failed == 3
    assert result.stats.translated == 0


def test_retry_counts_and_can_recover() -> None:
    class FlakyBackend(FakeBackend):
        """第一次返回原文（判失败），重试时正常翻译。"""

        def __init__(self) -> None:
            super().__init__("echo")
            self.rounds = 0

        def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
            self.rounds += 1
            if self.rounds <= 1:
                return [str(text) for text in texts]
            self.mode = "good"
            return super().translate(texts, src=src, dst=dst)

    backend = FlakyBackend()
    service = TranslationService(backend, glossary=Glossary({"点赞": "like"}), options=TranslationOptions(window=4))
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.retried >= 1
    assert result.stats.translated >= 1
    assert "like" in result.cues[1].text


def test_retry_disabled_leaves_failure() -> None:
    service, _ = make_service("echo", options=TranslationOptions(window=4, retry=0))
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.retried == 0
    # echo 一律回原文 → 第 1、3 条判失败；第 2 条因术语还原出 like 而有差异，算译过
    assert result.stats.failed == 2
    assert result.cues[0].text == result.cues[0].source_text  # 失败条目保留原文


def test_length_ratio_marks_suspect() -> None:
    padding = "很长的补白 " * 40

    class VerboseBackend(FakeBackend):
        def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
            output = super().translate(texts, src=src, dst=dst)
            return ["\n".join(line + " " + padding for line in text.splitlines()) for text in output]

    service = TranslationService(
        VerboseBackend(), glossary=Glossary({}), options=TranslationOptions(window=4, retry=0)
    )
    result = service.translate_cues(parse_srt(SRT))
    assert result.stats.suspect == 3
    assert all(cue.status == CUE_SUSPECT for cue in result.cues)


def test_consecutive_duplicate_translation_marks_suspect() -> None:
    class SameBackend(FakeBackend):
        def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
            output = super().translate(texts, src=src, dst=dst)
            return [
                "\n".join(re.sub(r"\[en\].*", "[en] identical", line) for line in text.splitlines())
                for text in output
            ]

    service = TranslationService(
        SameBackend(), glossary=Glossary({}), options=TranslationOptions(window=4, retry=0)
    )
    result = service.translate_cues(parse_srt(SRT))
    assert [cue.status for cue in result.cues] == [CUE_OK, CUE_SUSPECT, CUE_SUSPECT]
    assert any("完全相同" in warning for warning in result.warnings)


def test_glossary_placeholder_loss_triggers_retranslation() -> None:
    class StripGlossary(FakeBackend):
        def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
            output = super().translate(texts, src=src, dst=dst)
            return [re.sub(r"@G\d+@", "", text) for text in output]

    service = TranslationService(
        StripGlossary(), glossary=Glossary({"点赞": "like"}), options=TranslationOptions(window=4)
    )
    result = service.translate_cues(parse_srt(SRT))
    assert any("占位符" in warning for warning in result.warnings)
    assert result.stats.retried >= 1


def test_progress_and_stop_callbacks() -> None:
    service, _ = make_service()
    cues = parse_srt(SRT)
    seen: list[tuple[int, int]] = []
    service.translate_cues(cues, on_progress=lambda done, total: seen.append((done, total)))
    assert seen[-1] == (3, 3)

    stopped = make_service()[0]
    result = stopped.translate_cues(cues, should_stop=lambda: True)
    assert result.stats.skipped == 3
    assert result.stats.translated == 0
    assert any("中止" in warning for warning in result.warnings)


def test_empty_cue_list_returns_empty_result() -> None:
    service, backend = make_service()
    result = service.translate_cues([])
    assert len(result) == 0
    assert result.stats.as_dict() == TranslationStats().as_dict()
    assert backend.calls == []


def test_blank_cue_text_is_left_alone() -> None:
    service, _ = make_service()
    cues = [SubtitleCue(index=1, start_ms=0, end_ms=1000, text="   ", timestamp="00:00:00,000 --> 00:00:01,000")]
    result = service.translate_cues(cues)
    assert result.cues[0].text == "   "
    assert result.cues[0].status == CUE_OK


def test_stats_as_dict_has_required_keys() -> None:
    service, _ = make_service()
    stats = service.translate_cues(parse_srt(SRT)).stats
    payload = stats.as_dict()
    for key in ("total", "translated", "degraded", "failed", "suspect", "windows", "retried"):
        assert key in payload
    assert "条已译" in stats.summary()


def test_multiline_cue_is_flattened_before_request() -> None:
    """多行字幕必须先压成一行，否则换行会把行标识挤乱、整个窗口退化。"""
    cues = [
        SubtitleCue(index=1, start_ms=0, end_ms=1000, text="第一行\n第二行", timestamp="00:00:00,000 --> 00:00:01,000"),
        SubtitleCue(index=2, start_ms=1000, end_ms=2000, text="第三行", timestamp="00:00:01,000 --> 00:00:02,000"),
    ]
    service, backend = make_service()
    result = service.translate_cues(cues)

    assert result.stats.degraded == 0
    assert "\n" in backend.calls[0][0]  # 请求里是"每条一行"的两条，不是被换行拆开的多行
    assert result.cues[0].source_text == "第一行\n第二行"  # 原文原样保留
    assert "\n" not in result.cues[0].text  # 译文是单行
    assert "第一行" in result.cues[0].text


def test_suspect_high_follows_language_pair() -> None:
    assert TranslationOptions().high_for("zh", "en") == 4.5
    assert TranslationOptions().high_for("en", "zh") == 3.0
    assert TranslationOptions(suspect_high=2.0).high_for("zh", "en") == 2.0


# ---------------------------------------------------------------------------
# 5. 输出：译文 SRT / 双语 SRT
# ---------------------------------------------------------------------------
def test_translated_srt_keeps_original_timeline() -> None:
    service, _ = make_service()
    cues = parse_srt(SRT)
    result = service.translate_cues(cues)

    rebuilt = parse_srt(result.to_srt())
    assert [cue.timestamp for cue in rebuilt] == [cue.timestamp for cue in cues]
    assert "like" in rebuilt[1].text


def test_bilingual_srt_has_two_lines_per_cue() -> None:
    service, _ = make_service()
    result = service.translate_cues(parse_srt(SRT))
    cues = parse_srt(result.bilingual_srt())
    assert len(cues) == 3
    for cue, original in zip(cues, parse_srt(SRT)):
        assert cue.text.count("\n") == 1
        assert cue.text.splitlines()[0] == original.text
    assert [cue.timestamp for cue in cues] == [cue.timestamp for cue in parse_srt(SRT)]


def test_pairs_and_failed_properties() -> None:
    service, _ = make_service("echo")
    result = service.translate_cues(parse_srt(SRT))
    pairs = result.pairs()
    assert len(pairs) == 3
    assert all(len(pair) == 3 for pair in pairs)
    # 第 2 条因术语还原出 like 而与原文不同 → 不算失败
    assert len(result.failed_cues) == 2
    assert result.suspect_cues == ()


# ---------------------------------------------------------------------------
# 6. 选项 / 后端选择
# ---------------------------------------------------------------------------
def test_options_clamp_and_presets() -> None:
    assert TranslationOptions(window=99).window == 16
    assert TranslationOptions(window=1).window == 4  # 上下文模式最小 4
    assert TranslationOptions(window=1, use_context=False).window == 1
    assert TranslationOptions(context_lines=9).context_lines == 2
    assert TranslationOptions(retry=9).retry == 3
    fast = TranslationOptions.for_quality("fast")
    assert (fast.window, fast.retry) == (4, 0)
    standard = TranslationOptions.for_quality("standard")
    assert (standard.window, standard.retry) == (8, 1)
    fine = TranslationOptions.for_quality("fine")
    assert (fine.window, fine.retry) == (12, 1)
    legacy = TranslationOptions.legacy()
    assert (legacy.use_context, legacy.use_glossary, legacy.validate) == (False, False, False)
    assert TranslationOptions.for_quality("不存在").window == 8


def test_describe_reports_pipeline_settings() -> None:
    service, _ = make_service()
    info = service.describe()
    assert info["backend"] == "fake"
    assert info["glossary_terms"] == 1
    assert info["use_context"] is True


def test_create_without_argos_raises_readable_error(tmp_path) -> None:
    """没有语言包时必须抛可读错误，不能静默通过。"""
    with pytest.raises(TranslateUnavailable) as excinfo:
        TranslationService.create(models_root=tmp_path)
    assert MSG_NO_MODEL in str(excinfo.value)
    assert "argos" in str(excinfo.value).lower() or "whisper" in str(excinfo.value).lower()


def test_create_with_whisper_backend_explains_text_is_unsupported() -> None:
    """显式选 whisper：说清楚它只能翻音频，别让用户以为在翻。"""
    with pytest.raises(TranslateUnavailable) as excinfo:
        TranslationService.create(backend="whisper")
    message = str(excinfo.value)
    assert "Whisper" in message
    assert MSG_NO_MODEL in message


# ---------------------------------------------------------------------------
# K58：语言方向没装时必须在**开始前**就报清楚，而不是跑成"68 条全失败"
# ---------------------------------------------------------------------------
def test_list_available_pairs_reads_installed_dirs(tmp_path, monkeypatch) -> None:
    from app.services.player import translate_backend as tb
    from app.services.player.translation_service import list_available_pairs

    root = tmp_path / "translate"
    good = root / "zh_en" / "model"
    good.mkdir(parents=True)
    (good / "model.bin").write_bytes(b"x")
    (root / "zh_en" / "sentencepiece.model").write_bytes(b"x")
    # 半截目录（缺 sentencepiece）不应算作可用
    (root / "en_zh" / "model").mkdir(parents=True)
    (root / "en_zh" / "model" / "model.bin").write_bytes(b"x")

    monkeypatch.setattr(tb, "find_translate_models_dir", lambda r=None, _root=root: _root)

    assert list_available_pairs() == ("zh_en",)


def test_create_rejects_uninstalled_pair_with_actionable_message(tmp_path, monkeypatch) -> None:
    """★ 核心回归：请求 en→zh 但只有 zh_en 时，必须抛"未安装语言包"的明确错误。

    修前：一路跑到底，68/68 条失败、9/9 窗口退化，报错里没提语言包。
    """
    from app.services.player import translate_backend as tb
    from app.services.player.translation_service import (
        TranslationService,
        TranslateUnavailable,
    )

    root = tmp_path / "translate"
    model = root / "zh_en" / "model"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(b"x")
    (root / "zh_en" / "sentencepiece.model").write_bytes(b"x")

    monkeypatch.setattr(tb, "find_translate_models_dir", lambda r=None: root)
    monkeypatch.setattr(
        tb, "select_backend",
        lambda config=None, probe=True, models_root=None, root=None: tb.BackendSelection(
            tb.BACKEND_WHISPER,
            tb.TranslateAvailability(tb.BACKEND_ARGOS, True, ""),
            requested="auto", notes=(),
        ),
    )

    with pytest.raises(TranslateUnavailable) as info:
        TranslationService.create(backend="argos", src="en", dst="zh")

    message = str(info.value)
    assert "未安装" in message
    assert "en_zh" in message
    assert "zh_en" in message, "要告诉用户已经装了哪些，否则无从下手"
