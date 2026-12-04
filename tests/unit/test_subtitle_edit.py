"""V2.1 单元测试：字幕编辑（改文本 / 改时间轴 / 保存 / 重新加载）。

对应 FEATURE_PARITY P10：必须真有"编辑 → 落盘 → 重新打开仍生效"的可用路径，
而不只是只读显示。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.services.player.subtitle_edit import (
    SubtitleCue,
    SubtitleEditor,
    format_timestamp,
    parse_srt,
    parse_timestamp,
    to_srt,
)

pytestmark = pytest.mark.unit

SAMPLE = """1
00:00:01,000 --> 00:00:02,500
第一句

2
00:00:03,000 --> 00:00:04,000
第二句
"""


def test_timestamp_roundtrip() -> None:
    assert parse_timestamp("00:00:01,500") == pytest.approx(1.5)
    assert parse_timestamp("01:02:03,004") == pytest.approx(3723.004)
    assert format_timestamp(1.5) == "00:00:01,500"
    assert format_timestamp(3723.004) == "01:02:03,004"


def test_parse_and_write_srt_roundtrip(tmp_path: Path) -> None:
    cues = parse_srt(SAMPLE)

    assert len(cues) == 2
    assert cues[0].start == pytest.approx(1.0)
    assert cues[0].end == pytest.approx(2.5)
    assert cues[0].text == "第一句"

    text = to_srt(cues)
    reparsed = parse_srt(text)
    assert [c.text for c in reparsed] == ["第一句", "第二句"]
    assert reparsed[1].start == pytest.approx(3.0)

    path = tmp_path / "a.srt"
    path.write_text(text, encoding="utf-8")
    editor = SubtitleEditor(path)
    assert len(editor) == 2


def test_parse_skips_malformed_blocks() -> None:
    broken = "1\n这不是时间轴\n文本\n\n\n2\n00:00:05,000 --> 00:00:06,000\nok\n"
    cues = parse_srt(broken)

    assert len(cues) == 1, "无法解析的块应被跳过而不是抛异常"
    assert cues[0].text == "ok"


def test_edit_text_persists_after_reload(tmp_path: Path) -> None:
    path = tmp_path / "e.srt"
    path.write_text(SAMPLE, encoding="utf-8")

    editor = SubtitleEditor(path)
    assert editor.set_text(0, "改过的第一句")
    saved = editor.save()

    reloaded = SubtitleEditor(saved)
    assert reloaded.cues[0].text == "改过的第一句"
    assert reloaded.cues[1].text == "第二句", "不应影响其它条目"


def test_edit_timing_and_shift(tmp_path: Path) -> None:
    path = tmp_path / "t.srt"
    path.write_text(SAMPLE, encoding="utf-8")
    editor = SubtitleEditor(path)

    assert editor.set_timing(0, 2.0, 4.2)
    assert editor.shift_timing(1, -0.5) is True

    editor.save()
    reloaded = SubtitleEditor(path)
    assert reloaded.cues[0].start == pytest.approx(2.0)
    assert reloaded.cues[0].end == pytest.approx(4.2)
    assert reloaded.cues[1].start == pytest.approx(2.5)
    assert reloaded.cues[1].end == pytest.approx(3.5)


def test_negative_timing_is_clamped(tmp_path: Path) -> None:
    path = tmp_path / "n.srt"
    path.write_text(SAMPLE, encoding="utf-8")
    editor = SubtitleEditor(path)

    assert editor.shift_timing(0, -100.0) is True
    cue = editor.cues[0]
    assert cue.start >= 0.0
    assert cue.end > cue.start


def test_delete_cue(tmp_path: Path) -> None:
    path = tmp_path / "d.srt"
    path.write_text(SAMPLE, encoding="utf-8")
    editor = SubtitleEditor(path)

    assert editor.delete(0) is True
    editor.save()

    reloaded = SubtitleEditor(path)
    assert len(reloaded) == 1
    assert reloaded.cues[0].text == "第二句"


def test_out_of_range_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "o.srt"
    path.write_text(SAMPLE, encoding="utf-8")
    editor = SubtitleEditor(path)

    assert editor.set_text(99, "x") is False
    assert editor.set_timing(-1, 0, 1) is False
    assert editor.delete(42) is False


def test_missing_or_garbage_file_is_empty_not_crash(tmp_path: Path) -> None:
    editor = SubtitleEditor(tmp_path / "missing.srt")
    assert len(editor) == 0

    garbage = tmp_path / "g.srt"
    garbage.write_bytes(b"\xff\xfe\x00\x00binary")
    editor2 = SubtitleEditor(garbage)
    assert isinstance(editor2.cues, list)


def test_save_is_atomic_no_temp_left(tmp_path: Path) -> None:
    path = tmp_path / "atomic.srt"
    path.write_text(SAMPLE, encoding="utf-8")
    editor = SubtitleEditor(path)
    editor.set_text(0, "x")
    editor.save()

    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_cue_dataclass_duration() -> None:
    cue = SubtitleCue(index=1, start=1.0, end=3.5, text="x")
    assert cue.duration == pytest.approx(2.5)
