"""GUI 测试：下载中心「课程下载」页签（三栏结构 / 扫描 / 勾选 / 提交 / 取消）。

全部 offscreen；服务层用假 client + 假 downloader，**不发任何网络请求**
（真实小鹅通扫描与下载需要账号，一律 BLOCKED）。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadTask
from app.services.downloader.xiaoe_service import (
    XiaoeError,
    XiaoeErrorCode,
    XiaoeMediaUrl,
    XiaoeService,
)
from app.ui.pages.downloader.downloader_page import COURSE_COLUMNS, DownloaderPage

pytestmark = pytest.mark.gui

COURSE_URL = "https://xet.example.cn/p/course/ecourse/course_abc?app_id=app_test&sub_course_list_mode=0"

CHAPTERS = [
    {"chapter_title": "第一章", "resource_id": "chap_1"},
    {"chapter_title": "第二章", "resource_id": "chap_2"},
]
LESSONS = {
    "chap_1": [
        {"resource_title": "第1讲", "resource_id": "v_1", "resource_type": 3, "video_length": 60},
        {"resource_title": "讲义", "resource_id": "d_1", "resource_type": 51},
    ],
    "chap_2": [
        {"resource_title": "第2讲", "resource_id": "v_2", "resource_type": 3},
    ],
}


class _NullRunner:
    def cancel(self) -> None:
        pass

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001, ANN201
        raise AssertionError("课程页签不应把任务交给真实 runner")


class FakeClient:
    def __init__(self, *, permission: int = 1, video_error: Exception | None = None) -> None:
        self.permission = permission
        self.video_error = video_error
        self.calls: list[str] = []

    def fetch_course(self, course_id: str) -> tuple[str, int]:
        self.calls.append("course")
        return "测试课程", self.permission

    def resolve_version_id(self, course_id: str) -> str:
        self.calls.append("version")
        return "ver_1"

    def fetch_chapters(self, course_id: str, version_id: str) -> list[dict]:
        self.calls.append("chapters")
        return CHAPTERS

    def fetch_lessons(self, course_id: str, version_id: str, chapter_id: str) -> list[dict]:
        self.calls.append(f"lessons:{chapter_id}")
        return LESSONS.get(chapter_id, [])

    def resolve_video(self, lesson, *, allow_drm: bool = False) -> XiaoeMediaUrl:  # noqa: ANN001
        if self.video_error is not None:
            raise self.video_error
        return XiaoeMediaUrl(url=f"https://cdn.example/{lesson.resource_id}.m3u8")

    def resolve_document(self, lesson):  # noqa: ANN001, ANN202
        raise XiaoeError(XiaoeErrorCode.NETWORK, "测试用文档链接不可用")


class FakeDownloader:
    """替身：submit 造文件并立即完成（或保持运行等取消）。"""

    def __init__(self, *, pending: bool = False) -> None:
        self.pending = pending
        self.tasks: dict[str, DownloadTask] = {}
        self.submitted: list[str] = []
        self.cancelled: list[str] = []

    def submit(self, url, options, *, kind=None, title=""):  # noqa: ANN001, ANN201
        task = DownloadTask(url=str(url), options=options, kind=kind or options.kind, title=title)
        self.tasks[task.task_id] = task
        self.submitted.append(title)
        task.mark_running()
        if self.pending:
            return task
        target = Path(options.output_dir) / f"{title}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video")
        task.mark_completed(str(target))
        return task

    def task(self, task_id: str):  # noqa: ANN201
        return self.tasks.get(task_id)

    def cancel(self, task_id: str) -> bool:
        self.cancelled.append(task_id)
        task = self.tasks.get(task_id)
        if task is not None and not task.state.is_terminal:
            task.mark_cancelled()
        return True


@pytest.fixture()
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "downloads"
    path.mkdir()
    return path


@pytest.fixture()
def build_page(qtbot, tmp_path: Path, out_dir: Path):
    """构造 (page, client, downloader, service) 四元组。"""
    created: list[DownloaderPage] = []

    def factory(*, client: FakeClient | None = None, downloader: FakeDownloader | None = None):
        dl = downloader or FakeDownloader()
        client = client or FakeClient()
        service = XiaoeService(
            downloader=dl,
            cookie_provider=lambda: "ko_token=SECRET",
            history_path=tmp_path / "history" / "xiaoe_history.json",
            client_factory=lambda *args, **kwargs: client,
        )
        page = DownloaderPage(
            DownloaderService(runner_factory=lambda: _NullRunner()),
            course_service=service,
        )
        page.configure(download_dir=str(out_dir), concurrency=2, proxy="", cookie_file="")
        qtbot.addWidget(page)
        page.show()
        qtbot.wait(30)
        page.course_url.setText(COURSE_URL)
        page.course_confirm.setChecked(True)
        created.append(page)
        return page, client, dl, service

    yield factory
    for page in created:
        page._refresh_timer.stop()
        page.service.shutdown(timeout=1.0)


def _scan(qtbot, page: DownloaderPage) -> None:
    page.scan_course()
    qtbot.waitUntil(lambda: page._course_catalog is not None, timeout=8000)
    qtbot.wait(50)


# ---------------------------------------------------------------------------
# 结构
# ---------------------------------------------------------------------------
def test_course_tab_has_three_panes(build_page) -> None:
    page, _client, _dl, _service = build_page()
    assert "课程下载" in page.tab_titles()

    # 三栏：上（左|中 横向分隔）与下 → 纵向分隔
    assert page.course_splitter.count() == 2
    assert page.course_panes.count() == 2
    assert page.course_panes.widget(1) is page.course_bottom_panel

    # 左：课程信息 + 目录树
    assert page.course_left_panel.isAncestorOf(page.course_tree)
    assert page.course_tree.columnCount() == 1
    # 中：六列勾选表（选取/章节/小节/类型/时长/状态）
    assert page.course_table.columnCount() == len(COURSE_COLUMNS) == 6
    assert page.course_table.headerItem().text(0) == "选取"
    # 下：进度 + 课程任务表 + 课程日志
    assert page.course_bottom_panel.isAncestorOf(page.course_progress)
    assert page.course_bottom_panel.isAncestorOf(page.course_task_table)
    assert page.course_bottom_panel.isAncestorOf(page.course_log)
    assert page.course_log.isReadOnly() is True


def test_course_scope_flags(build_page) -> None:
    page, _client, _dl, _service = build_page()
    page.course_scope.setCurrentText("只要视频")
    assert page.course_scope_flags() == (True, False)
    page.course_scope.setCurrentText("只要文档")
    assert page.course_scope_flags() == (False, True)
    page.course_scope.setCurrentText("视频 + 文档")
    assert page.course_scope_flags() == (True, True)


def test_speed_hint_follows_preset(build_page) -> None:
    page, _client, _dl, _service = build_page()
    page.course_speed.setCurrentText("快速")
    assert "12" in page.course_speed_hint.text()      # 分片并发
    options = page.current_course_options()
    assert options.preset.api_min_interval == pytest.approx(0.4)
    assert options.allow_drm is False                 # UI 永不打开 DRM


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
def test_scan_requires_compliance_confirmation(build_page) -> None:
    page, client, _dl, _service = build_page()
    page.course_confirm.setChecked(False)
    page.scan_course()

    assert page._course_catalog is None
    assert "确认" in page.inline_error.text()
    assert client.calls == []                          # 一个请求都没发


def test_scan_populates_tree_and_check_table(build_page, qtbot) -> None:
    page, _client, _dl, _service = build_page()
    _scan(qtbot, page)

    # 左树：两个章各带小节
    assert page.course_tree.topLevelItemCount() == 2
    assert page.course_tree.topLevelItem(0).childCount() == 2
    # 中表：3 小节，默认全选
    assert page.course_table.topLevelItemCount() == 3
    assert len(page.selected_course_lessons()) == 3
    assert "已选 3 / 共 3" in page.course_stats.text()
    assert "测试课程" in page.course_info.text()
    # 状态列默认空（未下载）
    assert page.course_table.topLevelItem(0).text(5) == ""


def test_scan_marks_downloaded_lessons(build_page, qtbot, tmp_path: Path) -> None:
    page, _client, _dl, service = build_page()
    existing = tmp_path / "old" / "01.第1讲.mp4"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"x")
    service.history().record("v_1", existing)

    _scan(qtbot, page)

    item = page.course_table.topLevelItem(0)
    assert item.text(5) == "已下载"
    from PySide6.QtCore import Qt

    assert item.checkState(0) == Qt.CheckState.Unchecked     # 已下载默认不选
    assert len(page.selected_course_lessons()) == 2


def test_scan_failure_shows_inline_error(build_page, qtbot) -> None:
    page, _client, _dl, _service = build_page(client=FakeClient(permission=0))
    page.scan_course()
    qtbot.waitUntil(lambda: bool(page.inline_error.text()), timeout=8000)
    assert "访问权限" in page.inline_error.text()
    assert page.course_table.topLevelItemCount() == 0
    assert page.btn_course_scan.isEnabled() is True


# ---------------------------------------------------------------------------
# 勾选
# ---------------------------------------------------------------------------
def test_selection_toolbar(build_page, qtbot) -> None:
    page, _client, _dl, _service = build_page()
    _scan(qtbot, page)
    assert page.course_scan_progress.value() == 100     # 扫描进度到 100

    page.select_all_course(False)
    assert page.selected_course_lessons() == []
    assert "已选 0 / 共 3" in page.course_stats.text()

    page.invert_course_selection()
    assert len(page.selected_course_lessons()) == 3

    page.select_course_videos()
    assert sorted(lesson.key for lesson in page.selected_course_lessons()) == ["v_1", "v_2"]

    page.select_course_documents()
    assert [lesson.key for lesson in page.selected_course_lessons()] == ["d_1"]


# ---------------------------------------------------------------------------
# 提交 / 完成 / 取消
# ---------------------------------------------------------------------------
def test_submit_batch_runs_and_updates_task_table(build_page, qtbot) -> None:
    page, _client, dl, _service = build_page()
    _scan(qtbot, page)
    page.select_course_videos()

    page.start_course_downloads()
    assert page._course_handle is not None
    qtbot.waitUntil(lambda: page._course_handle.done.is_set(), timeout=10000)
    qtbot.wait(120)                                    # 等排队信号落到控件

    assert sorted(dl.submitted) == ["01.第1讲", "01.第2讲"]
    assert page.course_task_table.rowCount() == 2
    statuses = [
        page.course_task_table.item(row, 2).text()
        for row in range(page.course_task_table.rowCount())
    ]
    assert all(status == "已完成" for status in statuses), statuses
    assert page.course_progress.value() == 100
    assert "成功 2" in page.course_counts.text()
    # 已完成的自动取消勾选
    assert page.selected_course_lessons() == []
    assert "已下载" not in page.course_log.toPlainText()  # 日志是"开始/完成"行


def test_drm_blocked_is_skipped_not_failed(build_page, qtbot) -> None:
    client = FakeClient(
        video_error=XiaoeError(XiaoeErrorCode.DRM_BLOCKED, "该内容受版权保护（is_drm=1）")
    )
    page, _client, dl, _service = build_page(client=client)
    _scan(qtbot, page)
    page.select_course_videos()

    page.start_course_downloads()
    qtbot.waitUntil(lambda: page._course_handle.done.is_set(), timeout=10000)
    qtbot.wait(120)

    assert dl.submitted == []                          # 0 次下载请求
    assert "跳过 2" in page.course_counts.text()
    assert page.btn_course_retry.isEnabled() is False   # 跳过不算失败
    assert "受版权保护" in page.course_log.toPlainText()


def test_cancel_running_batch(build_page, qtbot) -> None:
    downloader = FakeDownloader(pending=True)
    page, _client, dl, _service = build_page(downloader=downloader)
    _scan(qtbot, page)
    page.select_course_videos()
    page.start_course_downloads()

    qtbot.waitUntil(lambda: bool(dl.submitted), timeout=8000)
    page.cancel_course_downloads()
    qtbot.waitUntil(lambda: page._course_handle.done.is_set(), timeout=10000)
    qtbot.wait(120)

    assert page._course_handle.summary()["stopped"] is True
    assert page._course_handle.summary()["failed"] == 0
    assert dl.cancelled
    assert page.btn_course_cancel.isEnabled() is False


def test_scan_can_be_cancelled(build_page, qtbot) -> None:
    """扫描中取消 → 目录标记为「已停止」，进度不到 100，控件复位。"""
    gate = threading.Event()

    class _SlowClient(FakeClient):
        def fetch_lessons(self, course_id, version_id, chapter_id):  # noqa: ANN001, ANN201
            gate.wait(5)
            return super().fetch_lessons(course_id, version_id, chapter_id)

    page, client, _dl, _service = build_page(client=_SlowClient())
    page.scan_course()
    qtbot.waitUntil(lambda: "lessons:chap_1" in client.calls or bool(client.calls), timeout=8000)
    page.cancel_course_scan()
    assert page._course_scan_cancelled is True
    gate.set()
    qtbot.waitUntil(lambda: page._course_catalog is not None, timeout=8000)
    qtbot.wait(60)

    assert page._course_catalog.stopped is True
    assert page._course_catalog.chapter_count == 1        # 第一章之后停
    assert page.course_scan_progress.value() <= 100
    assert page.btn_course_scan.isEnabled() is True
    assert page.btn_course_stop.isEnabled() is False


def test_document_lesson_failure_offers_retry(build_page, qtbot) -> None:
    """文档小节失败 → 计入失败并启用「重试失败」。"""
    page, _client, _dl, _service = build_page()
    _scan(qtbot, page)
    page.select_course_documents()

    page.start_course_downloads()
    qtbot.waitUntil(lambda: page._course_handle.done.is_set(), timeout=15000)
    qtbot.wait(150)

    assert page._course_handle.summary()["failed"] == 1
    assert page.btn_course_retry.isEnabled() is True
    assert len(page._course_failed) == 1
