"""G1–G6 缺口回归：课程 origin / --no-playlist / Referer / 课程语义字段。

这 6 条缺口在勘察文档 §15.2 已逐条核实，本文件把它们钉成可执行断言，
防止未来重构把课程能力悄悄退回 1.0 的行为。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.download_service import (
    TOPIC_DOWNLOAD_COMPLETED,
    DownloaderService,
)
from app.services.downloader.models import (
    OUTPUT_TEMPLATE,
    DownloadKind,
    DownloadOptions,
    DownloadResult,
)
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.xiaoe_service import (
    COURSE_OUTPUT_TEMPLATE,
    DEFAULT_SPEED_LABEL,
    SPEED_PRESETS,
    XiaoeOptions,
)
from app.services.downloader.ytdlp_commands import build_download_command
from app.services.events.event_bus import EventBus
from app.services.library.media_library import (
    ORIGIN_COURSE,
    ORIGIN_IMAGE,
    ORIGIN_VIDEO,
    MediaLibraryService,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# G1：课程产物必须记成 origin=course
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (DownloadKind.COURSE, ORIGIN_COURSE),
        (DownloadKind.IMAGE, ORIGIN_IMAGE),
        (DownloadKind.VIDEO, ORIGIN_VIDEO),
        (DownloadKind.PROFILE, ORIGIN_VIDEO),
        (DownloadKind.PLAYLIST, ORIGIN_VIDEO),
        (DownloadKind.CONVERT, ORIGIN_VIDEO),
        (None, ORIGIN_VIDEO),
    ],
)
def test_origin_for_kind(kind, expected: str) -> None:  # noqa: ANN001
    assert DownloaderService.origin_for_kind(kind) == expected


class _Runner:
    """一次性假 runner：造出目标文件并打印最终路径标记。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def cancel(self) -> None:
        pass

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001, ANN201
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"media")
        lines = [f"__DOWNLOADED_FILE__:{self.path}"]
        if on_line is not None:
            for line in lines:
                on_line(line)
        return ProcessOutcome(exit_code=0, lines=lines)


def test_completed_event_carries_course_origin(tmp_path: Path) -> None:
    clip = tmp_path / "01.第1讲.mp4"
    bus = EventBus()
    payloads: list[dict] = []
    bus.subscribe(TOPIC_DOWNLOAD_COMPLETED, lambda topic, payload: payloads.append(payload))
    service = DownloaderService(event_bus=bus, runner_factory=lambda: _Runner(clip))

    options = DownloadOptions(output_dir=tmp_path, kind=DownloadKind.COURSE).normalized()
    service.submit("https://cdn/a.m3u8", options, kind=DownloadKind.COURSE, title="01.第1讲")
    assert service.wait(10) is True

    assert payloads and payloads[-1]["origin"] == ORIGIN_COURSE
    service.shutdown(timeout=1.0)


def test_media_library_passes_course_origin_through(tmp_path: Path) -> None:
    library = MediaLibraryService(tmp_path / "library.db")
    media = tmp_path / "01.第1讲.mp4"
    media.write_bytes(b"x" * 64)

    item = library.on_download_completed(
        {"final_path": str(media), "url": "https://cdn/a.m3u8", "origin": ORIGIN_COURSE, "title": "第1讲"}
    )
    assert item is not None and item.origin == ORIGIN_COURSE

    # 未知 origin 仍回落到 video（不因新增值而破旧行为）
    other = tmp_path / "other.mp4"
    other.write_bytes(b"x")
    fallback = library.on_download_completed({"final_path": str(other), "origin": "mystery"})
    assert fallback is not None and fallback.origin == ORIGIN_VIDEO
    library.close()


# ---------------------------------------------------------------------------
# G3：COURSE 必须 --no-playlist（m3u8 不能被当成多档位播放列表）
# ---------------------------------------------------------------------------
def test_course_command_uses_no_playlist(tmp_path: Path) -> None:
    options = DownloadOptions(output_dir=tmp_path, kind=DownloadKind.COURSE).normalized()
    command = build_download_command("https://cdn/a.m3u8", options)
    assert "--no-playlist" in command
    assert "--yes-playlist" not in command


@pytest.mark.parametrize("kind", [DownloadKind.PROFILE, DownloadKind.PLAYLIST])
def test_profile_and_playlist_keep_yes_playlist(kind, tmp_path: Path) -> None:  # noqa: ANN001
    options = DownloadOptions(output_dir=tmp_path, kind=kind, playlist_limit=5).normalized()
    command = build_download_command("https://example.com/list", options)
    assert "--yes-playlist" in command
    assert "--playlist-end" in command


def test_video_command_uses_no_playlist(tmp_path: Path) -> None:
    options = DownloadOptions(output_dir=tmp_path, kind=DownloadKind.VIDEO).normalized()
    assert "--no-playlist" in build_download_command("https://example.com/v", options)


# ---------------------------------------------------------------------------
# G4：DownloadOptions.referer → --referer
# ---------------------------------------------------------------------------
def test_referer_is_emitted(tmp_path: Path) -> None:
    options = DownloadOptions(
        output_dir=tmp_path, kind=DownloadKind.COURSE, referer="https://xet.example.cn/"
    ).normalized()
    command = build_download_command("https://cdn/a.m3u8", options)
    assert "--referer" in command
    assert command[command.index("--referer") + 1] == "https://xet.example.cn/"


def test_referer_absent_by_default(tmp_path: Path) -> None:
    options = DownloadOptions(output_dir=tmp_path, kind=DownloadKind.VIDEO).normalized()
    assert "--referer" not in build_download_command("https://example.com/v", options)


def test_output_template_override(tmp_path: Path) -> None:
    """课程用「序号.标题.mp4」，不带 [%(id)s] 后缀（§9.5 文件名规则）。"""
    options = DownloadOptions(
        output_dir=tmp_path, kind=DownloadKind.COURSE, output_template=COURSE_OUTPUT_TEMPLATE
    ).normalized()
    command = build_download_command("https://cdn/a.m3u8", options)
    assert command[command.index("-o") + 1] == COURSE_OUTPUT_TEMPLATE
    assert "[%(id)s]" not in COURSE_OUTPUT_TEMPLATE

    default = DownloadOptions(output_dir=tmp_path).normalized()
    assert build_download_command("https://example.com/v", default)[
        build_download_command("https://example.com/v", default).index("-o") + 1
    ] == OUTPUT_TEMPLATE


# ---------------------------------------------------------------------------
# G6：课程语义字段在 XiaoeOptions（不污染通用 DownloadOptions）
# ---------------------------------------------------------------------------
def test_course_semantics_live_in_xiaoe_options() -> None:
    options = XiaoeOptions(save_dir=Path("D:/课程"))
    assert options.download_video is True
    assert options.download_document is True
    assert options.skip_downloaded is True
    assert options.speed_label == DEFAULT_SPEED_LABEL
    # 🔴 allow_drm 默认必须 False（只在配置文件里出现，不进 UI）
    assert options.allow_drm is False
    assert options.preset is SPEED_PRESETS[1]

    generic = DownloadOptions(output_dir=Path("."))
    for field_name in ("chapter_index", "lesson_index", "resource_id", "course_title"):
        assert not hasattr(generic, field_name), f"通用 DownloadOptions 不应出现课程字段 {field_name}"


def test_download_result_flags() -> None:
    result = DownloadResult(ok=False, skipped=True, error="已下载过")
    assert result.as_dict()["skipped"] is True
    assert result.as_dict()["cancelled"] is False
    assert DownloadResult(ok=False, cancelled=True).as_dict()["cancelled"] is True
