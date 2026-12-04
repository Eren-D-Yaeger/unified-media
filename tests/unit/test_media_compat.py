"""下载产物 PR 兼容性检查（缺口 2）单元测试。

全部离线：ffprobe 的输出用假 JSON 注入，**不跑真 ffprobe、不碰网络**。
覆盖三件事：
1. 兼容 / 不兼容判定（含"没检查过 ≠ 兼容"）；
2. 三种修复方案（转封装 / 仅音轨转码 / 重编码）的命令构造；
3. ffprobe 缺失时的降级（不崩），以及**默认不自动转换**。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.downloader import media_compat
from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadOptions
from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    build_ffmpeg_convert_command,
)


def _payload(
    *,
    container: str = "mp4",
    video: str = "h264",
    pix: str = "yuv420p",
    audio: str = "aac",
    rate: str = "48000",
) -> dict:
    return {
        "format": {"format_name": container},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": video,
                "pix_fmt": pix,
                "width": 1920,
                "height": 1080,
            },
            {
                "codec_type": "audio",
                "codec_name": audio,
                "sample_rate": rate,
                "channels": 2,
            },
        ],
    }


class _FakeProbeRunner:
    """假 ffprobe 执行器：只回放预置 JSON，不发命令。"""

    def __init__(self, payload: dict | None = None, *, exit_code: int = 0, tail: str = "") -> None:
        self.payload = payload
        self.exit_code = exit_code
        self.tail = tail
        self.commands: list[list[str]] = []

    def run(self, command, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        self.commands.append(list(command))
        if self.payload is None:
            lines: list[str] = []
        else:
            import json

            lines = json.dumps(self.payload).splitlines()
        return SimpleNamespace(
            exit_code=self.exit_code, lines=lines, stderr_tail=self.tail, cancelled=False
        )


# ---------------------------------------------------------------------------
# 1. 判定
# ---------------------------------------------------------------------------
def test_pr_ready_mp4_is_compatible(tmp_path: Path) -> None:
    probe = media_compat.ProbeResult.from_ffprobe_json(_payload())
    report = media_compat.assess_compatibility(probe)

    assert report.checked is True
    assert report.compatible is True
    assert report.issues == ()
    assert report.plan == media_compat.FIX_NONE
    assert media_compat.compat_action(report) == "none"


def test_mkv_container_only_needs_remux(tmp_path: Path) -> None:
    """编码都能读、只是壳不对 → 转封装（最便宜的那条）。"""
    probe = media_compat.ProbeResult.from_ffprobe_json(_payload(container="matroska,webm"))
    report = media_compat.assess_compatibility(probe)

    assert report.compatible is False
    assert report.issue_fields() == ("container",)
    assert report.plan == media_compat.FIX_REMUX


def test_vp9_or_bad_pix_fmt_needs_reencode() -> None:
    """视频流读不了 → 重编码（容器/音频顺手一起收敛）。"""
    probe = media_compat.ProbeResult.from_ffprobe_json(_payload(video="vp9", pix="yuv420p"))
    assert media_compat.assess_compatibility(probe).plan == media_compat.FIX_REENCODE

    probe_pix = media_compat.ProbeResult.from_ffprobe_json(_payload(pix="yuv444p"))
    report_pix = media_compat.assess_compatibility(probe_pix)
    assert report_pix.plan == media_compat.FIX_REENCODE
    assert "pix_fmt" in report_pix.issue_fields()


def test_bad_audio_sample_rate_needs_audio_only_transcode() -> None:
    """视频能直通，只有音频不行 → 别去重编码视频。"""
    probe = media_compat.ProbeResult.from_ffprobe_json(_payload(rate="96000"))
    report = media_compat.assess_compatibility(probe)

    assert report.issue_fields() == ("audio_sample_rate",)
    assert report.plan == media_compat.FIX_AUDIO


def test_unchecked_file_is_not_treated_as_compatible() -> None:
    """没检查过（ffprobe 缺失 / 解析失败）**不能**算兼容。"""
    report = media_compat.assess_compatibility(None, error="未找到 ffprobe")

    assert report.checked is False
    assert report.compatible is False
    assert report.unknown is True
    text = media_compat.format_compat_report(report, source="a.mp4")
    assert "未找到 ffprobe" in text
    assert "建议动作" in text


# ---------------------------------------------------------------------------
# 2. 三种修复方案的命令
# ---------------------------------------------------------------------------
def test_remux_command_copies_every_stream(tmp_path: Path) -> None:
    source = tmp_path / "in.mkv"
    target = tmp_path / "out.mp4"
    command = media_compat.build_fix_command(source, target, media_compat.FIX_REMUX)

    assert command[command.index("-c") + 1] == "copy"
    assert "-crf" not in command  # 不重编码
    assert command[-1] == str(target)
    assert "-i" in command and command[command.index("-i") + 1] == str(source)


def test_audio_command_copies_video_and_transcodes_audio(tmp_path: Path) -> None:
    source = tmp_path / "in.mp4"
    target = tmp_path / "out.mp4"
    command = media_compat.build_fix_command(source, target, media_compat.FIX_AUDIO)

    assert command[command.index("-c:v") + 1] == "copy"
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-ar") + 1] == "48000"
    assert "-crf" not in command


def test_reencode_command_is_the_existing_convert_command(tmp_path: Path) -> None:
    """重编码不另写一份编码参数——必须复用既有转换命令（否则参数会漂移）。"""
    source = tmp_path / "in.mkv"
    target = tmp_path / "out.mp4"
    command = media_compat.build_fix_command(source, target, media_compat.FIX_REENCODE)

    assert command == build_ffmpeg_convert_command(
        source, target, profile=CONVERT_PROFILE_PR
    )


def test_no_fix_for_none_plan(tmp_path: Path) -> None:
    assert media_compat.build_fix_command(tmp_path / "a.mp4", tmp_path / "b.mp4", media_compat.FIX_NONE) == []


# ---------------------------------------------------------------------------
# 3. ffprobe 探测 / 降级
# ---------------------------------------------------------------------------
def test_probe_media_parses_ffprobe_json(tmp_path: Path) -> None:
    media = tmp_path / "a.mp4"
    media.write_bytes(b"\x00")
    runner = _FakeProbeRunner(_payload())

    outcome = media_compat.probe_media(media, runner=runner, ffprobe=str(media))

    assert outcome.ok is True
    assert outcome.probe is not None
    assert outcome.probe.video_codec == "h264"
    # 命令形状：ffprobe + 我们的 JSON 参数，最后是产物路径
    assert runner.commands[0][1:] == media_compat.probe_json_arguments(media)


def test_missing_ffprobe_degrades_without_crash(tmp_path: Path, monkeypatch) -> None:
    """随包 ffprobe 缺失 + PATH 也没有 → 返回错误说明，**不许抛异常**。"""
    media = tmp_path / "a.mp4"
    media.write_bytes(b"\x00")
    missing = tmp_path / "no-such-dir" / "ffprobe.exe"
    monkeypatch.setattr(media_compat, "probe_available", lambda ffprobe="": "")
    runner = _FakeProbeRunner(_payload())

    outcome = media_compat.probe_media(media, runner=runner, ffprobe=str(missing))

    assert outcome.ok is False
    assert "ffprobe" in outcome.error
    assert runner.commands == []  # 没有可执行文件就一个进程都不起
    report = media_compat.assess_compatibility(outcome.probe, error=outcome.error)
    assert report.unknown is True


def test_probe_failure_exit_code_is_reported_not_raised(tmp_path: Path) -> None:
    media = tmp_path / "broken.mp4"
    media.write_bytes(b"\x00")
    runner = _FakeProbeRunner(None, exit_code=1, tail="Invalid data found when processing input")

    outcome = media_compat.probe_media(media, runner=runner, ffprobe=str(media))

    assert outcome.ok is False
    assert "Invalid data" in outcome.error


# ---------------------------------------------------------------------------
# 4. 默认不自动转换（红线）
# ---------------------------------------------------------------------------
def test_auto_convert_is_off_by_default() -> None:
    assert DownloadOptions(output_dir=Path(".")).auto_convert_incompatible is False

    probe = media_compat.ProbeResult.from_ffprobe_json(_payload(container="matroska,webm"))
    report = media_compat.assess_compatibility(probe)
    # 默认只提示；显式开启才给 convert
    assert media_compat.compat_action(report) == "log"
    assert media_compat.compat_action(report, auto_convert=True) == "convert"
    # 兼容的文件无论开关都无事可做
    ok_report = media_compat.assess_compatibility(
        media_compat.ProbeResult.from_ffprobe_json(_payload())
    )
    assert media_compat.compat_action(ok_report, auto_convert=True) == "none"


def test_service_logs_hint_and_never_converts_by_default(tmp_path: Path) -> None:
    """服务层：不兼容时写中文提示（含建议动作），且**一个修复命令都不跑**。"""
    media = tmp_path / "a.mkv"
    media.write_bytes(b"\x00")

    def _boom():  # pragma: no cover - 只要被调用就说明默认转换被触发了
        raise AssertionError("默认不允许自动转换：不应创建执行器")

    service = DownloaderService(
        runner_factory=_boom,
        compat_prober=lambda path: media_compat.ProbeOutcome(
            probe=media_compat.ProbeResult.from_ffprobe_json(
                _payload(container="matroska,webm")
            )
        ),
    )
    logs: list[str] = []
    service.on_log = lambda task, line: logs.append(str(line))
    task = SimpleNamespace(task_id="t1", options=DownloadOptions(output_dir=tmp_path))

    service._report_compatibility(task, str(media))

    text = "\n".join(logs)
    assert "兼容性检查" in text
    assert "建议动作" in text
    assert "转封装" in text
