"""主页批次单元测试（不联网、不下载：假 runner 驱动真实 ``DownloaderService``）。

覆盖：批次创建与条目映射 · 成功/失败/部分失败计数 · 取消整批 ·
``batches.json`` 原子写与重载 · 损坏文件容错 · 状态机 · 错误分类。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadOptions, TaskState
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.profile_batch import (
    ABANDON_AFTER_SECONDS,
    BATCHES_FILE_NAME,
    Batch,
    BatchItem,
    BatchStatus,
    BatchStore,
    ProfileBatchManager,
    RECOVERY_ABANDONED,
    RECOVERY_FINISHED,
    RECOVERY_INTERRUPTED,
    RECOVERY_RUNNING,
    classify_error,
    default_batches_path,
    find_unfinished,
    heartbeat_age_seconds,
    looks_abandoned,
    resume_plan,
)
from app.services.downloader.profile_scanner import MediaEntry

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假 runner
# ---------------------------------------------------------------------------
class ScriptedRunner:
    """按脚本返回结果，并可"造出"下载产物（让最终路径校验通过）。"""

    script: list[ProcessOutcome] = []
    files: list[Path] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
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


class BlockingRunner:
    """``run`` 阻塞到 ``cancel()``：确定性验证"取消整批"。"""

    release = threading.Event()
    started = threading.Event()

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        type(self).started.set()
        type(self).release.wait(10.0)
        return ProcessOutcome(exit_code=-1, cancelled=True)

    def cancel(self) -> None:
        type(self).release.set()


@pytest.fixture()
def scripted(monkeypatch: pytest.MonkeyPatch) -> type[ScriptedRunner]:
    ScriptedRunner.script = []
    ScriptedRunner.files = []
    return ScriptedRunner


@pytest.fixture()
def blocking() -> type[BlockingRunner]:
    BlockingRunner.release = threading.Event()
    BlockingRunner.started = threading.Event()
    return BlockingRunner


def _options(tmp_path: Path, concurrency: int = 3) -> DownloadOptions:
    return DownloadOptions(output_dir=tmp_path / "out", concurrency=concurrency).normalized()


def _entries(count: int = 2) -> list[MediaEntry]:
    return [
        MediaEntry(url=f"https://www.bilibili.com/video/BV{index:010d}", title=f"第 {index} 集", duration=60.0)
        for index in range(1, count + 1)
    ]


def _service(runner_factory) -> DownloaderService:  # noqa: ANN001
    return DownloaderService(runner_factory=runner_factory)


def _manager(service: DownloaderService, tmp_path: Path) -> tuple[ProfileBatchManager, BatchStore]:
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    manager = ProfileBatchManager(service, store=store)
    manager.attach()
    return manager, store


# ---------------------------------------------------------------------------
# 批次状态机（纯逻辑）
# ---------------------------------------------------------------------------
def test_batch_refresh_status_transitions() -> None:
    batch = Batch(batch_id="b1", items=[BatchItem(url="u1"), BatchItem(url="u2")])
    assert batch.refresh_status() == BatchStatus.RUNNING
    assert batch.progress_percent == 0.0

    batch.items[0].state = "completed"
    batch.items[1].state = "completed"
    assert batch.refresh_status() == BatchStatus.COMPLETED
    assert batch.progress_percent == 100.0

    batch.items[1].state = "failed"
    assert batch.refresh_status() == BatchStatus.PARTIAL

    batch.items[0].state = "failed"
    assert batch.refresh_status() == BatchStatus.FAILED

    batch.items[0].state = "cancelled"
    batch.items[1].state = "cancelled"
    assert batch.refresh_status() == BatchStatus.CANCELLED


def test_batch_summary_text_and_counts() -> None:
    batch = Batch(
        batch_id="20261105_101010_abc",
        items=[BatchItem(url="u1", state="completed"), BatchItem(url="u2", state="failed", error="boom")],
    )
    batch.refresh_status()
    assert (batch.total, batch.success_count, batch.failed_count, batch.cancelled_count) == (2, 1, 1, 0)
    assert batch.done_count == 2 and batch.pending_count == 0
    assert len(batch.failed_items) == 1
    summary = batch.summary_text()
    assert "总 2" in summary and "成功 1" in summary and "失败 1" in summary


def test_batch_roundtrip() -> None:
    batch = Batch(batch_id="b1", source_url="https://example.com/@x", items=[BatchItem(url="u1", task_id="t1")])
    restored = Batch.from_dict(batch.as_dict())
    assert restored is not None
    assert restored.batch_id == "b1"
    assert restored.items[0].url == "u1"
    assert restored.items[0].task_id == "t1"
    assert Batch.from_dict({"no_id": 1}) is None


def test_classify_error() -> None:
    assert classify_error("ERROR: Sign in to confirm you're not a bot") == "auth"
    assert classify_error("HTTP Error 429: Too Many Requests") == "rate_limited"
    assert classify_error("curl: (28) timed out") == "network"
    assert classify_error("ERROR: 404 Not Found") == "not_found"
    assert classify_error("No video formats found") == "no_video"
    assert classify_error("已取消") == "cancelled"
    assert classify_error("") == "unknown"
    assert classify_error("别的新错误") == "unknown"


# ---------------------------------------------------------------------------
# 提交与计数
# ---------------------------------------------------------------------------
def test_submit_creates_batch_and_persists(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    scripted.script = [ProcessOutcome(exit_code=0, lines=[])] * 4

    batch = manager.submit(_entries(2), _options(tmp_path), source_url="https://space.bilibili.com/123/video")

    try:
        assert batch.total == 2
        assert all(item.task_id for item in batch.items), "每条都必须有真实任务 id"
        assert batch.platform == "profile"
        assert store.path.is_file(), "批次状态必须落盘"
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        assert raw["batches"][0]["batch_id"] == batch.batch_id
        assert [item["url"] for item in raw["batches"][0]["items"]] == [e.url for e in _entries(2)]
        assert not list(store.path.parent.glob("*.tmp")), "原子写不能留下临时文件"
    finally:
        service.shutdown(timeout=2.0)


def test_counts_success(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    clips = [tmp_path / "out" / f"clip{i}.mp4" for i in (1, 2)]
    scripted.files = list(clips)
    scripted.script = [
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clips[0]}"]),
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clips[1]}"]),
    ]
    batch = manager.submit(_entries(2), _options(tmp_path))
    try:
        assert service.wait(timeout=10) is True
        manager.refresh(batch.batch_id)
        assert batch.success_count == 2
        assert batch.failed_count == 0
        assert batch.status == BatchStatus.COMPLETED
        assert all(item.final_path for item in batch.items)
    finally:
        service.shutdown(timeout=2.0)


def test_counts_failures(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    # 每个任务最多尝试 2 次（首次 + 1 次重试）
    scripted.script = [ProcessOutcome(exit_code=1, lines=["ERROR: video unavailable"])] * 4

    batch = manager.submit(_entries(2), _options(tmp_path))
    try:
        assert service.wait(timeout=10) is True
        manager.refresh(batch.batch_id)
        assert batch.failed_count == 2
        assert batch.success_count == 0
        assert batch.status == BatchStatus.FAILED
        assert "unavailable" in batch.failed_items[0].error
    finally:
        service.shutdown(timeout=2.0)


def test_partial_status(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    clip = tmp_path / "out" / "ok.mp4"
    scripted.files = [clip]
    scripted.script = [
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clip}"]),
        ProcessOutcome(exit_code=1, lines=["ERROR: 404 Not Found"]),
        ProcessOutcome(exit_code=1, lines=["ERROR: 404 Not Found"]),
    ]
    batch = manager.submit(_entries(2), _options(tmp_path, concurrency=1))
    try:
        assert service.wait(timeout=10) is True
        manager.refresh(batch.batch_id)
        assert (batch.success_count, batch.failed_count) == (1, 1)
        assert batch.status == BatchStatus.PARTIAL
    finally:
        service.shutdown(timeout=2.0)


def test_cancel_whole_batch(blocking, tmp_path: Path) -> None:
    service = _service(blocking)
    manager, _store = _manager(service, tmp_path)
    batch = manager.submit(_entries(3), _options(tmp_path, concurrency=1))
    try:
        assert blocking.started.wait(5.0), "第一个任务应已开始"
        cancelled = manager.cancel(batch.batch_id)
        assert cancelled >= 1
        assert service.wait(timeout=10) is True
        manager.refresh(batch.batch_id)

        assert all(item.is_terminal for item in batch.items), "整批取消后不允许还有条目挂在 pending"
        assert batch.cancelled_count == 3
        assert batch.status == BatchStatus.CANCELLED
        assert batch.finish_reason == "用户取消整批"
    finally:
        service.shutdown(timeout=2.0)


def test_cancel_unknown_batch_returns_zero(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    try:
        assert manager.cancel("不存在的批次") == 0
    finally:
        service.shutdown(timeout=2.0)


def test_on_changed_callback_fires(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    seen: list[str] = []
    manager = ProfileBatchManager(service, store=store, on_changed=lambda batch: seen.append(batch.status))
    manager.attach()
    clip = tmp_path / "out" / "one.mp4"
    scripted.files = [clip]
    scripted.script = [ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{clip}"])]

    manager.submit(_entries(1), _options(tmp_path))
    try:
        assert service.wait(timeout=10) is True
        manager.refresh(manager.batches()[0].batch_id)
        assert seen, "批次变化必须通知 UI"
        assert BatchStatus.COMPLETED in seen
    finally:
        service.shutdown(timeout=2.0)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------
def test_store_missing_file_is_empty(tmp_path: Path) -> None:
    store = BatchStore(tmp_path / "nope" / BATCHES_FILE_NAME)
    assert store.load() == []
    assert store.get("x") is None


def test_store_handles_corrupt_json(tmp_path: Path) -> None:
    path = tmp_path / "batches.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    store = BatchStore(path)
    assert store.load() == [], "损坏文件必须按空处理，不能抛给 UI"


def test_store_save_is_atomic_and_sorted(tmp_path: Path) -> None:
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    older = Batch(batch_id="old", updated_at="2020-01-01 00:00:00")
    newer = Batch(batch_id="new", updated_at="2026-01-01 00:00:00")

    assert store.save([older, newer]) is True
    assert not list(store.path.parent.glob("*.tmp"))
    reloaded = store.load()
    assert [batch.batch_id for batch in reloaded] == ["new", "old"], "按更新时间倒序"


def test_store_upsert_updates_existing(tmp_path: Path) -> None:
    store = BatchStore(tmp_path / "batches.json")
    batch = Batch(batch_id="b1", items=[BatchItem(url="u1")])
    store.upsert(batch)
    batch.items[0].state = "completed"
    store.upsert(batch)

    batches = store.load()
    assert len(batches) == 1, "upsert 必须替换而不是追加"
    assert batches[0].items[0].state == "completed"


def test_default_batches_path_is_under_history() -> None:
    path = default_batches_path()
    assert path.name == BATCHES_FILE_NAME
    assert path.parent.name == "history"


def test_submit_empty_entries_still_creates_batch(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    try:
        batch = manager.submit([], _options(tmp_path))
        assert batch.total == 0
        assert batch.status == BatchStatus.PENDING
    finally:
        service.shutdown(timeout=2.0)


def test_task_state_mapping_covers_service_states() -> None:
    """``TaskState`` 必须全部能映射到条目状态（否则计数会漏）。"""
    from app.services.downloader.profile_batch import _ITEM_STATE_BY_TASK

    assert set(_ITEM_STATE_BY_TASK) == set(TaskState)


# ---------------------------------------------------------------------------
# 批次断点恢复：心跳 / 废弃判定 / 未完成清单 / 续跑 / prune / 重启读回
# ---------------------------------------------------------------------------
_FMT = "%Y-%m-%d %H:%M:%S"

#: 条目已完成的状态值（与 ``profile_batch.ITEM_COMPLETED`` 相同；单独写字面量
#: 是为了让「跳过已成功条目」这条断言不依赖被测模块自己的常量）
COMPLETED_STATE = "completed"


def _stamp(offset_seconds: float) -> str:
    """把「距今 N 秒」写成批次状态里用的时间文本。"""
    import time as _time

    return _time.strftime(_FMT, _time.localtime(_time.time() + offset_seconds))


def _batch_with(
    batch_id: str = "b1",
    *,
    states: tuple[str, ...] = ("completed", "pending"),
    status: str = BatchStatus.RUNNING,
    heartbeat: str | None = None,
    **extra: object,
) -> Batch:
    items = [
        BatchItem(url=f"https://www.bilibili.com/video/BV{index:010d}", state=state)
        for index, state in enumerate(states, start=1)
    ]
    if "items" in extra:                      # 允许显式覆盖（如空批次）
        items = list(extra.pop("items"))      # type: ignore[arg-type]
    batch = Batch(batch_id=batch_id, platform="profile", status=status, items=items, **extra)  # type: ignore[arg-type]
    batch.last_heartbeat = _stamp(0) if heartbeat is None else heartbeat
    return batch


# ---- 心跳往返 ------------------------------------------------------------
def test_heartbeat_roundtrip_through_batches_json(tmp_path: Path) -> None:
    """心跳写进 ``batches.json``，换一个 store 读回来还在。"""
    store = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME)
    batch = _batch_with(heartbeat=_stamp(0))
    assert store.upsert(batch) is True

    reloaded = BatchStore(tmp_path / "history" / BATCHES_FILE_NAME).get("b1")
    assert reloaded is not None
    assert reloaded.last_heartbeat == batch.last_heartbeat != "", "心跳必须落盘并可读回"
    assert reloaded.heartbeat_age() < 60, "刚写的心跳应该很小"


def test_manager_heartbeat_updates_and_throttles(scripted, tmp_path: Path) -> None:
    """管理器刷心跳：``force=True`` 一定写盘，普通调用按间隔节流。"""
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    scripted.script = [ProcessOutcome(exit_code=0, lines=[])] * 4
    batch = manager.submit(_entries(1), _options(tmp_path))
    try:
        before = batch.last_heartbeat
        assert manager.heartbeat(batch.batch_id, force=True) is True
        assert batch.last_heartbeat >= before
        assert BatchStore(store.path).get(batch.batch_id).last_heartbeat, "心跳应已落盘"
        # 紧接着的非 force 调用应被节流（不写盘）
        assert manager.heartbeat(batch.batch_id) is False
        assert manager.heartbeat("不存在的批次", force=True) is False
    finally:
        service.shutdown(timeout=2.0)


def test_heartbeat_thread_ticks_active_batches(scripted, tmp_path: Path) -> None:
    """后台心跳线程真的会周期性调用 ``heartbeat``（不靠 sleep 猜时间）。"""
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    try:
        manager._batches["live"] = _batch_with("live", status=BatchStatus.RUNNING,
                                               heartbeat=_stamp(0))
        calls: list[str] = []

        def fake_heartbeat(batch_id: str, *, force: bool = False) -> bool:
            calls.append(batch_id)
            return True

        manager.heartbeat = fake_heartbeat  # type: ignore[method-assign]
        manager.start_heartbeat(interval=0.05)
        deadline = time.time() + 3.0
        while time.time() < deadline and not calls:
            time.sleep(0.02)
        manager.stop_heartbeat()
        assert calls and calls[0] == "live", "心跳线程必须刷进行中的批次"
        assert manager._heartbeat_thread is None
    finally:
        service.shutdown(timeout=2.0)


def test_heartbeat_skipped_for_terminal_batch(scripted, tmp_path: Path) -> None:
    """已终结的批次不再刷心跳（否则看起来像"刚动过"）。"""
    service = _service(scripted)
    manager, _store = _manager(service, tmp_path)
    batch = manager.submit([], _options(tmp_path))
    try:
        batch.status = BatchStatus.COMPLETED
        assert manager.heartbeat(batch.batch_id, force=True) is False
    finally:
        service.shutdown(timeout=2.0)


# ---- looks_abandoned 正例 / 反例 -----------------------------------------
def test_looks_abandoned_positive_when_heartbeat_stale() -> None:
    batch = _batch_with(status=BatchStatus.RUNNING, heartbeat=_stamp(-3600))
    assert looks_abandoned(batch) is True
    assert batch.looks_abandoned(threshold=30) is True
    assert heartbeat_age_seconds(batch) >= 3500


def test_looks_abandoned_negative_when_heartbeat_fresh() -> None:
    batch = _batch_with(status=BatchStatus.RUNNING, heartbeat=_stamp(0))
    assert looks_abandoned(batch) is False
    assert batch.looks_abandoned(threshold=ABANDON_AFTER_SECONDS) is False


def test_looks_abandoned_ignores_terminal_and_empty_batches() -> None:
    """已终结 / 没有任何心跳记录的批次不能算「中断现场」。"""
    finished = _batch_with(status=BatchStatus.COMPLETED, heartbeat=_stamp(-7200))
    assert looks_abandoned(finished) is False
    never = _batch_with(status=BatchStatus.RUNNING, heartbeat="")
    never.updated_at = _stamp(0)
    never.created_at = _stamp(0)
    assert looks_abandoned(never) is False, "没有心跳时回落到 updated_at，不该直接判废弃"


# ---- find_unfinished ----------------------------------------------------
def test_find_unfinished_lists_only_unfinished(tmp_path: Path) -> None:
    """只列未完成 / 中断 / 废弃；全成功的批次不出现；已恢复的也不出现。"""
    store = BatchStore(tmp_path / BATCHES_FILE_NAME)
    # 20 分钟无心跳：超过默认阈值（10 分钟）但不到 3 倍 → interrupted
    running_stale = _batch_with("stale", status=BatchStatus.RUNNING, heartbeat=_stamp(-1200))
    running_fresh = _batch_with("fresh", status=BatchStatus.RUNNING, heartbeat=_stamp(0))
    completed = _batch_with("done", status=BatchStatus.COMPLETED, heartbeat=_stamp(-7200),
                            states=("completed", "completed"))
    partial = _batch_with("partial", status=BatchStatus.PARTIAL, heartbeat=_stamp(-7200),
                          states=("completed", "failed"))
    recovered = _batch_with("recovered", status=BatchStatus.RUNNING,
                            heartbeat=_stamp(-3600), recovered_to="new-batch")
    store.save([running_stale, running_fresh, completed, partial, recovered])

    found = find_unfinished(BatchStore(store.path))
    ids = [item.batch_id for item in found]
    assert "done" not in ids, "全部成功的批次不该出现在恢复列表"
    assert "recovered" not in ids, "已经续跑过的批次不该再被列出"
    assert "stale" in ids and "partial" in ids and "fresh" in ids

    kinds = {item.batch_id: item.kind for item in found}
    assert kinds["stale"] == RECOVERY_INTERRUPTED
    assert kinds["fresh"] == RECOVERY_RUNNING
    assert kinds["partial"] == RECOVERY_FINISHED

    by_id = {item.batch_id: item for item in found}
    assert by_id["stale"].resumable is True
    assert by_id["fresh"].resumable is False, "心跳仍新鲜的批次不能恢复（会重复下载）"


def test_find_unfinished_marks_long_stale_as_abandoned(tmp_path: Path) -> None:
    batch = _batch_with("old", status=BatchStatus.RUNNING, heartbeat=_stamp(-3600))
    found = find_unfinished([batch], threshold=60.0)
    assert [item.kind for item in found] == [RECOVERY_ABANDONED]
    assert found[0].resumable is True


class _StubManager:
    """只实现 ``find_unfinished`` 需要的两个接口，避免起真实下载服务。"""

    def __init__(self, batches: list[Batch], active: list[str]) -> None:
        self._batches = batches
        self._active = active

    def batches(self, *, limit: int = 20):  # noqa: ANN201
        return list(self._batches)[:limit]

    def active_batch_ids(self) -> list[str]:
        return list(self._active)

    find_unfinished = ProfileBatchManager.find_unfinished


def test_manager_find_unfinished_downgrades_live_batch() -> None:
    """本进程内存里活着的批次即便心跳过期，也只能标成 running（不可恢复）。"""
    batch = _batch_with("live", status=BatchStatus.RUNNING, heartbeat=_stamp(-3600))
    manager = _StubManager([batch], ["live"])
    found = manager.find_unfinished()
    assert [(item.batch_id, item.kind) for item in found] == [("live", RECOVERY_RUNNING)]
    assert found[0].resumable is False, "本进程正在跑的批次不许被认为可恢复"
    assert manager.find_unfinished(include_running=False) == []


# ---- 续跑计划：不重下已完成 ---------------------------------------------
def test_resume_plan_skips_completed_items() -> None:
    """``resume_plan`` 只把非 completed 的条目放进续跑清单（核心保证）。"""
    batch = _batch_with(states=("completed", "failed", "pending", "cancelled"))
    plan = resume_plan(batch)
    assert [item.url for item in plan.skip_completed] == [batch.items[0].url]
    assert [item.url for item in plan.resume_items] == [
        batch.items[1].url,
        batch.items[2].url,
    ], "失败与待做的都要续跑"
    assert plan.resume_count == 2 and plan.skipped_count == 2
    assert plan.has_work is True


def test_resume_plan_retry_cancelled_is_opt_in() -> None:
    batch = _batch_with(states=("completed", "cancelled"))
    assert resume_plan(batch).resume_count == 0
    assert resume_plan(batch, retry_cancelled=True).resume_count == 1


def test_resume_only_submits_remaining_entries(scripted, tmp_path: Path) -> None:
    """★ 恢复不重复下载已成功条目：假任务队列只收到剩余那几条。"""
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    submitted: list[str] = []
    original_submit = service.submit

    def spy_submit(url, options, **kwargs):  # noqa: ANN001, ANN003
        submitted.append(str(url))
        return original_submit(url, options, **kwargs)

    service.submit = spy_submit  # type: ignore[method-assign]
    scripted.script = [ProcessOutcome(exit_code=0, lines=[])] * 8

    entries = _entries(4)
    old = Batch(
        batch_id="old-batch",
        source_url="https://space.bilibili.com/123/video",
        status=BatchStatus.RUNNING,
        items=[
            BatchItem(url=entries[0].url, title=entries[0].title, state=COMPLETED_STATE,
                      final_path=str(tmp_path / "out" / "a.mp4")),
            BatchItem(url=entries[1].url, title=entries[1].title, state="failed", error="429"),
            BatchItem(url=entries[2].url, title=entries[2].title, state=COMPLETED_STATE),
            BatchItem(url=entries[3].url, title=entries[3].title, state="pending"),
        ],
    )
    old.last_heartbeat = _stamp(-3600)     # 心跳过期 → 判定为中断现场
    store.upsert(old)

    try:
        new_batch = manager.resume("old-batch", _options(tmp_path))
        assert new_batch is not None, "心跳过期的未完成批次必须能恢复"
        assert new_batch.parent_batch_id == "old-batch"
        assert submitted == [entries[1].url, entries[3].url], (
            "只允许提交失败 + 待做两条；已成功的两条绝不能重新下载"
        )
        assert new_batch.total == 2
        assert service.wait(timeout=10) is True

        # 原批次被标记为已恢复，不再出现在候选里
        assert store.get("old-batch").recovered_to == new_batch.batch_id
        assert find_unfinished(BatchStore(store.path)) == [] or all(
            item.batch_id != "old-batch" for item in find_unfinished(BatchStore(store.path))
        )
    finally:
        service.shutdown(timeout=2.0)


def test_resume_refuses_fresh_running_batch(scripted, tmp_path: Path) -> None:
    """心跳仍新鲜的批次不给恢复（否则同一批会被下两遍）。"""
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    batch = _batch_with("live", status=BatchStatus.RUNNING, heartbeat=_stamp(0),
                        source_url="https://space.bilibili.com/123/video")
    store.upsert(batch)
    try:
        assert manager.resume("live", _options(tmp_path)) is None
        assert manager.resume("不存在", _options(tmp_path)) is None
    finally:
        service.shutdown(timeout=2.0)


def test_resume_refuses_when_nothing_left(scripted, tmp_path: Path) -> None:
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    batch = _batch_with("almost", status=BatchStatus.PARTIAL,
                        states=("completed", "completed"), heartbeat=_stamp(-3600))
    store.upsert(batch)
    try:
        assert manager.resume("almost", _options(tmp_path)) is None, "没有剩余条目时不该建新批次"
    finally:
        service.shutdown(timeout=2.0)


# ---- prune --------------------------------------------------------------
def test_manager_plan_reports_done_failed_pending(tmp_path: Path) -> None:
    """从 ``batches.json`` 取回三分账：已完成 / 失败 / 待做。"""
    store = BatchStore(tmp_path / BATCHES_FILE_NAME)
    batch = _batch_with("three-way", status=BatchStatus.RUNNING,
                        states=("completed", "failed", "pending"), heartbeat=_stamp(-3600))
    store.upsert(batch)
    service = _service(ScriptedRunner)
    try:
        manager = ProfileBatchManager(service, store=BatchStore(store.path))
        plan = manager.plan("three-way")
        assert plan is not None
        assert [item.state for item in plan.skip_completed] == ["completed"]
        assert [item.state for item in plan.resume_items] == ["failed", "pending"]
        assert plan.resume_count == 2 and len(plan.skip_completed) == 1
        assert manager.plan("不存在") is None
    finally:
        service.shutdown(timeout=2.0)


def test_prune_never_removes_active_batches(tmp_path: Path) -> None:
    """进行中的批次无论多旧都必须留下（它就是断点）。"""
    store = BatchStore(tmp_path / BATCHES_FILE_NAME)
    active_old = _batch_with("active-old", status=BatchStatus.RUNNING,
                             heartbeat=_stamp(-86400 * 400), items=())
    active_old.updated_at = _stamp(-86400 * 400)
    finished_old = _batch_with("done-old", status=BatchStatus.COMPLETED,
                               states=("completed",), heartbeat=_stamp(-86400 * 400))
    finished_old.updated_at = _stamp(-86400 * 400)
    recent = _batch_with("recent", status=BatchStatus.COMPLETED,
                         states=("completed",), heartbeat=_stamp(0))
    store.save([active_old, finished_old, recent])

    removed = store.prune(keep=5, max_age_days=30)
    ids = [batch.batch_id for batch in BatchStore(store.path).load()]
    assert "active-old" in ids, "进行中的批次不许删"
    assert "recent" in ids
    assert "done-old" not in ids, "过期的终结批次应被清掉"
    assert removed == 1


def test_prune_respects_keep_cap_for_finished_only(tmp_path: Path) -> None:
    store = BatchStore(tmp_path / BATCHES_FILE_NAME)
    batches = []
    for index in range(6):
        item = _batch_with(f"done-{index}", status=BatchStatus.COMPLETED,
                           states=("completed",), heartbeat=_stamp(0))
        item.updated_at = _stamp(-index)
        batches.append(item)
    live = _batch_with("live", status=BatchStatus.RUNNING, items=(), heartbeat=_stamp(0))
    store.save(batches + [live])

    store.prune(keep=3, max_age_days=3650)
    ids = {batch.batch_id for batch in BatchStore(store.path).load()}
    assert "live" in ids, "进行中的批次占名额但不该被删"
    assert len(ids) == 3, f"保留名额按 keep 生效，实际 {sorted(ids)}"


def test_prune_does_not_touch_run_logs(tmp_path: Path) -> None:
    """prune 只动批次记录：同目录下的 ``run-*.log`` 与主日志都不许被删。"""
    history = tmp_path / "history"
    history.mkdir(parents=True)
    store = BatchStore(history / BATCHES_FILE_NAME)
    old = _batch_with("done-old", status=BatchStatus.COMPLETED, states=("completed",),
                      heartbeat=_stamp(-86400 * 100))
    old.updated_at = _stamp(-86400 * 100)
    store.save([old])

    keep_files = [history / "run-20200101-000000.log", history / "unifiedmedia.log"]
    for path in keep_files:
        path.write_text("x", encoding="utf-8")

    store.prune(keep=1, max_age_days=30)
    assert all(path.is_file() for path in keep_files), "清理批次时不许误删运行日志 / 主日志"


def test_prune_run_logs_only_removes_run_logs(tmp_path: Path) -> None:
    """★ 清旧运行日志时只删 ``run-*.log``：主日志与滚动备份必须原样保留。"""
    service = _service(ScriptedRunner)
    ScriptedRunner.script = []
    ScriptedRunner.files = []
    manager, _store = _manager(service, tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    main_log = logs / "unifiedmedia.log"
    backups = [logs / f"unifiedmedia.log.{index}" for index in range(1, 4)]
    old_runs = [logs / f"run-2020010{index}-000000.log" for index in range(1, 4)]
    fresh_run = logs / "run-20260101-000000.log"
    for path in [main_log, fresh_run, *backups, *old_runs]:
        path.write_text("x", encoding="utf-8")
    # mtime 显式设定，避免「同一秒创建」导致保留谁不确定
    for path in old_runs:
        os.utime(path, (1_000_000_000, 1_000_000_000))
    for path in [main_log, *backups]:
        os.utime(path, (2_000_000_000, 2_000_000_000))
    os.utime(fresh_run, (2_000_000_100, 2_000_000_100))
    try:
        removed = manager.prune_run_logs(logs, keep=1)
        assert removed == 3, f"应只删多余的 run-*.log，实际删了 {removed} 个"
        assert main_log.is_file(), "主日志绝不能被清理"
        assert all(path.is_file() for path in backups), "滚动备份也必须保留"
        assert fresh_run.is_file(), "最新一次运行日志必须保留"
        assert not any(path.exists() for path in old_runs)
    finally:
        service.shutdown(timeout=2.0)


# ---- 重启后读回 ---------------------------------------------------------
def test_manager_reads_batches_back_after_restart(scripted, tmp_path: Path) -> None:
    """写文件 → 新建 manager → 能读回批次与条目状态（进程重启的模拟）。"""
    service = _service(scripted)
    manager, store = _manager(service, tmp_path)
    scripted.script = [ProcessOutcome(exit_code=0, lines=[])] * 2
    batch = manager.submit(_entries(2), _options(tmp_path))
    batch.items[0].state = COMPLETED_STATE
    batch.items[1].state = "failed"
    manager._persist(batch)
    service.shutdown(timeout=2.0)

    # 全新 service + manager（模拟重启）
    service2 = _service(scripted)
    manager2 = ProfileBatchManager(
        service2, store=BatchStore(store.path)
    )
    try:
        restored = manager2.batch(batch.batch_id)
        assert restored is not None
        assert [item.state for item in restored.items] == [COMPLETED_STATE, "failed"]
        assert manager2.batches()[0].batch_id == batch.batch_id
        plan = resume_plan(restored)
        assert plan.resume_urls, "重启后仍要能算出剩余条目"
        assert restored.items[0].url not in plan.resume_urls
    finally:
        service2.shutdown(timeout=2.0)

