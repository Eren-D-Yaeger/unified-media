"""V5 GUI / 风险测试：媒体库页面 + 三条硬门禁风险场景。

风险测试（必须真跑，不用 mock 顶替播放）：
a. 播放中在五个导航项间来回切换 10 次 → position 单调推进、不重置（**真实 mpv + 真实视频**）
b. 下载进行中切到播放器页并播放 → 不崩溃、两个任务都继续
c. 同时 2 个下载 + 1 个播放 → 两条都入库、播放不中断
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app.services.downloader.process_runner import ProcessOutcome
from app.services.library.media_library import ORIGIN_MANUAL, MediaLibraryService
from app.ui.pages.library.library_page import LibraryPage
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui


# ---------------------------------------------------------------- 素材与替身
@pytest.fixture(scope="module")
def real_clip(tmp_path_factory) -> Path:
    """真实 5 秒视频（ffmpeg 合成）。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("BLOCKED：缺少 ffmpeg，无法生成真实视频")
    folder = tmp_path_factory.mktemp("v5_media")
    clip = folder / "clip.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(clip),
        ],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return clip


class SlowFakeRunner:
    """模拟"下载需要一点时间"的执行器（用于并发/不阻塞场景）。"""

    _counter = 0

    def __init__(self, delay: float = 0.25, produce: Path | None = None) -> None:
        self.delay = delay
        self.produce = produce
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        target = cwd
        # 每个任务产出**不同**文件，才能验证"两条都入库"
        SlowFakeRunner._counter += 1
        name = f"dl-{SlowFakeRunner._counter}.mp4"
        path = Path(target) / name if target else Path(name)
        lines = ["[download]  50.0% of 1MiB at 1MiB/s ETA 00:01"]
        if on_line:
            for line in lines:
                on_line(line)
        time.sleep(self.delay)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        if on_line:
            on_line(f"__DOWNLOADED_FILE__:{path}")
        return ProcessOutcome(exit_code=0, lines=lines + [f"__DOWNLOADED_FILE__:{path}"])


# ---------------------------------------------------------------- 媒体库页面
@pytest.fixture()
def library(tmp_path: Path):
    service = MediaLibraryService(tmp_path / "lib" / "library.db")
    yield service
    service.close()


@pytest.fixture()
def library_page(qtbot, library: MediaLibraryService, tmp_path: Path):
    played: list[str] = []
    page = LibraryPage(library, on_play=played.append)
    qtbot.addWidget(page)
    page.show()
    qtbot.wait(20)
    page.played = played  # type: ignore[attr-defined]
    return page


def _media(tmp_path: Path, name: str = "a.mp4") -> Path:
    path = tmp_path / name
    path.write_bytes(b"x" * 1024)
    return path


def test_library_page_lists_items(library_page: LibraryPage, library: MediaLibraryService, tmp_path: Path) -> None:
    library.upsert(_media(tmp_path, "one.mp4"), title="第一个", duration_ms=65_000)
    library.upsert(_media(tmp_path, "two.jpg"), title="第二个", origin=ORIGIN_MANUAL)
    library_page.refresh()

    assert library_page.item_count() == 2
    assert "第一个" in library_page.titles()
    assert library_page.empty_state.isHidden()


def test_library_page_search_and_filter(library_page: LibraryPage, library: MediaLibraryService, tmp_path: Path) -> None:
    library.upsert(_media(tmp_path, "alpha.mp4"), title="Alpha")
    library.upsert(_media(tmp_path, "beta.jpg"), title="Beta", origin=ORIGIN_MANUAL)
    library_page.refresh()
    assert library_page.item_count() == 2

    library_page.search_input.setText("Alpha")
    assert library_page.titles() == ["Alpha"]

    library_page.search_input.setText("")
    index = library_page.origin_filter.findData(ORIGIN_MANUAL)
    library_page.origin_filter.setCurrentIndex(index)
    assert library_page.titles() == ["Beta"]


def test_library_page_double_click_plays(library_page: LibraryPage, library: MediaLibraryService, tmp_path: Path) -> None:
    path = _media(tmp_path, "play.mp4")
    library.upsert(path, title="点我播放")
    library_page.refresh()

    library_page.play_selected()

    assert library_page.played, "双击/播放应把路径交给播放中心"
    assert library_page.played[0] == str(path)


def test_library_page_play_missing_file_marks_status(library_page: LibraryPage, library: MediaLibraryService, tmp_path: Path) -> None:
    path = _media(tmp_path, "gone.mp4")
    library.upsert(path)
    path.unlink()
    library_page.refresh()

    library_page.play_selected()

    assert not library_page.played, "文件缺失时不得尝试播放"
    assert "重新定位" in library_page.header.subtitle_label.text()


def test_library_page_sync_status(library_page: LibraryPage, library: MediaLibraryService, tmp_path: Path) -> None:
    path = _media(tmp_path, "s.mp4")
    library.upsert(path)
    path.unlink()

    changed = library_page.sync_status()

    assert changed >= 1
    assert "文件缺失" in library_page.titles() or library_page.item_count() == 1


# ---------------------------------------------------------------- 风险 a/b/c
# 说明（V5 门禁）：三条风险场景**执行方式改为子进程**，断言内容一字未改，
# 原因是 python-mpv 在 pytest 进程内收尾会触发 Windows fatal exception（K11）。
# 新位置：tests/integration/test_risk_scenarios.py（同一组断言，真 mpv/真下载/真媒体库）。
