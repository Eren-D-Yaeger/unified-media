"""``translate_cues(on_partial=...)`` 增量回调单测（"边译边挂"的基础）。

锁四件事：

1. **触发节奏**：8 条 / 窗口 4 → 回调 2 次，``done`` 分别是 4、8；
2. **快照内容**：已译条目是译文、未译条目**等于原文**（不留空、不编造）；
3. **时间轴零改动**：快照里的 cue 与原始 cue 的 ``start_ms`` / ``end_ms`` /
   时间轴行逐字节相同（未译条目甚至还是**同一个对象**）；
4. **回调不干扰主流程**：回调抛异常时翻译结果照旧。

另加一条：快照里的术语还原与第 3 步 finalize 走同一个 helper，
所以占位符 ``@G<n>@`` 在快照里就已经还原成术语（不会先给 UI 看占位符）。
"""

from __future__ import annotations

import re

import pytest

from app.services.player.translate_backend import TranslateAvailability
from app.services.player.translation_service import (
    Glossary,
    SubtitleCue,
    TranslationOptions,
    TranslationService,
)

pytestmark = pytest.mark.unit

_LINE = re.compile(r"(@S\d+@)\s*(.*)")


class MarkerBackend:
    """保留 ``@S<n>@`` 行标识的假后端（模拟"乖"的模型），记录每窗口的 src。"""

    name = "fake"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.srcs: list[str] = []

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(self.name, True, "")

    def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
        self.calls.append(list(texts))
        self.srcs.append(src)
        results: list[str] = []
        for text in texts:
            lines: list[str] = []
            for line in str(text).splitlines():
                match = _LINE.match(line)
                if match:
                    lines.append(f"{match.group(1)} [en] {match.group(2)}")
                else:
                    lines.append(f"[en] {line}")
            results.append("\n".join(lines))
        return results


def _cues(count: int, texts: list[str] | None = None) -> list[SubtitleCue]:
    """造 ``count`` 条字幕（时间轴刻意不规整，方便发现"被重新编号/挪动"）。"""
    cues: list[SubtitleCue] = []
    for position in range(count):
        start = 1000 + position * 1370
        end = start + 1200 + position
        text = texts[position] if texts and position < len(texts) else f"第{position + 1}句"
        cues.append(
            SubtitleCue(
                index=position + 1,
                start_ms=start,
                end_ms=end,
                text=text,
                timestamp=(
                    f"{start // 3600000:02d}:{start // 60000 % 60:02d}:{start // 1000 % 60:02d},"
                    f"{start % 1000:03d} --> "
                    f"{end // 3600000:02d}:{end // 60000 % 60:02d}:{end // 1000 % 60:02d},"
                    f"{end % 1000:03d}"
                ),
            )
        )
    return cues


def _service(*, window: int = 4, glossary: dict[str, str] | None = None) -> tuple[TranslationService, MarkerBackend]:
    """``context_lines=0``：窗口边界与"目标条"重合。

    带上下文（``context_lines=1``）时，窗口 1 还会顺带翻译第 5 条上下文行
    （它确实译出来了，所以快照里显示译文是对的）——那样"前 4 条已译、后 4 条
    原文"就不再成立。这里关掉上下文，让断言只反映"窗口是否译完"这一件事。
    """
    backend = MarkerBackend()
    service = TranslationService(
        backend,
        glossary=Glossary(glossary or {}),
        options=TranslationOptions(window=window, context_lines=0),
    )
    return service, backend


# ---------------------------------------------------------------------------
# 1. 触发节奏
# ---------------------------------------------------------------------------
def test_on_partial_fires_once_per_window() -> None:
    """8 条 / 窗口 4 → 2 次回调，``done`` 依次是 4、8。"""
    service, _ = _service()
    snapshots: list[tuple[int, int, list[SubtitleCue]]] = []

    service.translate_cues(
        _cues(8),
        on_partial=lambda cues, done, total: snapshots.append((done, total, cues)),
    )

    assert [item[0] for item in snapshots] == [4, 8]
    assert [item[1] for item in snapshots] == [8, 8]
    assert [len(item[2]) for item in snapshots] == [8, 8], "每次都给完整一份字幕（未译的是原文）"


