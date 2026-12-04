"""V5 联动测试：**入库必须发生在最终路径确定之后**（QA 会专门查这条）。

证明方式（不靠注释，靠时序断言）：
1. 下载进行中（runner 卡住 0.4s）→ 媒体库 **0 条**（开始时不入库、合并前也不入库）；
2. 后处理/最终路径出现之后 → 媒体库 **1 条**，且记录的路径 == 服务层返回的最终路径；
3. 若进程成功但产物不存在（模拟合并失败）→ 不入库，任务 FAILED。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from app.services.downloader.download_service import TOPIC_DOWNLOAD_COMPLETED, DownloaderService
from app.services.downloader.models import DownloadOptions, TaskState
from app.services.downloader.process_runner import ProcessOutcome
from app.services.events.event_bus import EventBus
from app.services.library.media_library import MediaLibraryService

pytestmark = pytest.mark.integration


class GatedRunner:
    """可卡住的假执行器：run() 里等 event，便于观察"进行中"的中间态。"""

    def __init__(self, gate: threading.Event, output: Path, *, finished_line: bool = True) -> None:
        self._gate = gate
        self._output = output
        self._finished_line = finished_line
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        lines = ["[download]  30.0% of 1MiB at 512KiB/s ETA 00:02"]
        if on_line:
            for line in lines:
                on_line(line)
        # —— 这里模拟"下载 + 合并尚未完成" ——
        self._gate.wait(timeout=10)
        if self._finished_line:
            self._output.parent.mkdir(parents=True, exist_ok=True)
            self._output.write_bytes(b"x" * 4096)
            if on_line:
                on_line(f"__DOWNLOADED_FILE__:{self._output}")
            return ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{self._output}"])
        # 模拟"进程成功但产物不存在"（合并失败）
        return ProcessOutcome(exit_code=0, lines=["[download] 100%"])


@pytest.fixture()
def library(tmp_path: Path):
    service = MediaLibraryService(tmp_path / "lib" / "library.db")
    yield service
    service.close()


def test_library_entry_only_after_final_path(tmp_path: Path, library: MediaLibraryService) -> None:
    gate = threading.Event()
    output = tmp_path / "out" / "clip [abc].mp4"
    bus = EventBus()
    bus.subscribe(TOPIC_DOWNLOAD_COMPLETED, lambda _topic, payload: library.on_download_completed(payload))

    service = DownloaderService(event_bus=bus, runner_factory=lambda: GatedRunner(gate, output))
    options = DownloadOptions(output_dir=tmp_path / "out").normalized()

    task = service.submit("https://example.com/v", options, title="测试视频")

    # ---- 进行中：还没入库 ----
    deadline = time.time() + 5
    while time.time() < deadline and task.state is TaskState.PENDING:
        time.sleep(0.02)
    assert task.state is TaskState.RUNNING, task.state
    time.sleep(0.15)
    assert library.count() == 0, "下载/合并尚未完成时**不得**入库（这是本条测试的核心）"
    assert task.final_path == ""

    # ---- 放行：完成后才入库 ----
    gate.set()
    assert service.wait(timeout=10) is True
    assert task.state is TaskState.COMPLETED, task.error
    assert task.final_path and Path(task.final_path).is_file()

    assert library.count() == 1, f"完成后应入库 1 条，实际 {library.count()}"
    item = library.find_by_path(task.final_path)
    assert item is not None
    assert item.path == task.final_path
    assert item.size == 4096
    assert item.source_url == "https://example.com/v"
    assert item.download_task_id == task.task_id


def test_no_library_entry_when_final_file_missing(tmp_path: Path, library: MediaLibraryService) -> None:
    """进程退出码 0 但没有产物 → 任务 FAILED 且**不入库**（不允许假成功入库）。"""
    gate = threading.Event()
    gate.set()  # 立刻放行，走"没有产物"分支
    bus = EventBus()
    bus.subscribe(TOPIC_DOWNLOAD_COMPLETED, lambda _topic, payload: library.on_download_completed(payload))

    service = DownloaderService(
        event_bus=bus,
        runner_factory=lambda: GatedRunner(gate, tmp_path / "out" / "missing.mp4", finished_line=False),
    )
    task = service.submit("https://example.com/v", DownloadOptions(output_dir=tmp_path / "out").normalized())
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.FAILED
    assert library.count() == 0
