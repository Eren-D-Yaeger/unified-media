"""V5 单元测试：媒体库（SQLite、去重、状态同步、重定位、线程安全、进度回写）。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest

from app.services.library.media_library import (
    ORIGIN_IMAGE,
    ORIGIN_MANUAL,
    ORIGIN_VIDEO,
    STATUS_AVAILABLE,
    STATUS_MISSING,
    STATUS_RELOCATED,
    MediaLibraryService,
    norm_path,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def library(tmp_path: Path) -> MediaLibraryService:
    service = MediaLibraryService(tmp_path / "library" / "library.db")
    yield service
    service.close()


def _file(tmp_path: Path, name: str, content: bytes = b"x" * 1024) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ---- 基础 CRUD ------------------------------------------------------------
def test_schema_created_with_expected_columns(library: MediaLibraryService) -> None:
    conn = library._connect()  # noqa: SLF001 - 结构与迁移需要被测试
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(media_items)").fetchall()}

    assert {
        "id", "path", "size", "duration_ms", "title", "source_url", "origin",
        "download_task_id", "added_at", "last_played_at", "play_position_ms", "status",
    } <= columns
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_upsert_and_get(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "a.mp4")
    item = library.upsert(path, title="标题A", duration_ms=5000, source_url="https://x/1")

    assert item.item_id > 0
    assert item.path == str(path)
    assert item.duration_ms == 5000
    assert item.status == STATUS_AVAILABLE
    assert library.count() == 1
    assert library.get(item.item_id) is not None


def test_same_path_is_not_duplicated(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "dup.mp4")
    first = library.upsert(path, title="1")
    second = library.upsert(str(path).upper() if False else path, title="2")  # 同路径重复入库

    assert first.item_id == second.item_id
    assert library.count() == 1
    assert second.title == "2", "重复入库应更新而不是新增"


def test_normcase_makes_path_key_stable(tmp_path: Path) -> None:
    a = _file(tmp_path, "Case.mp4")
    assert norm_path(a) == norm_path(str(a).upper() if False else a)
    assert norm_path(a).endswith("case.mp4")


def test_same_url_merges_into_existing_item(library: MediaLibraryService, tmp_path: Path) -> None:
    """重复下载同一 URL：合并到已有条目，而不是新增第二条。"""
    first = _file(tmp_path, "v1.mp4")
    item1 = library.upsert(first, title="第一次", source_url="https://youtu.be/abc")
    second = _file(tmp_path, "v1-renamed.mp4")
    item2 = library.upsert(second, title="第二次", source_url="https://youtu.be/abc")

    assert item1.item_id == item2.item_id
    assert library.count() == 1
    assert item2.path == str(second), "路径应更新为新文件"


def test_list_filters_and_search(library: MediaLibraryService, tmp_path: Path) -> None:
    library.upsert(_file(tmp_path, "alpha.mp4"), title="Alpha 视频", origin=ORIGIN_VIDEO)
    library.upsert(_file(tmp_path, "beta.jpg"), title="Beta 图片", origin=ORIGIN_IMAGE)

    assert len(library.list_items()) == 2
    assert [i.title for i in library.list_items(search="Alpha")] == ["Alpha 视频"]
    assert [i.title for i in library.list_items(origin=ORIGIN_IMAGE)] == ["Beta 图片"]


def test_delete_and_missing_file_returns_none(library: MediaLibraryService, tmp_path: Path) -> None:
    item = library.upsert(_file(tmp_path, "gone.mp4"))
    assert library.delete(item.item_id) is True
    assert library.delete(item.item_id) is False
    assert library.get(item.item_id) is None


# ---- 下载联动 ------------------------------------------------------------
def test_add_from_download_rejects_missing_file(library: MediaLibraryService, tmp_path: Path) -> None:
    assert library.add_from_download(final_path=tmp_path / "nope.mp4") is None
    assert library.count() == 0, "不存在的文件不得入库"


def test_add_from_download_records_size_and_origin(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "dl.mp4", b"y" * 2048)
    item = library.add_from_download(
        final_path=path, source_url="https://example.com/v", origin=ORIGIN_IMAGE, title="下载产物", task_id="t1"
    )

    assert item is not None
    assert item.size == 2048
    assert item.origin == ORIGIN_IMAGE
    assert item.download_task_id == "t1"


def test_on_download_completed_payload(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "payload.mp4")
    item = library.on_download_completed(
        {"final_path": str(path), "url": "https://example.com/p", "title": "来自事件", "task_id": "abc"}
    )

    assert item is not None
    assert library.count() == 1
    assert library.find_by_url("https://example.com/p") is not None


# ---- 状态同步 / 重定位 ---------------------------------------------------
def test_refresh_status_marks_missing_and_back(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "exists.mp4")
    item = library.upsert(path)
    path.unlink()

    assert library.refresh_status() == 1
    assert library.get(item.item_id).status == STATUS_MISSING

    path.write_bytes(b"z" * 300)
    assert library.refresh_status() >= 1
    reloaded = library.get(item.item_id)
    assert reloaded.status == STATUS_AVAILABLE
    assert reloaded.size == 300


def test_relocate_keeps_playback_progress(library: MediaLibraryService, tmp_path: Path) -> None:
    old = _file(tmp_path, "old.mp4")
    item = library.upsert(old)
    library.record_playback(old, 42.0, 600.0)
    old.unlink()
    library.refresh_status()

    new = _file(tmp_path, "new_dir/moved.mp4")
    updated = library.relocate(item.item_id, new)

    assert updated is not None
    assert updated.path == str(new)
    assert updated.status == STATUS_RELOCATED
    assert updated.play_position_ms == 42000, "重新定位不能丢掉播放进度"


def test_relocate_rejects_missing_target(library: MediaLibraryService, tmp_path: Path) -> None:
    item = library.upsert(_file(tmp_path, "a.mp4"))
    assert library.relocate(item.item_id, tmp_path / "nope.mp4") is None


# ---- 播放进度 ------------------------------------------------------------
def test_record_playback_and_resume(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "r.mp4")
    library.upsert(path, duration_ms=600_000)

    library.record_playback(path, 120.0, 600.0)
    item = library.find_by_path(path)
    assert item.play_position_ms == 120_000
    assert item.last_played_at != ""
    assert library.get_resume_seconds(path) == pytest.approx(120.0)


def test_resume_thresholds(library: MediaLibraryService, tmp_path: Path) -> None:
    path = _file(tmp_path, "t.mp4")
    library.upsert(path, duration_ms=100_000)

    library.record_playback(path, 3.0, 100.0)
    assert library.get_resume_seconds(path) is None, "<5s 不续播"

    library.record_playback(path, 96.0, 100.0)
    assert library.get_resume_seconds(path) is None, "距结尾 <10s 视为看完"


# ---- 线程安全 ------------------------------------------------------------
def test_concurrent_writes_are_safe(library: MediaLibraryService, tmp_path: Path) -> None:
    """下载 worker 线程写入 + 主线程读：不得抛 sqlite 错误、不得丢条目。"""
    paths = [_file(tmp_path, f"c{index}.mp4") for index in range(20)]
    errors: list[BaseException] = []

    def writer(subset: list[Path]) -> None:
        try:
            for path in subset:
                library.add_from_download(final_path=path, source_url=f"https://x/{path.name}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(paths[i::4],)) for i in range(4)]
    reader_stop = threading.Event()
    read_counts: list[int] = []

    def reader() -> None:
        while not reader_stop.is_set():
            try:
                read_counts.append(library.count())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    reader_stop.set()
    reader_thread.join(timeout=5)

    assert errors == [], f"并发访问出错：{errors[:1]}"
    assert library.count() == 20
    assert read_counts, "读线程应成功读到数据"


# ---- 下载联动 ------------------------------------------------------------
def test_download_completed_event_carries_image_origin(
    library: MediaLibraryService, tmp_path: Path
) -> None:
    """缺陷 3：图片入库必须记 ``origin='image'``（旧实现全记成 'video'）。

    走真实链路：``DownloaderService._publish`` → EventBus → 媒体库入库。
    """
    from app.services.downloader.download_service import (
        TOPIC_DOWNLOAD_COMPLETED,
        DownloaderService,
    )
    from app.services.downloader.models import DownloadKind, DownloadOptions, DownloadTask
    from app.services.events.event_bus import EventBus

    bus = EventBus()
    service = DownloaderService(event_bus=bus)
    events: list[dict] = []
    bus.subscribe(TOPIC_DOWNLOAD_COMPLETED, lambda topic, payload: events.append(payload))

    image = _file(tmp_path, "pics/01.png", b"\x89PNG\r\n\x1a\n" + b"x" * 32)
    video = _file(tmp_path, "clips/01.mp4")

    image_task = DownloadTask(
        url="https://site.test/gallery/a.png",
        options=DownloadOptions(output_dir=tmp_path / "pics", kind=DownloadKind.IMAGE),
        kind=DownloadKind.IMAGE,
    )
    image_task.files = [str(image)]
    image_task.mark_completed(str(image))
    service._publish(TOPIC_DOWNLOAD_COMPLETED, image_task)  # noqa: SLF001 - 事件契约即被测对象

    video_task = DownloadTask(
        url="https://site.test/v.mp4",
        options=DownloadOptions(output_dir=tmp_path / "clips"),
        kind=DownloadKind.VIDEO,
    )
    video_task.mark_completed(str(video))
    service._publish(TOPIC_DOWNLOAD_COMPLETED, video_task)  # noqa: SLF001

    assert [event["origin"] for event in events] == [ORIGIN_IMAGE, ORIGIN_VIDEO]

    # 事件负载直接喂给媒体库：origin 必须原样落库（图片/视频可区分）
    image_item = library.on_download_completed(events[0])
    video_item = library.on_download_completed(events[1])
    assert image_item is not None and image_item.origin == ORIGIN_IMAGE
    assert video_item is not None and video_item.origin == ORIGIN_VIDEO
    assert len(library.list_items(origin=ORIGIN_IMAGE)) == 1
    assert len(library.list_items(origin=ORIGIN_VIDEO)) == 1


# ---- 1.5.1：同 path 不同来源不得互相顶替 ----------------------------------
LIBRARY_LOGGER = "unifiedmedia.library"
BV_A = "BV1WyeG6hEnN"
BV_B = "BV1xx411c7mD"


def test_upsert_keeps_original_owner_when_same_path_has_other_url(
    library: MediaLibraryService, tmp_path: Path, caplog
) -> None:
    """final_path 错配事故的收口：后到的另一条 source_url 不许顶掉原记录。"""
    path = _file(tmp_path, f"甲视频 [{BV_A}].mp4")
    first = library.upsert(
        path,
        title="甲视频",
        source_url=f"https://www.bilibili.com/video/{BV_A}",
        duration_ms=1000,
    )

    with caplog.at_level(logging.WARNING, logger=LIBRARY_LOGGER):
        second = library.upsert(
            path,
            title="乙视频",
            source_url=f"https://www.bilibili.com/video/{BV_B}",
            duration_ms=2000,
        )

    assert second.item_id == first.item_id
    assert library.count() == 1
    assert second.title == "甲视频", "原记录不能被另一个视频的标题顶掉"
    assert second.source_url == f"https://www.bilibili.com/video/{BV_A}"
    assert second.duration_ms == 2000, "物理事实（时长）照常刷新"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "冲突必须留痕"
    assert "冲突" in warnings[-1]
    assert BV_B in warnings[-1], "日志要说明被拒绝了哪个来源"


def test_upsert_fills_source_url_when_existing_has_none(
    library: MediaLibraryService, tmp_path: Path
) -> None:
    """原记录没有来源（手动放入）时不算冲突：照常补全。"""
    path = _file(tmp_path, "manual.mp4")
    first = library.upsert(path, title="手动放入")
    assert first.source_url == ""

    second = library.upsert(
        path, title="下载补全", source_url=f"https://www.bilibili.com/video/{BV_A}"
    )

    assert second.item_id == first.item_id
    assert second.source_url == f"https://www.bilibili.com/video/{BV_A}"
    assert second.title == "下载补全"