# ---------------------------------------------------------------------------
# 2. 快照内容：已译=译文，未译=原文
# ---------------------------------------------------------------------------
def test_first_snapshot_has_translations_then_originals() -> None:
    service, _ = _service()
    originals = _cues(8)
    snapshots: list[list[SubtitleCue]] = []

    service.translate_cues(originals, on_partial=lambda cues, done, total: snapshots.append(cues))

    first = snapshots[0]
    assert "[en]" in first[0].text and "[en]" in first[3].text
    for position in range(4, 8):
        assert first[position].text == originals[position].text, "未译条目必须是原文，不能留空/编造"
        assert first[position] is originals[position], "未译条目直接复用原 cue 对象"


def test_second_snapshot_is_fully_translated() -> None:
    service, _ = _service()
    snapshots: list[list[SubtitleCue]] = []

    service.translate_cues(_cues(8), on_partial=lambda cues, done, total: snapshots.append(cues))

    assert all("[en]" in cue.text for cue in snapshots[1])


# ---------------------------------------------------------------------------
# 3. 时间轴逐字节不变
# ---------------------------------------------------------------------------
def test_partial_snapshot_keeps_timeline_byte_for_byte() -> None:
    service, _ = _service()
    originals = _cues(8)
    snapshots: list[list[SubtitleCue]] = []

    service.translate_cues(originals, on_partial=lambda cues, done, total: snapshots.append(cues))

    for snapshot in snapshots:
        assert len(snapshot) == len(originals)
        for got, source in zip(snapshot, originals):
            assert got.start_ms == source.start_ms
            assert got.end_ms == source.end_ms
            assert got.timestamp == source.timestamp, "时间轴行必须逐字节一致"
            assert got.index == source.index, "序号不许重排"


# ---------------------------------------------------------------------------
# 4. 回调异常不影响主流程
# ---------------------------------------------------------------------------
def test_callback_exception_does_not_break_translation() -> None:
    service, _ = _service()
    originals = _cues(8)

    def boom(cues, done, total) -> None:
        raise RuntimeError("UI 挂了")

    result = service.translate_cues(originals, on_partial=boom)

    assert result.stats.translated == 8
    assert result.stats.failed == 0
    assert all("[en]" in cue.text for cue in result.translated_cues())


# ---------------------------------------------------------------------------
# 5. 术语还原与 finalize 共用同一份逻辑
# ---------------------------------------------------------------------------
def test_partial_snapshot_restores_glossary_terms() -> None:
    service, _ = _service(glossary={"点赞": "like"})
    cues = _cues(4, texts=["请点赞订阅", "第二句", "第三句", "第四句"])
    snapshots: list[list[SubtitleCue]] = []

    result = service.translate_cues(cues, on_partial=lambda c, done, total: snapshots.append(c))

    first = snapshots[0][0]
    assert "@G" not in first.text, "快照里就该还原成术语，不能先给 UI 看占位符"
    assert "like" in first.text
    # 快照与最终结果在同一套还原规则下一致
    assert "@G" not in result.translated_cues()[0].text
    assert "like" in result.translated_cues()[0].text


# ---------------------------------------------------------------------------
# 6. 快照与最终结果同源（术语还原规则不分叉）
# ---------------------------------------------------------------------------
def test_snapshot_matches_final_text_for_translated_entries() -> None:
    """最后一次快照里已译条目的文本，应与最终结果逐条相同。"""
    service, _ = _service()
    snapshots: list[list[SubtitleCue]] = []

    result = service.translate_cues(_cues(8), on_partial=lambda c, done, total: snapshots.append(c))

    for got, final in zip(snapshots[-1], result.translated_cues()):
        assert got.text == final.text
