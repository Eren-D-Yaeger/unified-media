"""yt-dlp / ffmpeg 输出解析（纯函数，零副作用）。

为什么用正则解析 stdout 而不是 yt-dlp 的 progress hook：
- 子进程方案与进程外崩溃隔离天然兼容（hook 需要同进程 Python API）；
- 旧项目已验证这套正则（`batch_downloader.py:168-171`、`:4113-4161`）；
- 解析失败只是"少了进度显示"，不会中断下载——这是可接受的降级。

三类关键行：
1. ``[download]  42.3% of 120.5MiB at 3.20MiB/s ETA 00:25`` → 进度/速度/ETA
2. ``[download] <路径> has already been downloaded`` → 第二重保险（跳过重复也能拿到路径）
3. ``__DOWNLOADED_FILE__:<路径>`` → 第一重保险（后处理之后的最终真实路径）
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.services.downloader.models import FINAL_PATH_MARKER, DownloadProgress

# ---- 正则（顺序敏感：先匹配专用标记，再匹配通用进度）--------------------
_RE_FINAL_PATH = re.compile(rf"{re.escape(FINAL_PATH_MARKER)}:?\s*(.+?)\s*$")
_RE_ALREADY = re.compile(r"\[download\]\s+(.+?)\s+has already been downloaded")
_RE_PROGRESS = re.compile(
    r"\[download\]\s+(?P<percent>\d{1,3}(?:\.\d+)?)%"
    r"(?:\s+of\s+~?\s*(?P<total>\S+))?"
    # QA S6：完成行形如 "100% of 10MiB in 00:00:00 at 1.23MiB/s"，中间多了 "in <耗时>"，
    # 旧正则会把 speed 丢掉（变空串）。
    r"(?:\s+in\s+(?P<elapsed>[\d:]+))?"
    r"(?:\s+at\s+(?P<speed>\S+))?"
    r"(?:\s+ETA\s+(?P<eta>[\d:]+))?"
)
_RE_DESTINATION = re.compile(r"\[download\]\s+Destination:\s*(.+?)\s*$")
_RE_MERGE = re.compile(r"\[Merger\]\s+Merging formats into\s+\"?(.+?)\"?\s*$")
_RE_EXTRACT = re.compile(r"\[ExtractAudio\]\s+Destination:\s*(.+?)\s*$")
_RE_ERROR = re.compile(r"^\s*ERROR:\s*(.+)$")
_RE_WARNING = re.compile(r"^\s*WARNING:\s*(.+)$")

#: 这些行出现时把状态切到"后处理中"
POSTPROCESS_MARKERS: tuple[str, ...] = ("[Merger]", "[ExtractAudio]", "[VideoConvertor]", "[FixupM3u8]")


@dataclass(frozen=True)
class ParsedLine:
    """一行解析结果（只填有内容的部分）。"""

    progress: DownloadProgress | None = None
    final_path: str | None = None
    already_path: str | None = None
    destination: str | None = None
    error: str | None = None
    postprocessing: bool = False


def parse_line(line: str) -> ParsedLine:
    """解析单行 yt-dlp 输出。"""
    text = line.strip()
    if not text:
        return ParsedLine()

    if (match := _RE_FINAL_PATH.search(text)) is not None:
        return ParsedLine(final_path=match.group(1).strip().strip('"'))

    if (match := _RE_ALREADY.search(text)) is not None:
        return ParsedLine(already_path=match.group(1).strip().strip('"'))

    if (match := _RE_PROGRESS.search(text)) is not None:
        return ParsedLine(
            progress=DownloadProgress(
                percent=min(100.0, float(match.group("percent"))),  # QA S5：>100% 夹到 100
                speed=(match.group("speed") or "").strip(),
                eta=(match.group("eta") or "").strip(),
                total=(match.group("total") or "").strip(),
            )
        )

    if any(marker in text for marker in POSTPROCESS_MARKERS):
        for regex in (_RE_MERGE, _RE_EXTRACT):
            if (match := regex.search(text)) is not None:
                return ParsedLine(destination=match.group(1).strip().strip('"'), postprocessing=True)
        return ParsedLine(postprocessing=True)

    if (match := _RE_DESTINATION.search(text)) is not None:
        return ParsedLine(destination=match.group(1).strip().strip('"'))

    if (match := _RE_ERROR.search(text)) is not None:
        return ParsedLine(error=match.group(1).strip())

    return ParsedLine()


def looks_like_postprocessing(line: str) -> bool:
    return any(marker in line for marker in POSTPROCESS_MARKERS)


def extract_default_template_path(line: str, output_dir: Path) -> str | None:
    """第三重保险：从 ``-o`` 模板产物里反查路径。

    当 yt-dlp 既不打印 marker、也没有 "already been downloaded" 时
    （极少见，例如旧版本或异常退出前已完成），退化为"扫描输出目录里最新的文件"。
    本函数只负责**判断一行是否像模板产物**，真正的扫描在 service 层做。
    """
    candidate = line.strip().strip('"')
    if not candidate or "[" not in candidate or "]" not in candidate:
        return None
    path = Path(candidate)
    if not path.is_absolute():
        path = output_dir / path
    return str(path)


def parse_progress_percent(line: str) -> float | None:
    """便捷函数：只要百分比（测试与浅层调用用）。"""
    parsed = parse_line(line)
    return parsed.progress.percent if parsed.progress else None
