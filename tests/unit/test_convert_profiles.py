"""转换目标（PR 兼容 / 短视频上传）单元测试。

两条硬要求：
1. 默认目标逐字不变（升级后老用户看到的命令与 1.5.2 完全一致）；
2. 新目标带上 H.264 8bit yuv420p + 显式 SDR（bt709）+ AAC。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    CONVERT_PROFILE_SHORTVIDEO,
    build_ffmpeg_convert_command,
    normalize_convert_profile,
)


def test_shortvideo_command_has_h264_yuv420p_sdr_aac(tmp_path: Path) -> None:
    command = build_ffmpeg_convert_command(
        tmp_path / "in.mkv", tmp_path / "out.mp4", profile=CONVERT_PROFILE_SHORTVIDEO
    )

    assert "-c:v" in command and "libx264" in command
    assert "-pix_fmt" in command and "yuv420p" in command
    # SDR：显式 bt709（否则 ffmpeg 会把源里的 HDR 元数据带进输出）
    assert command.count("bt709") == 3
    for option in ("-color_primaries", "-color_trc", "-colorspace"):
        index = command.index(option)
        assert command[index + 1] == "bt709"
    assert "-c:a" in command and "aac" in command
    assert command[-1] == str(tmp_path / "out.mp4")


def test_default_profile_command_is_byte_identical(tmp_path: Path) -> None:
    """默认路径必须与 1.5.2 的命令逐 token 相同。"""
    source = tmp_path / "in.mkv"
    target = tmp_path / "out.mp4"
    expected = [
        "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
        "-c:v", "libx264", "-crf", "20", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(target),
    ]

    default_command = build_ffmpeg_convert_command(source, target)
    explicit_pr = build_ffmpeg_convert_command(
        source, target, profile=CONVERT_PROFILE_PR
    )

    assert default_command[1:] == expected
    assert explicit_pr[1:] == expected
    # 默认目标不带 SDR 标签（1.5.2 就没带）
    assert "-color_primaries" not in default_command


def test_profile_aliases_normalize() -> None:
    assert normalize_convert_profile(None) == CONVERT_PROFILE_PR
    assert normalize_convert_profile("") == CONVERT_PROFILE_PR
    assert normalize_convert_profile("PR") == CONVERT_PROFILE_PR
    assert normalize_convert_profile("short-video") == CONVERT_PROFILE_SHORTVIDEO
    assert normalize_convert_profile("SV") == CONVERT_PROFILE_SHORTVIDEO


def test_unknown_profile_raises() -> None:
    with pytest.raises(ValueError):
        build_ffmpeg_convert_command("a.mkv", "b.mp4", profile="webm")


class _RecordingRunner:
    """记录命令并"产出"目标文件的假执行器。"""

    def __init__(self, target: Path) -> None:
        self.target = target
        self.commands: list[list[str]] = []

    def run(self, command, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        self.commands.append(list(command))
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_bytes(b"\x00")
        return ProcessOutcome(exit_code=0)

    def cancel(self) -> None:  # pragma: no cover
        pass


def test_downloader_convert_passes_profile_through(tmp_path: Path) -> None:
    """服务层的 ``convert(**kwargs)`` 真的把 profile 送到命令里。"""
    source = tmp_path / "in.mkv"
    source.write_bytes(b"\x00")
    target = tmp_path / "out.mp4"
    runner = _RecordingRunner(target)
    service = DownloaderService(runner_factory=lambda: runner)

    result = service.convert(source, target, profile="shortvideo")

    assert result.ok is True
    assert len(runner.commands) == 1
    command = runner.commands[0]
    assert "bt709" in command
    assert command[command.index("-pix_fmt") + 1] == "yuv420p"


# ---------------------------------------------------------------------------
# CLI：``--convert-profile`` 必须真的把目标送到命令里（以前 CLI 只能产出 PR）
# ---------------------------------------------------------------------------
def _cli_logger():
    import logging

    return logging.getLogger("test.convert.cli")


class _RecordingCliService:
    """记录 ``convert`` 的 kwargs，并"产出"目标文件。"""

    def __init__(self, target: Path) -> None:
        self.target = target
        self.kwargs: dict[str, object] = {}
        self.called = 0

    def convert(self, source, dest, **kw):  # noqa: ANN001, ANN003
        self.called += 1
        self.kwargs = dict(kw)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"z" * 7)
        from types import SimpleNamespace

        return SimpleNamespace(ok=True, final_path=str(dest), error="")


def test_cli_parser_convert_profile_defaults_to_pr() -> None:
    """不传 ``--convert-profile`` 时必须是 ``pr``（默认行为不许变）。"""
    from app import main as cli

    args = cli.build_parser().parse_args(["--convert", "in.mp4", "--convert-out", "out.mp4"])
    assert args.convert_profile == CONVERT_PROFILE_PR == "pr"


def test_cli_convert_forwards_shortvideo_profile(tmp_path: Path, monkeypatch) -> None:
    """``--convert-profile shortvideo`` → ``service.convert(profile=...)"`` → 命令含 bt709。"""
    from app import main as cli
    from app.services.downloader import download_service as ds

    source = tmp_path / "in.mkv"
    source.write_bytes(b"\x00")
    target = tmp_path / "out.mp4"
    recorder = _RecordingCliService(target)
    monkeypatch.setattr(ds, "DownloaderService", lambda *a, **k: recorder)

    code = cli._run_cli_convert(
        str(source), str(target), logger=_cli_logger(), profile=CONVERT_PROFILE_SHORTVIDEO
    )

    assert code == 0
    assert recorder.called == 1
    assert recorder.kwargs["profile"] == CONVERT_PROFILE_SHORTVIDEO
    command = build_ffmpeg_convert_command(source, target, **recorder.kwargs)
    assert command.count("bt709") == 3


def test_cli_convert_without_profile_keeps_pr_command_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    """不传 profile：服务收到 ``pr``，产出的命令与 1.5.2 逐 token 相同。"""
    from app import main as cli
    from app.services.downloader import download_service as ds

    source = tmp_path / "in.mkv"
    source.write_bytes(b"\x00")
    target = tmp_path / "out.mp4"
    recorder = _RecordingCliService(target)
    monkeypatch.setattr(ds, "DownloaderService", lambda *a, **k: recorder)

    code = cli._run_cli_convert(str(source), str(target), logger=_cli_logger())

    assert code == 0
    assert recorder.kwargs["profile"] == CONVERT_PROFILE_PR
    command = build_ffmpeg_convert_command(source, target, **recorder.kwargs)
    assert command[1:] == [
        "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
        "-c:v", "libx264", "-crf", "20", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(target),
    ]
    assert "-color_primaries" not in command
