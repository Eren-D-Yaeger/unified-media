"""小鹅通课程编排层：扫描 / 单节 / 批量 / 取消 / 历史 / 入库（全离线）。

``FakeClient`` 替掉网络层，``FakeDownloader`` 替掉 ``DownloaderService``：
被验证的是**我们这一侧**的编排与合规门禁，真实接口与真实 CDN 一律记 BLOCKED。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.services.downloader.models import DownloadKind, DownloadTask, TaskState
from app.services.downloader.xiaoe_service import (
    COURSE_OUTPUT_TEMPLATE,
    XiaoeError,
    XiaoeErrorCode,
    XiaoeMediaUrl,
    XiaoeOptions,
    XiaoeService,
    parse_course_url,
)

pytestmark = pytest.mark.unit

COURSE_URL = "https://xet.example.cn/p/course/ecourse/course_abc?app_id=app_test&sub_course_list_mode=0"
COOKIE = "ko_token=SECRET-TOKEN"

CHAPTERS = [
    {"chapter_title": "第一章", "resource_id": "chap_1"},
    {"chapter_title": "第二章", "resource_id": "chap_2"},
    {"chapter_title": "空章节", "resource_id": "chap_3"},
]
LESSONS = {
    "chap_1": [
        {"resource_title": "第1讲", "resource_id": "v_1", "resource_type": 3, "video_length": 60},
        {"resource_title": "讲义", "resource_id": "d_1", "resource_type": 51},
        {"resource_title": "直播回放", "resource_id": "l_1", "resource_type": 7},
    ],
    "chap_2": [
        {"resource_title": "第2讲", "resource_id": "v_2", "resource_type": 3},
    ],
    "chap_3": [],
}


class FakeClient:
    """按夹具返回的假客户端（记录调用，便于断言"没有发请求"）。"""

    def __init__(
        self,
        *,
        title: str = "测试课程",
        permission: int = 1,
        version_id: str = "ver_1",
        chapters: list[dict] | None = None,
        lessons: dict[str, list[dict]] | None = None,
        video_error: Exception | None = None,
        document_error: Exception | None = None,
        document: tuple[str, str] = ("https://cdn.example/file.pdf", "讲义.pdf"),
    ) -> None:
        self.title = title
        self.permission = permission
        self.version_id = version_id
        self.chapters = CHAPTERS if chapters is None else chapters
        self.lessons = LESSONS if lessons is None else lessons
        self.video_error = video_error
        self.document_error = document_error
        self.document = document
        self.calls: list[object] = []
        self.video_requests = 0
        self.document_requests = 0
        self.allow_drm_seen: list[bool] = []

    def fetch_course(self, course_id: str) -> tuple[str, int]:
        self.calls.append("course")
        return self.title, self.permission

    def resolve_version_id(self, course_id: str) -> str:
        self.calls.append("version")
        return self.version_id

    def fetch_chapters(self, course_id: str, version_id: str) -> list[dict]:
        self.calls.append("chapters")
        return self.chapters

    def fetch_lessons(self, course_id: str, version_id: str, chapter_id: str) -> list[dict]:
        self.calls.append(("lessons", chapter_id))
        return self.lessons.get(chapter_id, [])

    def resolve_video(self, lesson, *, allow_drm: bool = False) -> XiaoeMediaUrl:  # noqa: ANN001
        self.video_requests += 1
        self.allow_drm_seen.append(allow_drm)
        if self.video_error is not None:
            raise self.video_error
        return XiaoeMediaUrl(url=f"https://cdn.example/{lesson.resource_id}.m3u8", quality="720p_hls")

    def resolve_document(self, lesson) -> tuple[str, str]:  # noqa: ANN001
        self.document_requests += 1
        if self.document_error is not None:
            raise self.document_error
        return self.document


class FakeDownloader:
    """模拟 ``DownloaderService``：submit 造出文件并立即完成（或保持运行等待取消）。"""

    def __init__(self, *, pending: bool = False, fail: bool = False) -> None:
        self.pending = pending
        self.fail = fail
        self.tasks: dict[str, DownloadTask] = {}
        self.submitted: list[dict] = []
        self.cancelled: list[str] = []
        self._lock = threading.Lock()

    def submit(self, url, options, *, kind=None, title=""):  # noqa: ANN001, ANN201
        task = DownloadTask(url=str(url), options=options, kind=kind or options.kind, title=title)
        with self._lock:
            self.tasks[task.task_id] = task
            self.submitted.append(
                {"url": str(url), "options": options, "title": title, "kind": kind, "task_id": task.task_id}
            )
        task.mark_running()
        if self.pending:
            return task
        if self.fail:
            task.mark_failed("模拟下载失败")
            return task
        target = Path(options.output_dir) / f"{title}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video-bytes")
        task.mark_completed(str(target))
        return task

    def task(self, task_id: str):  # noqa: ANN201
        return self.tasks.get(task_id)

    def cancel(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        with self._lock:
            self.cancelled.append(task_id)
        if task is not None and not task.state.is_terminal:
            task.mark_cancelled()
        return True


def _service(
    tmp_path: Path,
    *,
    client: FakeClient | None = None,
    downloader: FakeDownloader | None = None,
    cookie: str = COOKIE,
    library=None,  # noqa: ANN001
) -> tuple[XiaoeService, FakeDownloader]:
    down = downloader or FakeDownloader()
    service = XiaoeService(
        downloader=down,
        library=library,
        cookie_provider=lambda: cookie,
        history_path=tmp_path / "history" / "xiaoe_history.json",
        client_factory=(lambda *args, **kwargs: client) if client is not None else None,
    )
    return service, down


def _options(tmp_path: Path, **kwargs) -> XiaoeOptions:  # noqa: ANN003
    data = {"save_dir": tmp_path / "course", "speed_label": "标准（推荐）"}
    data.update(kwargs)
    return XiaoeOptions(**data)


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
def test_scan_builds_two_level_catalog(tmp_path: Path) -> None:
    client = FakeClient()
    service, _down = _service(tmp_path, client=client)
    progress: list[tuple] = []
    catalog = service.scan(COURSE_URL, on_chapter=lambda *args: progress.append(args))

    assert catalog.title == "测试课程"
    assert catalog.chapter_count == 3
    assert [title for title, _count in catalog.chapters] == ["第一章", "第二章", "空章节"]
    assert [(title, count) for title, count in catalog.chapters] == [
        ("第一章", 2),
        ("第二章", 1),
        ("空章节", 0),
    ]
    assert [lesson.resource_id for lesson in catalog.lessons] == ["v_1", "d_1", "v_2"]
    assert progress == [
        (1, 3, "第一章", 2),
        (2, 3, "第二章", 1),
        (3, 3, "空章节", 0),
    ]


def test_scan_records_skipped_unsupported_type(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    assert len(catalog.skipped) == 1
    title, reason = catalog.skipped[0]
    assert title == "直播回放"
    assert "resource_type=7" in reason          # 显式跳过并留原因，不得静默


def test_scan_permission_denied_aborts_whole_course(tmp_path: Path) -> None:
    client = FakeClient(permission=0)
    service, down = _service(tmp_path, client=client)
    save_dir = tmp_path / "course"
    with pytest.raises(XiaoeError) as info:
        service.scan(COURSE_URL)
    assert info.value.code is XiaoeErrorCode.NO_PERMISSION
    # 只发了课程详情一个请求：没有版本/目录/媒体请求
    assert client.calls == ["course"]
    # 断言 0 文件、0 下载
    assert down.submitted == []
    assert list(save_dir.rglob("*")) == []


def test_scan_without_cookie_is_auth_expired(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient(), cookie="")
    with pytest.raises(XiaoeError) as info:
        service.scan(COURSE_URL)
    assert info.value.code is XiaoeErrorCode.AUTH_EXPIRED
    assert "cookies.txt" in str(info.value)


def test_scan_chapter_fallback_when_chapter_has_no_children(tmp_path: Path) -> None:
    """章节点自己没有子节点、但带 resource_type → 当作小节收下（§7.2）。"""
    chapters = [
        {"chapter_title": "单层课程", "resource_id": "chap_x", "resource_type": 3, "resource_title": "唯一一节"}
    ]
    client = FakeClient(chapters=chapters, lessons={})
    service, _down = _service(tmp_path, client=client)
    catalog = service.scan(COURSE_URL)
    assert catalog.lesson_count == 1
    lesson = catalog.lessons[0]
    assert lesson.resource_id == "chap_x"
    assert lesson.title == "唯一一节"
    assert lesson.is_video


def test_scan_stop_flag_marks_partial_catalog(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient())
    calls: list[int] = []

    def should_stop() -> bool:
        calls.append(1)
        return len(calls) > 1        # 第二章之前停

    catalog = service.scan(COURSE_URL, should_stop=should_stop)
    assert catalog.stopped is True
    assert catalog.chapter_count == 1
    assert [lesson.resource_id for lesson in catalog.lessons] == ["v_1", "d_1"]


def test_scan_empty_catalog_is_course_unavailable(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient(chapters=[], lessons={}))
    with pytest.raises(XiaoeError) as info:
        service.scan(COURSE_URL)
    assert info.value.code is XiaoeErrorCode.COURSE_UNAVAILABLE


# ---------------------------------------------------------------------------
# 单节：视频
# ---------------------------------------------------------------------------
def _first_video(catalog):  # noqa: ANN001, ANN202
    return next(lesson for lesson in catalog.lessons if lesson.is_video)


def test_download_video_submits_course_task(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)

    result = service.download_one(catalog, lesson, _options(tmp_path))

    assert result.ok and result.verified
    assert len(down.submitted) == 1
    submission = down.submitted[0]
    options = submission["options"]
    assert submission["kind"] is DownloadKind.COURSE
    assert submission["url"] == "https://cdn.example/v_1.m3u8"
    # G4：课程视频必须带 Referer，且是 host 根（不是课程页）
    assert options.referer == "https://xet.example.cn/"
    assert options.concurrent_fragments == 8          # 标准档位
    assert options.output_template == COURSE_OUTPUT_TEMPLATE
    assert "[%(id)s]" not in options.output_template
    # 落盘在「课程名/章节名」下，文件名是「03.标题」
    assert Path(submission["title"]) == Path("01.第1讲")
    assert result.final_path.endswith("01.第1讲.mp4")
    assert "测试课程" in result.final_path and "第一章" in result.final_path


def test_download_video_records_history_and_ingests(tmp_path: Path) -> None:
    from app.services.library.media_library import ORIGIN_COURSE, MediaLibraryService

    library = MediaLibraryService(tmp_path / "library.db")
    service, _down = _service(tmp_path, client=FakeClient(), library=library)
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)

    result = service.download_one(catalog, lesson, _options(tmp_path))
    assert result.ok

    # 历史：以 resource_id 为键，且文件仍在
    assert service.history().has("v_1")
    assert service.history().lookup("v_1") is not None

    # G1：入库 origin 必须是 course
    item = library.find_by_path(result.final_path)
    assert item is not None
    assert item.origin == ORIGIN_COURSE
    assert item.title == "第1讲"
    library.close()


def test_download_skips_already_downloaded(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)
    first = service.download_one(catalog, lesson, _options(tmp_path))
    assert first.ok

    second = service.download_one(catalog, lesson, _options(tmp_path))
    assert second.ok and second.skipped and second.already_existed
    assert second.error == "已下载过"
    assert len(down.submitted) == 1          # 第二次没有提交下载


def test_skip_downloaded_can_be_disabled(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)
    service.download_one(catalog, lesson, _options(tmp_path))
    service.download_one(catalog, lesson, _options(tmp_path, skip_downloaded=False))
    # 第二次会生成「（2）」让路文件
    assert len(down.submitted) == 2


def test_download_video_drm_blocked_submits_nothing(tmp_path: Path) -> None:
    client = FakeClient(
        video_error=XiaoeError(XiaoeErrorCode.DRM_BLOCKED, "小节「第1讲」该内容受版权保护（is_drm=1）")
    )
    service, down = _service(tmp_path, client=client)
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)

    result = service.download_one(catalog, lesson, _options(tmp_path))
    assert result.ok is False
    assert result.skipped is True             # 计入跳过，不计入失败
    assert "受版权保护" in result.error
    assert down.submitted == []               # 断言 0 次下载请求
    assert not any((tmp_path / "course").rglob("*"))


def test_download_respects_video_switch(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    lesson = _first_video(catalog)
    result = service.download_one(catalog, lesson, _options(tmp_path, download_video=False))
    assert result.skipped and result.error == "未启用视频下载"
    assert down.submitted == []


def test_download_without_cookie_reports_login(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    service._cookie_provider = lambda: ""      # 模拟登录态丢失
    result = service.download_one(catalog, _first_video(catalog), _options(tmp_path))
    assert result.ok is False and "cookies.txt" in result.error


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------
def test_submit_batch_downloads_all_and_reports(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    lessons = [lesson for lesson in catalog.lessons if lesson.is_video]

    done: list[str] = []
    progress: list[float] = []
    handle = service.submit_batch(
        catalog,
        lessons,
        _options(tmp_path),
        on_lesson_done=lambda lesson, result: done.append(lesson.key),
        on_progress=progress.append,
    )
    assert handle.wait(20) is True
    summary = handle.summary()
    assert summary["ok"] == 2
    assert summary["failed"] == 0
    assert summary["stopped"] is False
    assert summary["total"] == 2
    assert sorted(done) == ["v_1", "v_2"]
    assert len(down.submitted) == 2
    # 进度单调不回退，且最后到 100
    assert progress == sorted(progress)
    assert progress[-1] == pytest.approx(100.0)


def test_batch_document_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """文档下载失败（网络层）→ 计入 failed 并给出「已重试 3 次」文案。"""
    from app.services.downloader import xiaoe_service as module

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise XiaoeError(XiaoeErrorCode.NETWORK, "连接提前中断，只收到 5/10")

    monkeypatch.setattr(module, "fetch_document", boom)
    service, _down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    documents = [lesson for lesson in catalog.lessons if lesson.is_document]
    assert documents

    handle = service.submit_batch(catalog, documents, _options(tmp_path))
    assert handle.wait(20) is True
    summary = handle.summary()
    assert summary["failed"] == 1
    assert "已重试 3 次" in summary["details"][0][1]
    assert "连接提前中断" in summary["details"][0][1]


def test_batch_counts_drm_as_skipped_not_failed(tmp_path: Path) -> None:
    client = FakeClient(
        video_error=XiaoeError(XiaoeErrorCode.DRM_BLOCKED, "该内容受版权保护（is_drm=1）")
    )
    service, down = _service(tmp_path, client=client)
    catalog = service.scan(COURSE_URL)
    videos = [lesson for lesson in catalog.lessons if lesson.is_video]

    handle = service.submit_batch(catalog, videos, _options(tmp_path))
    assert handle.wait(20) is True
    summary = handle.summary()
    assert summary["skipped"] == 2 and summary["ok"] == 0 and summary["failed"] == 0
    assert down.submitted == []
    # 被拦下的内容必须出现在 details（不静默少文件）
    assert all("版权" in reason for _title, reason in summary["details"])


def test_batch_counts_failure(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient(), downloader=FakeDownloader(fail=True))
    catalog = service.scan(COURSE_URL)
    videos = [lesson for lesson in catalog.lessons if lesson.is_video]
    handle = service.submit_batch(catalog, videos, _options(tmp_path))
    assert handle.wait(20) is True
    summary = handle.summary()
    assert summary["failed"] == 2
    assert summary["ok"] == 0
    assert all("模拟下载失败" in reason for _title, reason in summary["details"])


def test_cancel_batch_is_not_counted_as_failed(tmp_path: Path) -> None:
    downloader = FakeDownloader(pending=True)
    service, _down = _service(tmp_path, client=FakeClient(), downloader=downloader)
    catalog = service.scan(COURSE_URL)
    videos = [lesson for lesson in catalog.lessons if lesson.is_video]
    handle = service.submit_batch(catalog, videos, _options(tmp_path))

    # 等任务进入运行态再取消
    for _ in range(200):
        if downloader.submitted:
            break
        threading.Event().wait(0.01)
    service.cancel(handle)
    assert handle.wait(20) is True
    summary = handle.summary()
    assert summary["stopped"] is True
    assert summary["failed"] == 0
    assert downloader.cancelled           # 至少终止了一个在跑的下载任务


def test_cancel_all_returns_count(tmp_path: Path) -> None:
    downloader = FakeDownloader(pending=True)
    service, _down = _service(tmp_path, client=FakeClient(), downloader=downloader)
    catalog = service.scan(COURSE_URL)
    handle = service.submit_batch(catalog, [catalog.lessons[0]], _options(tmp_path))
    for _ in range(200):
        if downloader.submitted:
            break
        threading.Event().wait(0.01)
    assert service.cancel_all() >= 1
    handle.wait(20)
    assert handle.summary()["stopped"] is True


def test_batch_without_cookie_fails_every_lesson(tmp_path: Path) -> None:
    service, down = _service(tmp_path, client=FakeClient())
    catalog = service.scan(COURSE_URL)
    service._cookie_provider = lambda: ""
    handle = service.submit_batch(catalog, list(catalog.lessons), _options(tmp_path))
    assert handle.wait(10) is True
    summary = handle.summary()
    assert summary["failed"] == 3
    assert down.submitted == []


def test_parse_url_delegates_to_default_app_id(tmp_path: Path) -> None:
    service, _down = _service(tmp_path, client=FakeClient())
    service.default_app_id = "app_fallback"
    ref = service.parse_url("xet.example.cn/p/course/ecourse/course_zzz")
    assert ref.app_id == "app_fallback"
    assert ref.course_id == "course_zzz"


# ---------------------------------------------------------------------------
# 合规：Cookie 永不进日志
# ---------------------------------------------------------------------------
def test_cookie_never_appears_in_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    secret = "SUPER-SECRET-COOKIE-TOKEN"
    service, _down = _service(tmp_path, client=FakeClient(), cookie=f"ko_token={secret}")
    with caplog.at_level(logging.DEBUG):
        catalog = service.scan(COURSE_URL)
        result = service.download_one(catalog, _first_video(catalog), _options(tmp_path))
    assert catalog.lesson_count == 3
    assert result.ok
    assert "扫描完成" in caplog.text          # 证明 caplog 真的抓到了日志
    assert secret not in caplog.text
    # 异常文案里也不能带出 Cookie（换一份独立历史/目录，避免命中"已下载"）
    failing = FakeClient(video_error=XiaoeError(XiaoeErrorCode.NETWORK, "接口返回 HTTP 500"))
    service2, _down2 = _service(tmp_path / "case2", client=failing, cookie=f"ko_token={secret}")
    catalog2 = service2.scan(COURSE_URL)
    bad = service2.download_one(
        catalog2, _first_video(catalog2), _options(tmp_path / "case2")
    )
    assert bad.ok is False
    assert secret not in str(bad.error)


def test_netscape_cookie_header_parsing(tmp_path: Path) -> None:
    from app.services.downloader.xiaoe_service import netscape_cookie_header

    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        ".xet.example.cn\tTRUE\t/\tFALSE\t0\tko_token\tTOKEN1\n"
        ".other.example.com\tTRUE\t/\tFALSE\t0\tsid\tTOKEN2\n"
        "\n",
        encoding="utf-8",
    )
    assert netscape_cookie_header(cookie_file) == "ko_token=TOKEN1; sid=TOKEN2"
    # 域名过滤：只送出课程站点的 Cookie
    assert netscape_cookie_header(cookie_file, domain_suffix="xet.example.cn") == "ko_token=TOKEN1"
    assert netscape_cookie_header(tmp_path / "missing.txt") == ""
