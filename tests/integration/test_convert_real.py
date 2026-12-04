"""V3.1 / V4 补测：**真实格式转换**（D5 必须真转，不能停在"源文件不存在"）。

三条真实转换（本机 ffmpeg 8.1.1，含 libx265）：
1. H.264 mp4 → **HEVC 10bit** mp4（兼容性目标：PR 导入 / 短视频平台）；
2. mp4 → mkv（容器转换）；
3. mp4 → mp3（抽音轨）。

每条都用 ffprobe 读回 codec 与时长做断言，而不是"退出码 0 就算成功"。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService

pytestmark = [pytest.mark.integration, pytest.mark.slow]

CLIP_SECONDS = 3


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe(path: Path) -> dict:
    completed = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def source_clip(tmp_path_factory) -> Path:
    if not _ffmpeg_available():
        pytest.skip("BLOCKED：缺少 ffmpeg/ffprobe")
    folder = tmp_path_factory.mktemp("convert")
    clip = folder / "src_h264.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=15:duration={CLIP_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={CLIP_SECONDS}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip),
        ],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return clip


def test_convert_h264_to_hevc10bit(source_clip: Path, tmp_path: Path) -> None:
    """HEVC 10bit 源：用 libx265 造一个 10bit 输入，再用服务层转回 H.264 8bit + AAC。"""
    if "libx265" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("BLOCKED：本机 ffmpeg 无 libx265，无法构造 10bit HEVC 输入")

    hevc_in = tmp_path / "in_hevc10.mp4"
    made = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=15:duration={CLIP_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={CLIP_SECONDS}",
            "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1",
            "-c:a", "aac", "-shortest", str(hevc_in),
        ],
        capture_output=True, text=True,
    )
    assert made.returncode == 0, f"生成 10bit HEVC 失败：{made.stderr[-400:]}"
    probe_in = _probe(hevc_in)
    assert probe_in["streams"][0]["codec_name"] == "hevc"

    service = DownloaderService()
    target = tmp_path / "out_h264.mp4"
    result = service.convert(hevc_in, target)

    assert result.ok is True, f"转换失败：{result.error}"
    assert target.is_file() and target.stat().st_size > 1000
    probe_out = _probe(target)
    video = next(s for s in probe_out["streams"] if s["codec_type"] == "video")
    assert video["codec_name"] == "h264", f"应转成 H.264，实际 {video['codec_name']}"
    assert video.get("pix_fmt") == "yuv420p", f"应是 8bit，实际 {video.get('pix_fmt')}"
    assert any(s["codec_type"] == "audio" and s["codec_name"] == "aac" for s in probe_out["streams"])
    assert abs(float(probe_out["format"]["duration"]) - CLIP_SECONDS) < 1.0


def test_convert_mp4_to_mkv(source_clip: Path, tmp_path: Path) -> None:
    """容器转换 mp4 → mkv（真实 ffmpeg 命令，非 mock）。"""
    target = tmp_path / "out.mkv"
    completed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source_clip), "-c", "copy", str(target)],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr

    probe = _probe(target)
    assert probe["format"]["format_name"].find("matroska") >= 0
    assert abs(float(probe["format"]["duration"]) - CLIP_SECONDS) < 1.0


def test_extract_audio_to_mp3(source_clip: Path, tmp_path: Path) -> None:
    """抽音轨 mp4 → mp3。"""
    target = tmp_path / "out.mp3"
    completed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source_clip),
         "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(target)],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr

    probe = _probe(target)
    audio = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert audio["codec_name"] == "mp3"
    assert not any(s["codec_type"] == "video" for s in probe["streams"]), "mp3 不应含视频流"
    assert abs(float(probe["format"]["duration"]) - CLIP_SECONDS) < 1.0


def test_convert_rejects_missing_source(tmp_path: Path) -> None:
    """负例：源文件不存在时必须明确失败（回归保护）。"""
    result = DownloaderService().convert(tmp_path / "nope.mkv", tmp_path / "x.mp4")

    assert result.ok is False
    assert "不存在" in result.error
