"""转换目标 UI 接线回归：下拉框的选择必须真的传到命令里。

为什么必须在 GUI 层测：``start_convert`` 是**只存在于页面里**的入口。服务层单测
（``tests/unit/test_convert_profiles.py``）能证明 ``build_ffmpeg_convert_command``
对，但证明不了"用户点的那一下把 profile 传下去了"。1.5.2 的 ``shortvideo`` 正是
这样整条断线的：命令构造器早就支持，UI / CLI 调用处永远不传 → 永远走 PR，
而 ``docs/FEATURE_PARITY.md`` 的 N5 还登记成 PASS（假 PASS）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    CONVERT_PROFILE_SHORTVIDEO,
    build_ffmpeg_convert_command,
)
from app.ui.pages.downloader.downloader_page import DownloaderPage


class _RecordingService:
    """记录 ``convert`` 的入参（不跑 ffmpeg）。

    ``on_progress`` / ``on_completed`` / ``on_failed`` / ``on_log`` 必须有：
    ``DownloaderPage._bind_service`` 会把页面桥接串到这四个回调上（``_chain``
    读旧值），缺一个就是构造期 ``AttributeError``。
    """

    on_progress = None
    on_completed = None
    on_failed = None
    on_log = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def convert(self, source, target, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append((str(source), str(target), dict(kwargs)))
        return SimpleNamespace(ok=True, final_path=str(target), error="")


def _prepare(qtbot, tmp_path: Path) -> tuple[_RecordingService, DownloaderPage, Path, Path]:
    service = _RecordingService()
    page = DownloaderPage(service=service)
    qtbot.addWidget(page)
    source = tmp_path / "in.mkv"
    source.write_bytes(b"\x00")
    target = tmp_path / "out.mp4"
    page.convert_source.setText(str(source))
    page.convert_target.setText(str(target))
    return service, page, source, target


def test_convert_tab_defaults_to_pr(qtbot, tmp_path: Path) -> None:
    """控件默认停在 PR —— 老用户升级后看到的命令必须一模一样。"""
    service, page, source, target = _prepare(qtbot, tmp_path)

    assert page.convert_profile.currentData() == CONVERT_PROFILE_PR
    page.start_convert()

    assert len(service.calls) == 1
    _, _, kwargs = service.calls[0]
    assert kwargs["profile"] == CONVERT_PROFILE_PR
    command = build_ffmpeg_convert_command(source, target, **kwargs)
    assert "-color_primaries" not in command  # 1.5.2 就不带 SDR 标签


def test_ui_shortvideo_selection_reaches_ffmpeg_command(qtbot, tmp_path: Path) -> None:
    """选「短视频上传」→ profile 到服务层 → 命令里出现 3 个 bt709。"""
    service, page, source, target = _prepare(qtbot, tmp_path)

    index = page.convert_profile.findData(CONVERT_PROFILE_SHORTVIDEO)
    assert index >= 0, "下拉框必须有一个 data=shortvideo 的选项"
    page.convert_profile.setCurrentIndex(index)
    page.start_convert()

    assert len(service.calls) == 1
    _, _, kwargs = service.calls[0]
    assert kwargs["profile"] == CONVERT_PROFILE_SHORTVIDEO
    command = build_ffmpeg_convert_command(source, target, **kwargs)
    assert command.count("bt709") == 3
    for option in ("-color_primaries", "-color_trc", "-colorspace"):
        assert command[command.index(option) + 1] == "bt709"


def test_ui_default_output_name_still_uses_pr_suffix(qtbot, tmp_path: Path) -> None:
    """输出路径留空时仍落到 ``<stem>_pr.mp4``（默认行为未变）。"""
    service = _RecordingService()
    page = DownloaderPage(service=service)
    qtbot.addWidget(page)
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"\x00")
    page.convert_source.setText(str(source))
    page.convert_target.setText("")

    page.start_convert()

    _, target, _ = service.calls[0]
    assert Path(target).name == "clip_pr.mp4"
