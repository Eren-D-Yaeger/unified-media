"""「恢复批次」GUI 测试（offscreen，真实服务层 + 假 runner，不联网）。

覆盖：按钮存在 · 选择对话框可选 / 运行中的候选置灰 · 点按钮只提交剩余条目
（已成功的绝不重下）· 没有候选时给可读提示 · 对话框计数文案正确。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.profile_batch import (
    BATCHES_FILE_NAME,
    Batch,
    BatchItem,
    BatchStatus,
    BatchStore,
    ProfileBatchManager,
)
from app.services.downloader.profile_batch import ITEM_COMPLETED
from app.services.downloader.process_runner import ProcessOutcome
from app.ui.pages.downloader.downloader_page import BatchPickerDialog, DownloaderPage

pytestmark = pytest.mark.gui

_FMT = "%Y-%m-%d %H:%M:%S"


def _stamp(offset_seconds: float) -> str:
    return time.strftime(_FMT, time.localtime(time.time() + offset_seconds))


class FakeRunner:
    """下载服务的假 runner（不联网、不起子进程）。"""

    script: list[ProcessOutcome] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        return type(self).script.pop(0) if type(self).script else ProcessOutcome(exit_code=0, lines=[])

    def cancel(self) -> None:
        return None


@pytest.fixture()
def runner(monkeypatch: pytest.MonkeyPatch) -> type[FakeRunner]:
    FakeRunner.script = []
    return FakeRunner


@pytest.fixture()
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "downloads"
    path.mkdir()
    return path


def _make_page(qtbot, tmp_path: Path, runner: type[FakeRunner], out_dir: Path):
    service = DownloaderService(runner_factory=runner)
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    manager = ProfileBatchManager(service, store=store)
    page = DownloaderPage(service, batch_manager=manager)
    page.configure(download_dir=str(out_dir), concurrency=1)
    qtbot.addWidget(page)
    page.show()
    qtbot.wait(30)
    return page, service, store, manager


def _seed_interrupted_batch(store: BatchStore, *, completed: int = 2, failed: int = 1) -> Batch:
    """往 store 里写一个「心跳过期、两条已完成、一条失败」的批次。"""
    items = [
        BatchItem(url=f"https://www.bilibili.com/video/BV{index:010d}", title=f"第 {index} 集",
                  state=ITEM_COMPLETED, final_path=f"out/{index}.mp4")
        for index in range(1, completed + 1)
    ]
    items += [
        BatchItem(url=f"https://www.bilibili.com/video/BV{index:010d}", title=f"第 {index} 集",
                  state="failed", error="HTTP Error 429")
        for index in range(completed + 1, completed + failed + 1)
    ]
    batch = Batch(
        batch_id="old-interrupted",
        source_url="https://space.bilibili.com/123/video",
        platform="profile",
        status=BatchStatus.RUNNING,
        items=items,
    )
    batch.last_heartbeat = _stamp(-3600)      # 一小时没心跳 → 中断现场
    batch.updated_at = _stamp(-3600)
    assert store.upsert(batch) is True
    return batch


def _teardown(page: DownloaderPage, service: DownloaderService) -> None:
    try:
        page._batch_manager.stop_heartbeat()
    except Exception:  # noqa: BLE001 - 清理失败不影响断言结果
        pass
    page._refresh_timer.stop()
    service.shutdown(timeout=1.0)


# ---- 结构 --------------------------------------------------------------
def test_resume_button_exists_on_profile_tab(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    page, service, _store, _manager = _make_page(qtbot, tmp_path, runner, out_dir)
    try:
        page.tabs.setCurrentIndex(page._profile_tab_index())
        qtbot.wait(30)
        assert page.btn_resume_batch.text().startswith("恢复批次")
        assert page.btn_resume_batch.isVisible() is True
        assert page.btn_resume_batch.isEnabled() is True
    finally:
        _teardown(page, service)


def test_resume_without_candidates_shows_hint(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    page, service, _store, _manager = _make_page(qtbot, tmp_path, runner, out_dir)
    try:
        page.resume_profile_batch()
        assert "没有可恢复的批次" in page.log_view.toPlainText()
        assert "没有可恢复的批次" in page.inline_error.text()
    finally:
        _teardown(page, service)


# ---- 对话框 ------------------------------------------------------------
def test_picker_dialog_lists_candidates_and_disables_running(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    page, service, store, manager = _make_page(qtbot, tmp_path, runner, out_dir)
    try:
        _seed_interrupted_batch(store)
        running = Batch(
            batch_id="live-now",
            source_url="https://space.bilibili.com/9/video",
            status=BatchStatus.RUNNING,
            items=[BatchItem(url="https://www.bilibili.com/video/BV0000000009", state="pending")],
        )
        running.last_heartbeat = _stamp(0)          # 心跳新鲜 → 仍在跑
        store.upsert(running)

        candidates = page.resume_candidates()
        assert {item.batch_id for item in candidates} == {"old-interrupted", "live-now"}
        dialog = BatchPickerDialog(candidates, page)
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.wait(20)
        assert dialog.list_widget.topLevelItemCount() == 2

        disabled = [
            dialog.list_widget.topLevelItem(i).isDisabled()
            for i in range(dialog.list_widget.topLevelItemCount())
        ]
        assert sorted(disabled) == [False, True], "运行中的批次必须置灰、不可选"
        assert dialog.list_widget.currentItem() is not None
        assert dialog.selected_candidate() is not None
        assert dialog.selected_candidate().batch_id == "old-interrupted"
        assert "可恢复" in dialog.count_label.text()
    finally:
        _teardown(page, service)


# ---- 真点按钮：只提交剩余条目 -------------------------------------------
def test_resume_button_submits_only_remaining_items(
    qtbot, tmp_path: Path, runner, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """★ 点「恢复批次…」后任务数 = 剩余条目数，已成功的条目一条都不提交。"""
    page, service, store, manager = _make_page(qtbot, tmp_path, runner, out_dir)
    submitted: list[str] = []
    original_submit = service.submit

    def spy_submit(url, options, **kwargs):  # noqa: ANN001, ANN003
        submitted.append(str(url))
        return original_submit(url, options, **kwargs)

    service.submit = spy_submit  # type: ignore[method-assign]

    def fake_exec(self) -> int:
        for index in range(self.list_widget.topLevelItemCount()):
            node = self.list_widget.topLevelItem(index)
            if not node.isDisabled():
                self.list_widget.setCurrentItem(node)
                self.accept()
                return int(QDialog.DialogCode.Accepted)
        return int(QDialog.DialogCode.Rejected)

    monkeypatch.setattr(BatchPickerDialog, "exec", fake_exec)

    try:
        _seed_interrupted_batch(store, completed=2, failed=1)
        runner.script = [ProcessOutcome(exit_code=0, lines=[])] * 2

        before = page.task_count()
        page.btn_resume_batch.click()
        qtbot.wait(30)

        assert len(submitted) == 1, f"只该提交失败的那 1 条，实际 {submitted}"
        assert submitted == ["https://www.bilibili.com/video/BV0000000003"]
        assert page.task_count() == before + 1
        new_id = page._current_batch_id
        assert new_id and new_id != "old-interrupted"
        new_batch = manager.batch(new_id)
        assert new_batch is not None
        assert new_batch.total == 1
        assert new_batch.parent_batch_id == "old-interrupted"
        assert "跳过已完成 2 条" in page.log_view.toPlainText()
        assert store.get("old-interrupted").recovered_to == new_id
    finally:
        _teardown(page, service)


def test_resume_with_explicit_id_skips_dialog(
    qtbot, tmp_path: Path, runner, out_dir: Path
) -> None:
    """命令行 / 测试入口：直接给批次 id 时不弹对话框。"""
    page, service, store, _manager = _make_page(qtbot, tmp_path, runner, out_dir)
    try:
        _seed_interrupted_batch(store, completed=1, failed=1)
        runner.script = [ProcessOutcome(exit_code=0, lines=[])]
        new_id = page.resume_profile_batch("old-interrupted", interactive=False)
        assert new_id, "给定 id 时必须能直接恢复"
        assert new_id != "old-interrupted"
        assert "续跑 1 条" in page.log_view.toPlainText()
    finally:
        _teardown(page, service)
