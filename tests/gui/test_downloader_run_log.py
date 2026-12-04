"""GUI 下载页的运行日志落盘（``run-*.log``）测试。

锁四件事：

1. 真的提交任务后，``%LOCALAPPDATA%\\UnifiedMedia\\logs``（测试里是临时数据根）
   下会出现 ``run-*.log``，且 UI 上有可点击/可复制的入口；
2. 任务全部结束后写**结论**（含计数）；
3. ``prune_run_logs`` 只碰 ``run-*.log``，**不碰** ``unifiedmedia.log`` 与
   ``unifiedmedia.log.1``；
4. 没有任务时**不产生空日志文件**。

数据根由 ``tests/gui/conftest.py`` 的会话级 ``UNIFIEDMEDIA_HOME`` 指到临时目录，
所以用例里的日志路径都从 ``resolve_paths().logs_dir`` 现读，不写死。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from app.bootstrap.paths import resolve_paths
from app.services.downloader.download_service import DownloaderService
from app.services.downloader.process_runner import ProcessOutcome
from app.services.runlog.run_logger import RUN_LOG_KEEP
from app.ui.pages.downloader import downloader_page as downloader_page_module
from app.ui.pages.downloader.downloader_page import RUN_LOG_EMPTY_TEXT, DownloaderPage

pytestmark = pytest.mark.gui

URL = "https://example.test/watch?v=abc12345678"


class _FailRunner:
    """一次就失败（够快、可确定），用来验证"结果 + 结论"落盘。"""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        self.commands.append(list(command))
        return ProcessOutcome(exit_code=1, lines=["ERROR: fake"], stderr_tail="fake")

    def cancel(self) -> None:  # pragma: no cover - 本文件不取消
        pass


@pytest.fixture()
def logs_dir() -> Path:
    directory = resolve_paths().logs_dir
    directory.mkdir(parents=True, exist_ok=True)
    for stale in directory.glob("run-*.log"):
        stale.unlink()
    return directory


@pytest.fixture()
def service() -> DownloaderService:
    return DownloaderService(runner_factory=lambda: _FailRunner(), max_attempts=1)


@pytest.fixture()
def page(qtbot, service: DownloaderService, tmp_path: Path) -> DownloaderPage:
    out = tmp_path / "downloads"
    out.mkdir()
    widget = DownloaderPage(service)
    widget.configure(download_dir=str(out), concurrency=1, proxy="", cookie_file="")
    qtbot.addWidget(widget)
    widget.show()
    qtbot.wait(30)
    try:
        yield widget
    finally:
        widget._refresh_timer.stop()
        service.shutdown(timeout=2.0)


def _run_logs(logs_dir: Path) -> list[Path]:
    return sorted(logs_dir.glob("run-*.log"))


def _start_one(page: DownloaderPage, qtbot) -> None:
    page.video_urls.setPlainText(URL)
    page.start_video_downloads()
    qtbot.wait(30)


def test_gui_start_creates_run_log(page: DownloaderPage, qtbot, service, logs_dir: Path) -> None:
    _start_one(page, qtbot)

    files = _run_logs(logs_dir)
    assert files, "GUI 提交任务后没有生成 run-*.log"
    assert len(files) == 1, f"一次运行只该有一个运行日志，实际 {len(files)} 个"

    path = page.run_log_path()
    assert path == str(files[0])
    assert page.run_log_label.text() == Path(path).name
    assert page.run_log_label.toolTip() == path
    assert page.btn_open_run_log.isEnabled() is True

    text = files[0].read_text(encoding="utf-8")
    assert "【批次开始】共 1 条" in text


def test_gui_finish_writes_conclusion_with_counts(
    page: DownloaderPage, qtbot, service, logs_dir: Path
) -> None:
    _start_one(page, qtbot)
    assert service.wait(timeout=20.0) is True, "任务没有跑完"
    # 结论由服务层在"全部终态"时写；给事件循环与文件句柄一点时间落盘
    qtbot.wait(200)

    files = _run_logs(logs_dir)
    assert files, "没有运行日志"
    text = files[0].read_text(encoding="utf-8")
    assert "【结果】FAIL" in text
    assert "【批次结束结论】" in text
    assert "共 1 条" in text
    assert "成功 0 / 失败 1" in text
    # 结论写完即关闭：服务的活跃路径清空，但 UI 仍能打开这一份
    assert service.run_log_path == ""
    assert page.run_log_path() == str(files[0])
    assert page.btn_open_run_log.isEnabled() is True


def test_prune_never_touches_main_log(page: DownloaderPage, qtbot, logs_dir: Path) -> None:
    """反向锁：清理只匹配 ``run-*.log``，滚动主日志与它的备份必须活着。"""
    main_log = logs_dir / "unifiedmedia.log"
    main_log.write_text("主日志：排障唯一证据\n", encoding="utf-8")
    backup = logs_dir / "unifiedmedia.log.1"
    backup.write_text("轮转备份\n", encoding="utf-8")

    # 造 35 份"历史运行日志"，且 mtime 都比主日志新（否则不是剪枝对象）
    for index in range(RUN_LOG_KEEP + 5):
        stale = logs_dir / f"run-20200101-00{index:04d}.log"
        stale.write_text(f"旧运行 {index}\n", encoding="utf-8")
        stamp = time.time() - (RUN_LOG_KEEP + 10 - index)
        os.utime(stale, (stamp, stamp))

    _start_one(page, qtbot)
    assert len(_run_logs(logs_dir)) <= RUN_LOG_KEEP, "剪枝没有生效（run-*.log 超过保留数）"

    assert main_log.is_file(), "prune 误删了 unifiedmedia.log"
    assert main_log.read_text(encoding="utf-8").startswith("主日志")
    assert backup.is_file(), "prune 误删了 unifiedmedia.log.1"


def test_no_tasks_means_no_run_log(page: DownloaderPage, qtbot, logs_dir: Path) -> None:
    """没有任务 → 不产生空日志文件（也不该有"打开"可用）。"""
    page.start_video_downloads()  # 输入框是空的，会被前置校验拦下
    qtbot.wait(50)

    assert _run_logs(logs_dir) == [], "没有任务却留下了空日志文件"
    assert page.run_log_path() == ""
    assert page.run_log_label.text() == RUN_LOG_EMPTY_TEXT
    assert page.btn_open_run_log.isEnabled() is False


def test_open_run_log_uses_desktop_services(page: DownloaderPage, qtbot, monkeypatch) -> None:
    """「打开」入口真的把日志文件交给系统默认程序（QDesktopServices）。"""

    class _Probe:
        def __init__(self) -> None:
            self.urls: list = []

        def openUrl(self, url) -> bool:  # noqa: N802 - 模仿 Qt 命名
            self.urls.append(url)
            return True

    probe = _Probe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    _start_one(page, qtbot)

    page.open_run_log()

    assert probe.urls, "没有调用 QDesktopServices.openUrl"
    assert Path(probe.urls[0].toLocalFile()) == Path(page.run_log_path())


def test_open_run_log_without_file_shows_hint(page: DownloaderPage, monkeypatch) -> None:
    messages: list[str] = []
    monkeypatch.setattr(page, "show_inline_error", messages.append)

    page.open_run_log()

    assert messages, "没有运行日志时没有给可读提示"
    assert "还没有运行日志" in messages[0]
