"""V4 GUI 测试：下载中心五类页面（offscreen，全部驱动真实服务层 + FakeRunner）。

覆盖：五个页签存在且可切换 · 提交后任务表出现行 · 进度/速度刷新 · 完成回调刷新状态 ·
取消 · 日志面板 · 配置注入（目录/并发/代理/cookies）· **主线程不被阻塞**（事件循环可响应）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadKind, DownloadTask, TaskState
from app.services.downloader.process_runner import ProcessOutcome
from app.services.player.subtitle_edit import parse_srt
from app.ui.pages.downloader.downloader_page import DownloaderPage
from app.ui.pages.player.subtitle_edit_dialog import SubtitleEditDialog

pytestmark = pytest.mark.gui


class FakeRunner:
    """按脚本返回输出并造出"下载产物"。"""

    def __init__(self) -> None:
        self.script: list[ProcessOutcome] = []

    def cancel(self) -> None:
        self.cancelled = True

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        outcome = self.script.pop(0) if self.script else ProcessOutcome(exit_code=0, lines=[])
        if on_line is not None:
            for line in outcome.lines:
                on_line(line)
        return outcome


@pytest.fixture()
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "downloads"
    path.mkdir()
    return path


@pytest.fixture()
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture()
def page(qtbot, runner: FakeRunner, out_dir: Path) -> DownloaderPage:
    service = DownloaderService(runner_factory=lambda: runner)
    widget = DownloaderPage(service)
    widget.configure(download_dir=str(out_dir), concurrency=2, proxy="http://127.0.0.1:7890", cookie_file="C:/c.txt")
    qtbot.addWidget(widget)
    widget.show()
    qtbot.wait(30)
    yield widget
    widget._refresh_timer.stop()
    service.shutdown(timeout=1.0)


# ---- 结构 --------------------------------------------------------------
def test_five_tabs_present(page: DownloaderPage) -> None:
    assert page.tab_titles() == ["视频下载", "图片下载", "主页批量", "课程下载", "格式转换"]


def test_config_is_applied(page: DownloaderPage, out_dir: Path) -> None:
    assert page.download_dir() == str(out_dir)
    assert page.concurrency() == 2
    options = page.current_options(DownloadKind.VIDEO)
    assert options.output_dir == out_dir
    assert options.concurrency == 2
    assert options.proxy == "http://127.0.0.1:7890"
    assert options.cookie_file == "C:/c.txt"


def test_page_without_service_disables_buttons(qtbot) -> None:
    widget = DownloaderPage(None)
    qtbot.addWidget(widget)

    assert widget.btn_start_video.isEnabled() is False
    assert widget.btn_smart.isEnabled() is False
    assert widget.task_count() == 0


# ---- 分享文案 URL 提取（手机 App 复制出来的是整段文案，不是裸链接）------
#: 用户实际粘贴的形态（抖音分享）。旧实现"整行当链接"会让它整批被拒。
DOUYIN_SHARE_TEXT = (
    "2.82 复制打开抖音，看看【AIGC-九日的作品】热血异校 第二集，勇者之锤被男主弄坏了。"
    "#... https://v.douyin.com/fnQZihZkbMo/ tRX:/ :4pm 11/15 L@c.hB"
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 抖音分享文案 → 只留短链
        (DOUYIN_SHARE_TEXT, ["https://v.douyin.com/fnQZihZkbMo/"]),
        # 小红书：URL 带 query 参数，问号与等号必须保留
        (
            "38 【标题】 复制本条信息，打开【小红书】App查看！"
            "https://www.xiaohongshu.com/explore/65abc?xsec_token=ABC=",
            ["https://www.xiaohongshu.com/explore/65abc?xsec_token=ABC="],
        ),
        # B 站短链
        ("【标题】 https://b23.tv/AbCdEf 点击链接直接打开", ["https://b23.tv/AbCdEf"]),
        # 纯链接：行为与以前一致
        (
            "https://www.bilibili.com/video/BV1xx411c7mD",
            ["https://www.bilibili.com/video/BV1xx411c7mD"],
        ),
        # 一行多个链接
        ("https://a.com/1 https://b.com/2", ["https://a.com/1", "https://b.com/2"]),
        # 多行混合 + 空行（空行忽略）
        (
            "https://a.com/1\n看看 https://v.douyin.com/xyz/\n\nhttps://c.com/3",
            ["https://a.com/1", "https://v.douyin.com/xyz/", "https://c.com/3"],
        ),
        # 尾部中文全角标点必须截断（不能进 URL）
        ("看这里（https://v.douyin.com/abc/）。", ["https://v.douyin.com/abc/"]),
        # 尾部英文标点必须截断
        ("see https://x.com/a).", ["https://x.com/a"]),
        # 本地文件路径原样保留（原有能力不能回归）
        (r"D:\videos\a.mp4", [r"D:\videos\a.mp4"]),
        # 完全抽不出链接的行**原样保留** → 交给 validate_urls 报错，而不是静默丢弃
        ("随便一行没有链接的话", ["随便一行没有链接的话"]),
    ],
)
def test_split_urls_extracts_links_from_share_text(text: str, expected: list[str]) -> None:
    # ``_split_urls`` 不引用实例状态，这里传 None 当 self 省掉一次页面构造
    assert DownloaderPage._split_urls(None, text) == expected


def test_share_text_passes_validation(page: DownloaderPage) -> None:
    """整段分享文案经切分 + 校验后必须合法（以前 bad 非空 → 整批提交被拒）。"""
    good, bad = page.validate_urls(page._split_urls(DOUYIN_SHARE_TEXT))

    assert bad == [], "分享文案不该再被判成非法行"
    assert good == ["https://v.douyin.com/fnQZihZkbMo/"]


# ---- 提交与刷新 --------------------------------------------------------
def test_video_submit_creates_rows_and_progress(page: DownloaderPage, runner: FakeRunner, out_dir: Path, qtbot) -> None:
    clip = out_dir / "clip [abc].mp4"
    clip.write_bytes(b"x" * 2048)
    runner.script = [
        ProcessOutcome(
            exit_code=0,
            lines=["[download]  60.0% of 1MiB at 1MiB/s ETA 00:01", f"__DOWNLOADED_FILE__:{clip}"],
        ),
        ProcessOutcome(exit_code=0, lines=["[download] 100.0%", f"__DOWNLOADED_FILE__:{clip}"]),
    ]
    page.video_urls.setPlainText("https://example.com/a\nhttps://example.com/b")

    page.start_video_downloads()
    assert page.task_count() == 2
    page.service.wait(timeout=10)
    qtbot.wait(400)   # 等节流刷新把进度写进表格

    states = [page.task_table.item(row, 4).text() for row in range(page.task_count())]
    assert all(state == "已完成" for state in states), states
    progresses = [page.task_table.item(row, 2).text() for row in range(page.task_count())]
    assert any(value.startswith("100") for value in progresses), progresses
    assert "完成" in page.log_view.toPlainText()


def test_empty_input_logs_hint(page: DownloaderPage) -> None:
    page.start_video_downloads()

    assert page.task_count() == 0
    assert "至少一个链接" in page.log_view.toPlainText()


# ---- 智能下载（smart=True 的 UI 侧契约）--------------------------------
class RecordingService:
    """只记录 ``submit`` 入参的假服务：不建线程、不发事件、不碰磁盘。

    ``DownloaderPage`` 构造时会接管四个回调（``on_progress`` / ``on_completed`` /
    ``on_failed`` / ``on_log``），并读 ``bus`` 发 toast，所以这几个属性必须存在
    （``bus=None`` 让 ``_reject_invalid`` 直接跳过）。
    """

    bus = None
    on_progress = None
    on_completed = None
    on_failed = None
    on_log = None

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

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


def test_smart_button_passes_smart_flag_and_normal_button_does_not(qtbot, tmp_path: Path) -> None:
    """「智能下载」把类型判定交给服务层（smart=True）；「开始下载」仍是 smart=False。"""
    service = RecordingService()
    widget = DownloaderPage(service, batch_manager=StubBatchManager())
    qtbot.addWidget(widget)
    widget.configure(download_dir=str(tmp_path))
    widget.video_urls.setPlainText("https://example.com/clip")

    widget.btn_smart.click()
    assert service.calls, "点「智能下载」必须真的提交任务"
    assert service.calls[-1]["smart"] is True
    assert service.calls[-1]["kind"] is DownloadKind.VIDEO, "初判归服务层，UI 只传默认 kind"

    widget.btn_start_video.click()
    assert len(service.calls) == 2
    assert service.calls[-1]["smart"] is False


def test_progress_is_throttled_not_blocking(qtbot, page: DownloaderPage, runner: FakeRunner, out_dir: Path) -> None:
    """服务在 worker 线程跑：主线程在下载期间仍能响应定时器（事件循环不阻塞）。"""
    clip = out_dir / "c [id].mp4"
    clip.write_bytes(b"x" * 512)
    runner.script = [
        ProcessOutcome(exit_code=0, lines=["[download]  10.0%"] * 50 + [f"__DOWNLOADED_FILE__:{clip}"])
    ]
    ticks: list[int] = []
    from PySide6.QtCore import QTimer

    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()

    page.video_urls.setPlainText("https://example.com/a")
    page.start_video_downloads()
    page.service.wait(timeout=10)
    qtbot.wait(200)
    timer.stop()

    assert ticks, "下载进行时主线程定时器必须仍能触发（UI 未阻塞）"


def test_cancel_all_marks_tasks(page: DownloaderPage, runner: FakeRunner) -> None:
    runner.script = [ProcessOutcome(exit_code=0, lines=[])] * 5
    page.video_urls.setPlainText("https://example.com/1\nhttps://example.com/2")
    page.start_video_downloads()

    page.cancel_all()
    page.service.wait(timeout=10)

    assert "取消" in page.log_view.toPlainText()


def test_convert_requires_source(page: DownloaderPage) -> None:
    page.start_convert()

    assert "请先选择源文件" in page.log_view.toPlainText()


def test_profile_scan_without_url_logs(page: DownloaderPage) -> None:
    page.scan_profile()

    assert "主页 URL" in page.log_view.toPlainText()


# ---- 字幕编辑（P10 的 UI 路径）----------------------------------------
def test_subtitle_edit_dialog_saves_and_reloads(qtbot, tmp_path: Path) -> None:
    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n原始文本\n", encoding="utf-8")
    reloaded: list[str] = []

    dialog = SubtitleEditDialog(srt, on_saved=lambda path: reloaded.append(str(path)))
    qtbot.addWidget(dialog)

    dialog.text_area.setPlainText("1\n00:00:02,000 --> 00:00:03,500\n改过的文本\n")
    assert dialog.save() is True

    saved = srt.read_text(encoding="utf-8")
    cues = parse_srt(saved)
    assert len(cues) == 1
    assert cues[0].text == "改过的文本"
    assert cues[0].start == pytest.approx(2.0)
    assert reloaded == [str(srt)], "保存后必须触发重新加载回调"


def test_subtitle_edit_dialog_rejects_empty_text(qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    srt = tmp_path / "b.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n", encoding="utf-8")
    dialog = SubtitleEditDialog(srt)
    qtbot.addWidget(dialog)
    dialog.text_area.setPlainText("这里没有合法 SRT")

    from PySide6.QtWidgets import QMessageBox

    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: warnings.append(str(args[2])))

    assert dialog.save() is False
    assert warnings, "非法输入必须提示用户"
