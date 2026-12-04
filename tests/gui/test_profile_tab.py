"""主页批量页签 GUI 测试（offscreen，真实服务层 + 假扫描器 / 假 runner）。

覆盖：扫描控件齐全 · 扫描结果进表并可勾选 · 扫描失败有可读错误 ·
日期格式校验 · 「下载选中」提交批次 · 批次进度/失败计数可见 · 取消整批。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import TaskState
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.profile_batch import BATCHES_FILE_NAME, BatchStore, ProfileBatchManager
from app.services.downloader.profile_scanner import ORDER_CHOICES, MediaEntry, ScanError
from app.ui.pages.downloader.downloader_page import PROFILE_COLUMNS, DownloaderPage

pytestmark = pytest.mark.gui


class FakeRunner:
    """下载服务用的假 runner（可造出产物让最终路径校验通过）。"""

    script: list[ProcessOutcome] = []
    files: list[Path] = []
    calls: list[list[str]] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        type(self).calls.append(list(command))
        for path in type(self).files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake media")
        type(self).files = []
        outcome = type(self).script.pop(0) if type(self).script else ProcessOutcome(exit_code=0, lines=[])
        if on_line is not None:
            for line in outcome.lines:
                on_line(line)
        return outcome

    def cancel(self) -> None:
        return None


class FakeScanner:
    """假扫描器：直接返回预设条目，或抛预设错误。"""

    def __init__(self, entries: list[MediaEntry] | None = None, error: str = "") -> None:
        self.entries = entries or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def scan(self, url, limit=20, order="newest", since=None, **kwargs: Any):  # noqa: ANN001
        self.calls.append({"url": url, "limit": limit, "order": order, "since": since})
        if self.error:
            raise ScanError(self.error)
        return list(self.entries)


def _entries(count: int = 2) -> list[MediaEntry]:
    return [
        MediaEntry(
            url=f"https://www.bilibili.com/video/BV{index:010d}",
            title=f"第 {index} 集",
            duration=60.0 * index,
            uploader="测试UP主",
        )
        for index in range(1, count + 1)
    ]


@pytest.fixture()
def runner(monkeypatch: pytest.MonkeyPatch) -> type[FakeRunner]:
    FakeRunner.script = []
    FakeRunner.files = []
    FakeRunner.calls = []
    return FakeRunner


@pytest.fixture()
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "downloads"
    path.mkdir()
    return path


def _make_page(qtbot, tmp_path: Path, runner: type[FakeRunner], out_dir: Path, scanner: FakeScanner):
    service = DownloaderService(runner_factory=runner)
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    manager = ProfileBatchManager(service, store=store)
    page = DownloaderPage(service, batch_manager=manager, scanner_factory=lambda: scanner)
    page.configure(download_dir=str(out_dir), concurrency=2)
    qtbot.addWidget(page)
    page.show()
    qtbot.wait(30)
    return page, service, store


# ---- 结构 --------------------------------------------------------------
def test_profile_tab_has_scan_and_batch_controls(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner())
    try:
        assert page.profile_table.columnCount() == len(PROFILE_COLUMNS) == 4
        assert page.profile_table.rowCount() == 0
        assert page.profile_order.count() == len(ORDER_CHOICES)
        assert page.profile_order.currentData() == ORDER_CHOICES[0]
        assert page.btn_scan_profile.isEnabled() is True
        assert page.btn_start_profile.text() == "下载选中"
        assert page.btn_cancel_batch.isEnabled() is True
        assert "无" in page.profile_batch_label.text()
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


# ---- 扫描 --------------------------------------------------------------
def test_scan_fills_table_with_entries(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    scanner = FakeScanner(_entries(2))
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, scanner)
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.profile_limit.setValue(3)
        page.profile_since.setText("2024-01-01")
        page.scan_profile()

        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 2, timeout=5000)
        assert scanner.calls[0]["limit"] == 3
        assert scanner.calls[0]["since"] == "2024-01-01"
        assert page.profile_table.item(0, 1).text() == "第 1 集"
        assert page.profile_table.item(0, 2).text() == "1:00"
        assert page.profile_table.item(1, 2).text() == "2:00"
        assert page.profile_table.item(0, 3).text() == "测试UP主"
        assert "扫描到 2 条" in page.profile_result.toPlainText()
        assert page.btn_scan_profile.isEnabled() is True, "扫描结束后按钮必须恢复可用"
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_scan_failure_shows_readable_error(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner(error="该主页需要登录"))
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.scan_profile()

        qtbot.waitUntil(lambda: page.inline_error.isVisible(), timeout=5000)
        assert "需要登录" in page.inline_error.text()
        assert "扫描失败" in page.profile_result.toPlainText()
        assert "扫描失败" in page.log_view.toPlainText()
        assert page.btn_scan_profile.isEnabled() is True
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_scan_rejects_bad_date_before_running(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    scanner = FakeScanner(_entries(1))
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, scanner)
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.profile_since.setText("2024-13-99")
        page.scan_profile()

        assert "YYYY-MM-DD" in page.inline_error.text()
        assert scanner.calls == [], "日期非法时不应发起扫描"
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_scan_without_url_logs_hint(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner())
    try:
        page.scan_profile()
        assert "主页 URL" in page.log_view.toPlainText()
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


# ---- 批次 --------------------------------------------------------------
def test_download_selected_submits_batch_and_shows_counts(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    clip_a = out_dir / "a.mp4"
    clip_b = out_dir / "b.mp4"
    runner.files = [clip_a, clip_b]
    runner.script = [
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clip_a}"]),
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clip_b}"]),
    ]
    page, service, store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner(_entries(2)))
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.scan_profile()
        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 2, timeout=5000)

        page.start_profile_downloads()
        assert page.task_count() == 2, "每条勾选都要变成任务表里的一行"
        assert "总 2" in page.profile_batch_label.text()

        assert service.wait(timeout=10) is True
        batch_id = page._current_batch_id
        page._batch_manager.refresh(batch_id)
        qtbot.waitUntil(lambda: "成功 2" in page.profile_batch_label.text(), timeout=5000)
        assert "全部成功" in page.profile_batch_label.text()
        assert store.path.is_file()
        assert all(
            service.task(item.task_id).state is TaskState.COMPLETED
            for item in page._batch_manager.batch(batch_id).items
        )
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_unchecked_entries_are_not_submitted(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    runner.script = [ProcessOutcome(exit_code=0, lines=[])] * 2
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner(_entries(2)))
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.scan_profile()
        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 2, timeout=5000)

        page.profile_select_all.setChecked(False)      # 全不选
        page.start_profile_downloads()
        assert page.task_count() == 0
        assert "请先扫描并勾选" in page.log_view.toPlainText()

        page.profile_select_all.setChecked(True)       # 全选
        page.start_profile_downloads()
        assert page.task_count() == 2
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_batch_failure_count_is_visible(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    # 每个任务最多 2 次尝试 → 2 个任务共 4 次失败
    runner.script = [ProcessOutcome(exit_code=1, lines=["ERROR: video unavailable"])] * 4
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner(_entries(2)))
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.scan_profile()
        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 2, timeout=5000)

        page.start_profile_downloads()
        assert service.wait(timeout=10) is True
        page._batch_manager.refresh(page._current_batch_id)

        qtbot.waitUntil(lambda: "失败 2" in page.profile_batch_label.text(), timeout=5000)
        assert "全部失败" in page.profile_batch_label.text()
        assert "批次内失败" in page.log_view.toPlainText(), "失败明细要能在日志里看到"
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_cancel_batch_marks_items(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    runner.script = [ProcessOutcome(exit_code=0, lines=[])] * 3
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner(_entries(3)))
    try:
        page.profile_url.setText("https://space.bilibili.com/123/video")
        page.scan_profile()
        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 3, timeout=5000)

        page.start_profile_downloads()
        page.cancel_profile_batch()
        assert "已请求取消批次" in page.log_view.toPlainText()

        service.wait(timeout=10)
        page._batch_manager.refresh(page._current_batch_id)
        batch = page._batch_manager.batch(page._current_batch_id)
        assert all(item.is_terminal for item in batch.items)
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_cancel_without_batch_logs(qtbot, tmp_path: Path, runner, out_dir: Path) -> None:
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, FakeScanner())
    try:
        page.cancel_profile_batch()
        assert "没有可取消的批次" in page.log_view.toPlainText()
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


# ---- 1.5.0 回归：RecursionError + 重复前缀 ---------------------------------
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _make_page_with_real_scanner(qtbot, tmp_path: Path, runner, out_dir: Path):
    """**不注入 scanner_factory**：让 ``_make_scanner`` 走生产路径（回归点）。"""
    service = DownloaderService(runner_factory=runner)
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    manager = ProfileBatchManager(service, store=store)
    page = DownloaderPage(service, batch_manager=manager)
    page.configure(download_dir=str(out_dir), concurrency=2)
    qtbot.addWidget(page)
    page.show()
    qtbot.wait(30)
    return page, service


def test_scan_uses_service_runner_factory_without_recursion(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    """回归：``_make_scanner`` 闭包晚绑定曾让 runner 工厂调回自己 → RecursionError。

    触发条件是「服务层给了 runner_factory」+「没注入 scanner_factory」，
    用户点「扫描条目」走的就是这条路径，所以这里必须不注入假扫描器。
    """
    payload = json.loads((FIXTURES / "ytdlp_space_flat.json").read_text(encoding="utf-8"))
    runner.script = [ProcessOutcome(exit_code=0, lines=[json.dumps(payload, ensure_ascii=False)])]
    page, service = _make_page_with_real_scanner(qtbot, tmp_path, runner, out_dir)
    try:
        page.profile_url.setText(
            "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season"
        )
        page.profile_limit.setValue(0)  # UI 的「不限」
        page.scan_profile()

        qtbot.waitUntil(lambda: page.profile_table.rowCount() == 3, timeout=15000)
        result = page.profile_result.toPlainText()
        assert "扫描失败" not in result
        assert "maximum recursion" not in result + page.log_view.toPlainText()
        assert "扫描到 3 条" in result
        # 语言前缀被剥掉后才交给 yt-dlp
        assert "space.bilibili.com/96822050/lists/8416634" in runner.calls[0][-1]
        assert "zh-Hans" not in runner.calls[0][-1]
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)


def test_scan_failure_message_has_single_prefix(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    """回归：服务层 message 自带「扫描失败：」，UI 不能再拼一次。"""
    scanner = FakeScanner(error="扫描失败：B 站风控拦截（412），请配置 cookies.txt 后重试")
    page, service, _store = _make_page(qtbot, tmp_path, runner, out_dir, scanner)
    try:
        page.profile_url.setText("https://space.bilibili.com/96822050/video")
        page.scan_profile()

        qtbot.waitUntil(lambda: page.inline_error.isVisible(), timeout=5000)
        result = page.profile_result.toPlainText()
        assert result.count("扫描失败") == 1, f"结果区前缀重复：{result}"
        assert page.log_view.toPlainText().count("扫描失败") == 1
        assert page.inline_error.text().count("扫描失败") == 1
        assert result.startswith("扫描失败：B 站风控拦截")
    finally:
        page._refresh_timer.stop()
        service.shutdown(timeout=1.0)
