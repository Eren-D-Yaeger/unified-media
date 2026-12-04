"""「视频下载」页签粘合集/主页链接 → 中文引导 + 切到「主页批量」（不自动扫描）。

为什么单独一个文件：这是**用户误操作**的回归保护，断言的是一条行为链
（不提交 → 提示 → 回填输入框 → 切页签 → 不起扫描），与 ``test_downloader_page.py``
里"正常提交/刷新"的用例关注点不同，混在一起容易在以后被顺手改坏。

覆盖：
1. 合集链接被拦下：**不**调 ``service.submit``；
2. 内联红字 + toast 双通道都有内容（用户看得到、也知道下一步做什么）；
3. 链接被写进「主页批量」的输入框，页签切到「主页批量」；
4. **不自动扫描**（切页签是纯 UI 动作，扫描会真发网络请求）；
5. 混批：单视频照常提交，合集单独引导（不做整批拒绝）；
6. ``Unsupported URL`` 在「视频下载」通道（``download_service``）也译成同一句中文，
   且译文不会打断「智能下载」的换类型兜底。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadKind, DownloadTask
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.url_classifier import is_unsupported_error
from app.ui.pages.downloader.downloader_page import DownloaderPage

pytestmark = pytest.mark.gui

#: 实测会出问题的两种合集形态（带 / 不带语言前缀）；不带前缀的那种会被
#: ``--no-playlist`` 静默截成第 1 条，用户看到的是"完成"，更要拦住。
COLLECTION_PREFIXED = (
    "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season"
)
COLLECTION_BARE = "https://space.bilibili.com/96822050/lists/8416634?type=season"
SINGLE_VIDEO = "https://www.bilibili.com/video/BV1xx411c7mD"

#: 页签名 → 下标（断言用；顺便钉住"主页批量"在第 3 个）
PROFILE_TAB_INDEX = 2


class FakeBus:
    """只记录 ``publish`` 的假事件总线（``_notify_user`` 用它发 toast）。"""

    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: dict) -> None:  # noqa: ANN001
        self.published.append((topic, payload))

    def toasts(self) -> list[str]:
        return [str(payload.get("text", "")) for topic, payload in self.published
                if topic == "ui.toast"]


class RecordingService:
    """只记录 ``submit`` 入参的假服务：不建线程、不发事件、不碰磁盘。

    ``DownloaderPage`` 构造时会接管四个回调并读 ``bus`` 发 toast，
    所以这几个属性必须存在。
    """

    on_progress = None
    on_completed = None
    on_failed = None
    on_log = None

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.bus = FakeBus()

    def submit(self, url, options, *, kind=None, smart=False):  # noqa: ANN001
        self.calls.append({"url": url, "kind": kind, "smart": smart})
        return DownloadTask(url=url, options=options, kind=kind, smart=smart)


class StubBatchManager:
    """替身批次管理器：``_bind_batch_manager`` 只要求 ``attach()`` 与 ``on_changed``。"""

    on_changed = None

    def __init__(self) -> None:
        self.attached = False

    def attach(self) -> None:
        self.attached = True


@pytest.fixture()
def stub_service() -> RecordingService:
    return RecordingService()


@pytest.fixture()
def page(qtbot, stub_service: RecordingService, tmp_path: Path) -> DownloaderPage:
    widget = DownloaderPage(stub_service, batch_manager=StubBatchManager())
    qtbot.addWidget(widget)
    widget.configure(download_dir=str(tmp_path / "downloads"))
    widget.show()
    qtbot.wait(30)
    yield widget
    widget._refresh_timer.stop()


# ---------------------------------------------------------------------------
# 1~5：预检 + 引导
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("collection_url", [COLLECTION_PREFIXED, COLLECTION_BARE])
def test_collection_url_is_blocked_with_chinese_guide(
    page: DownloaderPage, stub_service: RecordingService, collection_url: str
) -> None:
    """粘合集 → 不提交、中文引导、回填输入框、切页签（四项一次断言）。"""
    page.video_urls.setPlainText(collection_url)
    page.start_video_downloads()

    # ① 一条都不许提交：合集走「视频下载」只会下到第 1 条（或直接 Unsupported URL）
    assert stub_service.calls == [], "合集链接不能被提交到视频下载器"
    assert page.task_count() == 0

    # ② 双通道提示：内联红字（视频页签里）+ toast；文案要能照做
    message = page.inline_error.text()
    assert "主页批量" in message, message
    assert "看起来是合集/主页链接" in message, message
    assert "1 条" in message, "要说清「只会下 1 条」这个后果"
    assert stub_service.bus.toasts(), "toast 通道也要有内容"
    assert "主页批量" in stub_service.bus.toasts()[-1]

    # ③ 链接被写进「主页批量」的输入框（用户不用重新粘一遍）
    assert page.profile_url.text() == collection_url

    # ④ 页签切到「主页批量」，并且**用户落到的那个页签**上有可见的下一步提示。
    #    注意 inline_error 挂在视频页签里，切走之后 isVisible() 必然为 False，
    #    所以"用户看得见"这件事由 toast + 主页批量页签上的提示共同保证。
    assert page.tabs.currentIndex() == PROFILE_TAB_INDEX
    assert page.tabs.tabText(page.tabs.currentIndex()) == "主页批量"
    assert "点「扫描」" in page.profile_busy_label.text()
    assert page.profile_busy_label.isVisible(), "落在主页批量页签时这句提示必须可见"


def test_redirect_does_not_start_a_scan(page: DownloaderPage, stub_service: RecordingService) -> None:
    """切页签可以，**扫描不行**：自动扫描会替用户发一次网络请求（B 站还要 cookies）。"""
    calls: list[str] = []
    page.scan_profile = lambda *args, **kwargs: calls.append("scan")  # type: ignore[method-assign]

    page.video_urls.setPlainText(COLLECTION_PREFIXED)
    page.start_video_downloads()

    assert calls == [], "预检不该调 scan_profile"
    assert page._scan_thread is None, "不该起扫描线程"
    assert page._scan_running is False


def test_single_video_is_still_submitted(page: DownloaderPage, stub_service: RecordingService) -> None:
    """单视频不受影响：照常提交、不显示错误、不切页签。"""
    page.video_urls.setPlainText(SINGLE_VIDEO)
    page.start_video_downloads()

    assert len(stub_service.calls) == 1
    assert stub_service.calls[0]["url"] == SINGLE_VIDEO
    assert stub_service.calls[0]["kind"] is DownloadKind.VIDEO
    assert page.inline_error.text() == ""
    assert page.tabs.currentIndex() == 0, "没有合集链接时不该乱切页签"


def test_mixed_batch_submits_video_and_guides_collection(
    page: DownloaderPage, stub_service: RecordingService
) -> None:
    """混批：单视频照常提交，合集单独引导——不做整批拒绝。"""
    page.video_urls.setPlainText(f"{SINGLE_VIDEO}\n{COLLECTION_BARE}")
    page.start_video_downloads()

    assert len(stub_service.calls) == 1, "单视频必须照常提交"
    assert stub_service.calls[0]["url"] == SINGLE_VIDEO
    assert "主页批量" in page.inline_error.text()
    assert page.profile_url.text() == COLLECTION_BARE
    assert page.tabs.currentIndex() == PROFILE_TAB_INDEX


def test_multiple_collections_are_all_logged(
    page: DownloaderPage, stub_service: RecordingService
) -> None:
    """一次粘了多条合集：内联提示会截断，但日志里要能逐条查到"哪些被拦了"。"""
    page.video_urls.setPlainText(f"{COLLECTION_PREFIXED}\n{COLLECTION_BARE}")
    page.start_video_downloads()

    assert stub_service.calls == []
    log = page.log_view.toPlainText()
    assert COLLECTION_PREFIXED in log
    assert COLLECTION_BARE in log
    # 输入框是单行控件，只回填第一条，其余靠日志
    assert page.profile_url.text() == COLLECTION_PREFIXED
    assert "这 2 条" in page.inline_error.text()


# ---------------------------------------------------------------------------
# 6：「视频下载」通道的 Unsupported URL 中文化
# ---------------------------------------------------------------------------
def test_error_from_outcome_translates_unsupported_url() -> None:
    """``download_service`` 这条通道也要给中文，不能原样抛 yt-dlp 的英文行。"""
    outcome = ProcessOutcome(
        exit_code=1,
        lines=["[bilibili] extracting", "ERROR: Unsupported URL: https://space.bilibili.com/zh-Hans/96822050"],
    )
    message = DownloaderService._error_from_outcome(outcome)

    assert "主页批量" in message
    assert "Unsupported URL" not in message
    # 译文必须仍然被兜底判定认出来，否则「智能下载」换类型会静默失效
    assert is_unsupported_error(message) is True


def test_error_from_outcome_keeps_other_errors_verbatim() -> None:
    """只翻译"认不出链接"这一类；其余报错原样保留（不猜、不吞）。"""
    outcome = ProcessOutcome(exit_code=1, lines=["ERROR: Requested format is not available"])
    assert DownloaderService._error_from_outcome(outcome) == "Requested format is not available"

    no_error_line = ProcessOutcome(exit_code=2, lines=["no error marker here"])
    assert DownloaderService._error_from_outcome(no_error_line) == "yt-dlp 退出码 2"
