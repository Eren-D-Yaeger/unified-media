"""字幕编辑（纯 Python，零 Qt）：改文本 / 改时间轴 → 保存 → 重新加载生效。

为什么单独一个模块：FEATURE_PARITY 的 P10 要求"编辑结果落盘到 SRT（重新打开仍在）"，
所以必须有一个**可单测的** SRT 读写层，而不是把解析塞进对话框里。

支持 SRT（`.srt`）。ASS/VTT 走旧项目的编码转换后交给 mpv 显示，编辑仅对 SRT 开放
（这是明确的范围限制，写进 docs/FEATURE_PARITY.md）。
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

_TIMESTAMP = re.compile(
    r"(?P<sh>\d{1,2}):(?P<sm>\d{2}):(?P<ss>\d{2})[,.](?P<sms>\d{1,3})\s*-->\s*"
    r"(?P<eh>\d{1,2}):(?P<em>\d{2}):(?P<es>\d{2})[,.](?P<ems>\d{1,3})"
)


def format_timestamp(seconds: float) -> str:
    """秒 → ``HH:MM:SS,mmm``。"""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


_TS_SINGLE = re.compile(r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})[,.](?P<ms>\d{1,3})")


def parse_timestamp(text: str) -> float:
    """``HH:MM:SS,mmm`` → 秒。无法解析返回 0.0。

    注意：不能复用整行正则 ``_TIMESTAMP``（它要求同时出现 ``-->``），
    否则单个时间戳永远解析失败、时间轴被写成 0（真 bug，单测抓到过）。
    """
    match = _TS_SINGLE.search(text.strip())
    if match is None:
        return 0.0
    groups = match.groupdict()
    return (
        int(groups["h"]) * 3600
        + int(groups["m"]) * 60
        + int(groups["s"])
        + int(groups["ms"].ljust(3, "0")) / 1000
    )


@dataclass(frozen=True)
class SubtitleCue:
    """一条字幕。"""

    index: int
    start: float
    end: float
    text: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def parse_srt(content: str) -> list[SubtitleCue]:
    """解析 SRT 文本；格式不完整的块被跳过（不抛异常）。"""
    cues: list[SubtitleCue] = []
    blocks = re.split(r"\r?\n\s*\r?\n", content.strip()) if content.strip() else []
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip() != ""]
        if not lines:
            continue
        index = len(cues) + 1
        if lines[0].strip().isdigit():
            index = int(lines[0].strip())
            lines = lines[1:]
        if not lines:
            continue
        match = _TIMESTAMP.search(lines[0])
        if match is None:
            continue
        start = parse_timestamp(match.group(0).split("-->")[0])
        end = parse_timestamp(match.group(0).split("-->")[1])
        text = "\n".join(lines[1:]).strip()
        cues.append(SubtitleCue(index=index, start=start, end=end, text=text))
    return cues


def to_srt(cues: list[SubtitleCue]) -> str:
    """字幕 → SRT 文本（时间戳按顺序重编号）。"""
    blocks: list[str] = []
    for order, cue in enumerate(cues, start=1):
        blocks.append(
            f"{order}\n{format_timestamp(cue.start)} --> {format_timestamp(cue.end)}\n{cue.text.strip()}\n"
        )
    return "\n".join(blocks)


class SubtitleEditor:
    """一条字幕文件的可编辑视图（内存态 + 原子保存）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._cues: list[SubtitleCue] = []
        self.reload()

    # ---- 读取 -----------------------------------------------------------
    def reload(self) -> list[SubtitleCue]:
        try:
            content = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            content = ""
        self._cues = parse_srt(content)
        return self._cues

    @property
    def cues(self) -> list[SubtitleCue]:
        return list(self._cues)

    def __len__(self) -> int:
        return len(self._cues)

    # ---- 编辑 -----------------------------------------------------------
    def set_text(self, position: int, text: str) -> bool:
        if not (0 <= position < len(self._cues)):
            return False
        self._cues[position] = replace(self._cues[position], text=text)
        return True

    def set_timing(self, position: int, start: float, end: float) -> bool:
        if not (0 <= position < len(self._cues)):
            return False
        start = max(0.0, float(start))
        end = max(start + 0.001, float(end))
        self._cues[position] = replace(self._cues[position], start=start, end=end)
        return True

    def shift_timing(self, position: int, delta: float) -> bool:
        """整体平移一条字幕的时间轴（秒，可为负）。"""
        if not (0 <= position < len(self._cues)):
            return False
        cue = self._cues[position]
        return self.set_timing(position, cue.start + delta, cue.end + delta)

    def delete(self, position: int) -> bool:
        if not (0 <= position < len(self._cues)):
            return False
        del self._cues[position]
        return True

    # ---- 保存 -----------------------------------------------------------
    def save(self, target: str | Path | None = None) -> Path:
        """原子写入（先写临时文件再 replace），返回落盘路径。"""
        destination = Path(target) if target is not None else self.path
        destination.parent.mkdir(parents=True, exist_ok=True)
        text = to_srt(self._cues)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(destination.parent),
            prefix=".subedit-", suffix=".tmp", delete=False,
        )
        try:
            with handle as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(handle.name, destination)
        except BaseException:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise
        return destination

    def as_text(self) -> str:
        return to_srt(self._cues)
