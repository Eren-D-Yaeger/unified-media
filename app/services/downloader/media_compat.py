"""下载产物的 PR 兼容性检查 + **最小**修复方案（默认只检查，不自动转）。

来源与边界
----------
上游 ``youtube-batch-downloader`` 的 ``media_pipeline.py`` 的
``is_pr_video_compatible`` / ``plan_processing`` 干的就是这件事：读 ffprobe 结果，
判断"这个文件 PR 能不能直接打开"，能就放着，不能就给一条**具体**的修复动作。
本项目此前下载完成即结束，没有任何产物检查——用户把文件拖进 PR 才发现导入失败。

这里只移植**判定 + 命令构造**，不做"下完自动全量重编码"：
- 默认行为：检查 + 中文日志提示（含建议动作），**文件一个字节都不动**；
- 自动修复必须显式开启（``DownloadOptions.auto_convert_incompatible=True``
  或调用方显式传入），见 :func:`compat_action`。

三种修复方案（按代价从低到高，命中哪条就用哪条）
------------------------------------------------
======== ================================================ ==========================
plan     触发条件                                          命令要点
======== ================================================ ==========================
remux    容器不对，但视频/音频编码都 PR 能读               ``-c copy``，只换壳
audio    视频没问题，音频编码或采样率不行                 ``-c:v copy`` + 音频转 AAC 48k
reencode 视频编码 / 像素格式不对（PR 读不了）             走 ``-crf`` 重编码（=现有转换）
======== ================================================ ==========================

**判定口径是启发式**，依据是 PR 常见导入限制，不是 Adobe 官方白名单：
- 视频编码只认 ``h264`` / ``hevc``；
- 像素格式要非 full-range 的 4:2:0 / 4:2:2（``yuv420p`` / ``yuv422p`` / 10bit 变体 /
  ``nv12``）；``yuv444p``、``yuvj420p``（JPEG full-range）、``rgb24``、``gbrp``
  这类 PR 要么不认、要么预览出问题；
- 音频只认 ``aac`` / ``mp3`` / ``pcm_s16le`` / ``pcm_s24le`` / ``alac``，采样率
  44.1k / 48k（96k 以上 PR 能读但时间线容易出怪问题，统一压到 48k 更稳）；
- 容器要 ``mp4`` / ``mov``（``mkv`` / ``webm`` / ``flv`` PR 直接不认）。

误判的代价是**多转一次**（慢），漏判的代价是**用户导入失败**（PR 里才发现）。
所以宁可从保守一侧判：拿不准的编码当"不兼容"。
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    build_ffmpeg_convert_command,
)

__all__ = [
    "FIX_NONE",
    "FIX_REMUX",
    "FIX_AUDIO",
    "FIX_REENCODE",
    "PLAN_LABELS",
    "PR_AUDIO_CODECS",
    "PR_CONTAINERS",
    "PR_SAFE_PIX_FMTS",
    "PR_SAMPLE_RATES",
    "PR_VIDEO_CODECS",
    "CompatIssue",
    "CompatReport",
    "ProbeOutcome",
    "ProbeResult",
    "assess_compatibility",
    "build_fix_command",
    "compat_action",
    "format_compat_report",
    "probe_media",
    "probe_available",
]

# ---------------------------------------------------------------------------
# 判定表（改这里等于改口径，测试里有用例逐项钉住）
# ---------------------------------------------------------------------------
FIX_NONE: str = "none"
FIX_REMUX: str = "remux"
FIX_AUDIO: str = "audio"
FIX_REENCODE: str = "reencode"

PLAN_LABELS: dict[str, str] = {
    FIX_NONE: "无需处理",
    FIX_REMUX: "转封装（换壳，不重编码）",
    FIX_AUDIO: "仅音轨转码（视频流直接复制）",
    FIX_REENCODE: "视频重编码（PR 读不了当前编码/像素格式）",
}

#: PR 能直接导入的容器
PR_CONTAINERS: frozenset[str] = frozenset({"mp4", "mov", "m4v"})
#: PR 能直接解码的视频编码
PR_VIDEO_CODECS: frozenset[str] = frozenset({"h264", "hevc"})
#: PR 能直接吃的像素格式（非 full-range 的 4:2:0 / 4:2:2 + nv12/p010）。
#: **故意不放 4:4:4**（``yuv444p`` / ``yuv444p10le``）：H.264/HEVC 的 4:4:4 走的是
#: High 4:4:4 Predictive，多数硬件解码器不支持，PR 上表现为"能导入但预览黑屏/花屏"。
#: 误判成不兼容的代价是多转一次（慢），漏判的代价是用户到 PR 里才发现 → 取保守。
PR_SAFE_PIX_FMTS: frozenset[str] = frozenset(
    {
        "yuv420p",
        "yuv422p",
        "yuv420p10le",
        "yuv422p10le",
        "nv12",
        "p010le",
    }
)
#: PR 音频编码
PR_AUDIO_CODECS: frozenset[str] = frozenset(
    {"aac", "mp3", "pcm_s16le", "pcm_s24le", "alac"}
)
#: 统一收敛到的采样率（PR 时间线最稳的两个）
PR_SAMPLE_RATES: frozenset[int] = frozenset({44100, 48000})

#: remux / audio 都输出 mp4
FIX_OUTPUT_SUFFIX: str = ".mp4"


# ---------------------------------------------------------------------------
# ffprobe 结果
# ---------------------------------------------------------------------------
def _as_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class ProbeResult:
    """从 ffprobe JSON 抽出来的、判定真正用到的那几个字段。"""

    container: str = ""
    video_codec: str = ""
    pix_fmt: str = ""
    width: int = 0
    height: int = 0
    audio_codec: str = ""
    audio_sample_rate: int = 0
    audio_channels: int = 0
    has_video: bool = False
    has_audio: bool = False
    #: 原始 ``format.format_name``（"mov,mp4,m4a,…"），排查时比归一化后的更有用
    format_name: str = ""

    @classmethod
    def from_ffprobe_json(cls, payload: Any) -> "ProbeResult":
        """把 ``ffprobe -print_format json`` 的 dict 归一化。

        只读第一个 video 流与第一个 audio 流：一条产物出现多音轨时，PR 对首轨
        的判定决定它"能不能打开"，其余轨道不影响这个结论。
        """
        if not isinstance(payload, dict):
            return cls()
        fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
        format_name = str(fmt.get("format_name") or "").strip()
        streams = payload.get("streams")
        video: dict[str, Any] = {}
        audio: dict[str, Any] = {}
        if isinstance(streams, list):
            for stream in streams:
                if not isinstance(stream, dict):
                    continue
                kind = str(stream.get("codec_type") or "").strip()
                if kind == "video" and not video:
                    video = stream
                elif kind == "audio" and not audio:
                    audio = stream
        return cls(
            container=_container_of(format_name),
            video_codec=str(video.get("codec_name") or "").strip(),
            pix_fmt=str(video.get("pix_fmt") or "").strip(),
            width=_as_int(video.get("width")),
            height=_as_int(video.get("height")),
            audio_codec=str(audio.get("codec_name") or "").strip(),
            audio_sample_rate=_as_int(audio.get("sample_rate")),
            audio_channels=_as_int(audio.get("channels")),
            has_video=bool(video),
            has_audio=bool(audio),
            format_name=format_name,
        )


def _container_of(format_name: str) -> str:
    """``format_name`` → 归一化容器名。

    ffprobe 给的是**逗号分隔的一族**名字（``"mov,mp4,m4a,3gp,3g2,mj2"``），
    不是一个确定值——所以"命中 mp4/mov 任一个就算 MP4 系"，这也是 PR 的看法。
    """
    tokens = [token.strip().casefold() for token in str(format_name or "").split(",")]
    tokens = [token for token in tokens if token]
    if not tokens:
        return ""
    for candidate in ("mp4", "mov", "m4v"):
        if candidate in tokens:
            return candidate
    return tokens[0]


@dataclass(frozen=True)
class ProbeOutcome:
    """探测结果：成功时 ``probe`` 有值，失败时 ``error`` 是中文原因（不抛异常）。"""

    probe: ProbeResult | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.probe is not None


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CompatIssue:
    """一条不兼容：哪个字段、实际是什么、要什么、说人话。"""

    field: str
    actual: str
    wanted: str
    message: str


@dataclass(frozen=True)
class CompatReport:
    """一次兼容性评估的完整结论（UI/日志只读这一个对象）。"""

    probe: ProbeResult | None = None
    issues: tuple[CompatIssue, ...] = ()
    plan: str = FIX_NONE
    #: 为什么给这个方案（不含"建议动作"，那是 :func:`format_compat_report` 的事）
    reason: str = ""
    #: 是否真的检查过（ffprobe 缺失 / 解析失败时为 False）
    checked: bool = False
    error: str = ""

    @property
    def compatible(self) -> bool:
        """只有"检查过且没问题"才算兼容——没检查过**不能**当成兼容。"""
        return self.checked and not self.issues

    @property
    def unknown(self) -> bool:
        return not self.checked

    def issue_fields(self) -> tuple[str, ...]:
        return tuple(issue.field for issue in self.issues)


def assess_compatibility(
    probe: ProbeResult | None, *, error: str = ""
) -> CompatReport:
    """判定兼容性并给出修复方案（纯函数，不碰文件系统/子进程）。"""
    if probe is None:
        return CompatReport(plan=FIX_NONE, checked=False, error=error or "无法探测该文件")

    issues: list[CompatIssue] = []

    if probe.container and probe.container.casefold() not in PR_CONTAINERS:
        issues.append(
            CompatIssue(
                field="container",
                actual=probe.container,
                wanted="mp4/mov",
                message=f"容器是 {probe.container}，PR 不认（需要 mp4/mov）",
            )
        )

    if probe.has_video:
        codec = probe.video_codec.casefold()
        if codec and codec not in PR_VIDEO_CODECS:
            issues.append(
                CompatIssue(
                    field="video_codec",
                    actual=probe.video_codec,
                    wanted="h264/hevc",
                    message=f"视频编码是 {probe.video_codec}，PR 不能直接解码（需要 h264/hevc）",
                )
            )
        pix = probe.pix_fmt.casefold()
        if pix and pix not in PR_SAFE_PIX_FMTS:
            issues.append(
                CompatIssue(
                    field="pix_fmt",
                    actual=probe.pix_fmt,
                    wanted="yuv420p/yuv422p（含 10bit）/nv12",
                    message=f"像素格式是 {probe.pix_fmt}，PR 导入会失败或预览异常",
                )
            )
    elif probe.container:
        # 没视频流（纯音频 / 解析不全）：不当作"视频不兼容"，交给容器判定
        pass

    if probe.has_audio:
        acodec = probe.audio_codec.casefold()
        if acodec and acodec not in PR_AUDIO_CODECS:
            issues.append(
                CompatIssue(
                    field="audio_codec",
                    actual=probe.audio_codec,
                    wanted="aac/mp3/pcm/alac",
                    message=f"音频编码是 {probe.audio_codec}，PR 不能直接读（需要 aac/mp3/pcm）",
                )
            )
        rate = int(probe.audio_sample_rate or 0)
        if rate and rate not in PR_SAMPLE_RATES:
            issues.append(
                CompatIssue(
                    field="audio_sample_rate",
                    actual=str(rate),
                    wanted="44100/48000",
                    message=f"音频采样率是 {rate} Hz，建议统一到 48000",
                )
            )

    fields = {issue.field for issue in issues}
    video_broken = bool(fields & {"video_codec", "pix_fmt"})
    audio_broken = bool(fields & {"audio_codec", "audio_sample_rate"})

    if not issues:
        plan = FIX_NONE
        reason = "编码/容器/音频都在 PR 可直接导入的范围内"
    elif video_broken:
        # 视频流必须重编码；顺带把容器与音频一起收敛，不做两遍
        plan = FIX_REENCODE
        reason = "视频流本身 PR 读不了，只能重编码（容器与音频一并收敛）"
    elif audio_broken:
        plan = FIX_AUDIO
        reason = "视频流可以直通，只有音频需要转码"
    else:
        plan = FIX_REMUX
        reason = "编码都能读，只是容器不对，转封装即可（秒级、无损）"
    return CompatReport(
        probe=probe, issues=tuple(issues), plan=plan, reason=reason, checked=True
    )


# ---------------------------------------------------------------------------
# 修复命令
# ---------------------------------------------------------------------------
def build_fix_command(
    source: str | Path, target: str | Path, plan: str
) -> list[str]:
    """按 plan 构造 ffmpeg 命令；``FIX_NONE`` 返回空列表（**不产出命令**）。"""
    from app.bootstrap import resources  # 局部导入：模块层不绑死打包路径

    if plan == FIX_NONE:
        return []
    if plan == FIX_REENCODE:
        # 复用既有转换命令（profile=pr），不另写一份编码参数——
        # 两处各写一份 crf/preset 迟早会漂移。
        return build_ffmpeg_convert_command(source, target, profile=CONVERT_PROFILE_PR)

    head = [resources.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    tail = ["-movflags", "+faststart", str(target)]
    if plan == FIX_REMUX:
        return [*head, "-c", "copy", *tail]
    if plan == FIX_AUDIO:
        return [
            *head,
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            *tail,
        ]
    raise ValueError(f"未知的修复方案：{plan!r}")


def default_fix_target(source: str | Path) -> Path:
    """默认修复产物名：``<stem>_pr.mp4``（与「格式转换」页签同一命名规则）。"""
    path = Path(source)
    return path.with_name(path.stem + "_pr" + FIX_OUTPUT_SUFFIX)


# ---------------------------------------------------------------------------
# 探测（ffprobe）
# ---------------------------------------------------------------------------
def probe_available(ffprobe: str = "") -> str:
    """返回可用的 ffprobe 路径；不可用返回空串（**不抛异常、不联网**）。"""
    exe = str(ffprobe or "").strip()
    if not exe:
        try:
            from app.bootstrap import resources

            exe = str(resources.ffprobe_path() or "")
        except Exception:  # noqa: BLE001 - 资源层异常等价于"没有 ffprobe"
            return ""
    if not exe:
        return ""
    candidate = Path(exe)
    if candidate.is_file():
        return str(candidate)
    # ``resources.ffprobe_path()`` 找不到随包文件时会退化成裸名 "ffprobe"，
    # 那时只能看 PATH——这一步是纯字符串查找，不起进程。
    if os.sep not in exe and (os.altsep is None or os.altsep not in exe):
        found = shutil.which(exe)
        if found:
            return found
    return ""


def probe_json_arguments(path: str | Path) -> list[str]:
    """ffprobe 的 JSON 参数（单独一个函数，测试要逐 token 对）。"""
    return [
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]


def probe_media(
    path: str | Path,
    *,
    runner: Any | None = None,
    ffprobe: str = "",
) -> ProbeOutcome:
    """读 ffprobe 结果。**任何失败都变成 ``error`` 中文说明，绝不抛异常**。

    Args:
        runner: 执行器（``ProcessRunner`` 或测试替身）；None 时自建一个。
        ffprobe: 显式 ffprobe 路径（默认走 ``resources.ffprobe_path()``）。
    """
    target = Path(path)
    if not target.is_file():
        return ProbeOutcome(error=f"产物不存在：{target}")
    exe = probe_available(ffprobe)
    if not exe:
        # 降级而不是崩：调用方拿到 checked=False，只落一条 WARNING。
        return ProbeOutcome(
            error="未找到 ffprobe（随包 bin\\ffprobe.exe 缺失，且系统 PATH 里也没有）"
        )
    if runner is None:
        from app.services.downloader.process_runner import ProcessRunner

        runner = ProcessRunner()
    try:
        outcome = runner.run([exe, *probe_json_arguments(target)])
    except Exception as exc:  # noqa: BLE001 - 执行器异常不许把下载完成态搞崩
        return ProbeOutcome(error=f"ffprobe 启动失败：{type(exc).__name__}: {exc}")
    if int(getattr(outcome, "exit_code", -1)) != 0:
        tail = str(getattr(outcome, "stderr_tail", "") or "").strip().splitlines()
        detail = tail[-1][:200] if tail else f"退出码 {getattr(outcome, 'exit_code', '?')}"
        return ProbeOutcome(error=f"ffprobe 无法解析该文件：{detail}")
    text = "\n".join(str(line) for line in (getattr(outcome, "lines", None) or []))
    if not text.strip():
        return ProbeOutcome(error="ffprobe 没有输出（可能不是媒体文件）")
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        return ProbeOutcome(error=f"ffprobe 输出不是合法 JSON：{exc}")
    produce = ProbeResult.from_ffprobe_json(payload)
    if not produce.format_name and not produce.has_video and not produce.has_audio:
        return ProbeOutcome(error="ffprobe 没有读到任何流（文件可能损坏）")
    return ProbeOutcome(probe=produce)


# ---------------------------------------------------------------------------
# 呈现 / 开关
# ---------------------------------------------------------------------------
def compat_action(report: CompatReport, *, auto_convert: bool = False) -> str:
    """统一出口决定"只提示"还是"真去修"。

    默认 ``auto_convert=False`` → 永远 ``"log"``：检查只落日志，**不动用户文件**。
    自动修复必须由调用方显式开启（设置项 / ``DownloadOptions`` 字段）。
    """
    if not report.checked or report.compatible or report.plan == FIX_NONE:
        return "none"
    return "convert" if auto_convert else "log"


def format_compat_report(
    report: CompatReport, *, source: str | Path = "", fix_target: str | Path = ""
) -> str:
    """人读的中文日志块（含"建议动作"，不许静默）。"""
    lines: list[str] = []
    name = Path(source).name if source else "该文件"
    if report.unknown:
        lines.append(f"兼容性检查未完成：{report.error or '原因未知'}")
        lines.append("  建议动作：安装随包 ffprobe 或确认 `bin\\ffprobe.exe` 存在后再检查。")
        return "\n".join(lines)
    if report.compatible:
        lines.append(f"兼容性检查：{name} 可被 PR 直接导入，无需处理")
        return "\n".join(lines)

    lines.append(f"兼容性检查：{name} 有 {len(report.issues)} 项问题，PR 可能无法正常导入")
    for issue in report.issues:
        lines.append(f"  - [{issue.field}] {issue.message}")
    plan_label = PLAN_LABELS.get(report.plan, report.plan)
    lines.append(f"建议动作：{plan_label} —— {report.reason}")
    target_text = str(fix_target or default_fix_target(source) if source else "")
    if report.plan != FIX_NONE and target_text:
        command = build_fix_command(source, target_text, report.plan)
        if command:
            from app.services.downloader.ytdlp_commands import sums_to_command

            lines.append(f"  可复制执行：{sums_to_command(command)}")
    lines.append("  （本程序默认只提示、不自动转换；需要自动修复请在设置里显式开启）")
    return "\n".join(lines)
