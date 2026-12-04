"""V3 单元测试：下载服务（解析器 / 命令构造 / 队列 / 最终路径 / 取消 / 路径安全）。

全部用 ``FakeRunner`` 驱动：不联网、不跑真 yt-dlp，
但服务层走的代码路径（解析 → 状态机 → 最终路径四重保险 → 回调/事件）与真实运行一致。
真实下载另见 ``tests/integration/test_downloader_real.py``。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

import pytest

from app.services.downloader.download_service import (
    TOPIC_DOWNLOAD_COMPLETED,
    TOPIC_DOWNLOAD_FAILED,
    DownloaderService,
    _claimable_video_id,
    _is_intermediate_media_name,
    _video_id_of,
)
from app.services.downloader.models import (
    OUTPUT_TEMPLATE,
    DownloadKind,
    DownloadOptions,
    DownloadProgress,
    DownloadTask,
    TaskState,
)
from app.services.downloader.output_parser import parse_line, parse_progress_percent
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.ytdlp_commands import (
    build_download_command,
    build_ffmpeg_convert_command,
    build_listing_command,
    format_selector,
)
from app.services.events.event_bus import EventBus

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------
def test_parse_progress_line() -> None:
    parsed = parse_line("[download]  42.3% of  120.5MiB at  3.20MiB/s ETA 00:25")
    assert parsed.progress is not None
    assert parsed.progress.percent == pytest.approx(42.3)
    assert parsed.progress.speed == "3.20MiB/s"
    assert parsed.progress.eta == "00:25"


def test_parse_progress_line_without_speed() -> None:
    assert parse_progress_percent("[download] 100% of 12.3MiB") == pytest.approx(100.0)


def test_parse_final_path_marker() -> None:
    parsed = parse_line("__DOWNLOADED_FILE__:C:\\out\\clip [abc123].mp4")
    assert parsed.final_path == "C:\\out\\clip [abc123].mp4"


def test_parse_already_downloaded() -> None:
    parsed = parse_line("[download] C:\\out\\clip.mp4 has already been downloaded")
    assert parsed.already_path == "C:\\out\\clip.mp4"


def test_parse_merge_destination_is_postprocessing() -> None:
    parsed = parse_line('[Merger] Merging formats into "C:\\out\\clip.mkv"')
    assert parsed.postprocessing is True
    assert parsed.destination == "C:\\out\\clip.mkv"


def test_parse_error_line() -> None:
    parsed = parse_line("ERROR: Unsupported URL: https://bad.example/x")
    assert parsed.error is not None and "Unsupported URL" in parsed.error


def test_parse_destination_line() -> None:
    parsed = parse_line("[download] Destination: C:\\out\\clip.f137.mp4")
    assert parsed.destination == "C:\\out\\clip.f137.mp4"


# ---------------------------------------------------------------------------
# 命令构造
# ---------------------------------------------------------------------------
def test_command_contains_final_path_marker_and_id_template(tmp_path: Path) -> None:
    options = DownloadOptions(output_dir=tmp_path).normalized()
    command = build_download_command("https://example.com/v", options)

    assert command[:3] == [sys.executable, "-m", "yt_dlp"], "必须走子进程（不内嵌 API）"
    assert "--print" in command
    assert "after_move:__DOWNLOADED_FILE__:%(filepath)s" in command
    assert OUTPUT_TEMPLATE in command and "[%(id)s]" in OUTPUT_TEMPLATE
    assert "--continue" in command, "断点续传"
    assert command[-1] == "https://example.com/v"


def test_command_audio_mode(tmp_path: Path) -> None:
    options = DownloadOptions(output_dir=tmp_path, quality="仅音频MP3").normalized()
    command = build_download_command("https://example.com/a", options)

    assert "-x" in command and "--audio-format" in command
    assert command[command.index("--audio-format") + 1] == "mp3"


def test_command_quality_selector(tmp_path: Path) -> None:
    high = build_download_command("u", DownloadOptions(output_dir=tmp_path, quality="1080P").normalized())
    selector = high[high.index("-f") + 1]
    assert "height<=1080" in selector

    assert "bestvideo*+bestaudio/best" in format_selector("最佳画质")
    assert format_selector("不存在的画质") == format_selector("最佳画质"), "未知画质必须降级而不是崩"


def test_command_optional_flags(tmp_path: Path) -> None:
    options = DownloadOptions(
        output_dir=tmp_path,
        proxy="http://127.0.0.1:7890",
        cookie_file="C:/cookies.txt",
        write_subtitles=True,
        write_thumbnail=True,
        write_metadata=True,
        playlist_limit=5,
        kind=DownloadKind.PLAYLIST,
    ).normalized()
    command = build_download_command("https://example.com/p", options)

    assert "--proxy" in command and "--cookies" in command
    assert "--write-subs" in command and "--write-thumbnail" in command and "--write-info-json" in command
    assert "--yes-playlist" in command
    assert command[command.index("--playlist-end") + 1] == "5"


def test_listing_and_ffmpeg_commands(tmp_path: Path) -> None:
    listing = build_listing_command("https://example.com/p", limit=3)
    assert "--flat-playlist" in listing and "--playlist-end" in listing

    convert = build_ffmpeg_convert_command(tmp_path / "a.mkv", tmp_path / "b.mp4")
    # V6：ffmpeg 解析改为"随包 bin 优先 → PATH → 裸名"，因此首项可能是绝对路径
    assert str(convert[0]).lower().endswith(("ffmpeg", "ffmpeg.exe")), convert[0]
    assert "libx264" in convert and "aac" in convert


# ---------------------------------------------------------------------------
# FakeRunner：按脚本"播放"输出
# ---------------------------------------------------------------------------
class FakeRunner:
    """按预设脚本返回输出，可选创建"下载产物"文件。"""

    script: list[ProcessOutcome] = []
    calls: list[list[str]] = []
    created_files: list[Path] = []
    cancelled: bool = False

    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        FakeRunner.cancelled = True

    def run(self, command, on_line=None, cwd=None, env=None) -> ProcessOutcome:  # noqa: ANN001
        FakeRunner.calls.append(list(command))
        if FakeRunner.created_files:
            for path in FakeRunner.created_files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fake media")
            FakeRunner.created_files = []
        if FakeRunner.cancelled:
            return ProcessOutcome(exit_code=-1, cancelled=True)
        outcome = FakeRunner.script.pop(0) if FakeRunner.script else ProcessOutcome(exit_code=0, lines=[])
        # 真实 ProcessRunner 会把每一行回调给调用方，这里保持一致
        if on_line is not None:
            for line in outcome.lines:
                on_line(line)
        return outcome


@pytest.fixture()
def fake_runner(monkeypatch: pytest.MonkeyPatch) -> type[FakeRunner]:
    FakeRunner.script = []
    FakeRunner.calls = []
    FakeRunner.created_files = []
    FakeRunner.cancelled = False
    return FakeRunner


@pytest.fixture()
def service(fake_runner: type[FakeRunner]) -> DownloaderService:
    return DownloaderService(event_bus=EventBus(), runner_factory=FakeRunner)


def _options(tmp_path: Path) -> DownloadOptions:
    return DownloadOptions(output_dir=tmp_path / "out").normalized()


# ---------------------------------------------------------------------------
# 队列 / 最终路径 / 事件
# ---------------------------------------------------------------------------
def test_completed_task_reports_verified_final_path(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    out = tmp_path / "out"
    out.mkdir()
    clip = out / "clip [abc].mp4"
    fake_runner.created_files = [clip]
    fake_runner.script = [
        ProcessOutcome(
            exit_code=0,
            lines=[
                "[download]  50.0% of 10MiB at 1MiB/s ETA 00:05",
                "[download] 100% of 10MiB",
                f"__DOWNLOADED_FILE__:{clip}",
            ],
        )
    ]
    events: list[tuple[str, object]] = []
    assert service.bus is not None
    service.bus.subscribe("*", lambda topic, payload: events.append((topic, payload)))

    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.COMPLETED
    assert Path(task.final_path).is_file()
    assert any(topic == TOPIC_DOWNLOAD_COMPLETED for topic, _ in events)
    payload = next(payload for topic, payload in events if topic == TOPIC_DOWNLOAD_COMPLETED)
    assert payload["final_path"] == task.final_path


def test_already_downloaded_also_yields_path(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "old.mp4"
    existing.write_bytes(b"x")
    fake_runner.script = [
        ProcessOutcome(exit_code=0, lines=[f"[download] {existing} has already been downloaded"])
    ]

    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True
    assert task.state is TaskState.COMPLETED
    assert task.final_path == str(existing.resolve())


def test_missing_final_file_fails_instead_of_faking_success(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    """进程成功但产物不存在 → 必须 FAIL，不能把空路径当成功。"""
    fake_runner.script = [ProcessOutcome(exit_code=0, lines=["[download] 100%"])] * 2

    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True
    assert task.state is TaskState.FAILED
    assert "未找到最终文件" in task.error


def test_failure_is_retried_then_reported(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    fake_runner.script = [
        ProcessOutcome(exit_code=1, lines=["ERROR: video unavailable"]),
        ProcessOutcome(exit_code=1, lines=["ERROR: video unavailable"]),
    ]
    failures: list[str] = []
    service.on_failed = lambda task, error: failures.append(error)

    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.FAILED
    assert task.attempts == 2, "应重试一次后放弃"
    assert len(failures) == 1
    assert "video unavailable" in failures[0]


def test_progress_callbacks_and_state(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    out = tmp_path / "out"
    out.mkdir()
    clip = out / "c.mp4"
    fake_runner.created_files = [clip]
    fake_runner.script = [
        ProcessOutcome(
            exit_code=0,
            lines=["[download]  25.0% of 4MiB at 2MiB/s ETA 00:03", f"__DOWNLOADED_FILE__:{clip}"],
        )
    ]
    seen: list[DownloadProgress] = []
    service.on_progress = lambda task, progress: seen.append(progress)

    service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert seen and seen[0].percent == pytest.approx(25.0)
    assert seen[0].speed == "2MiB/s"


def test_cancel_running_task(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    class CancellingRunner(FakeRunner):
        def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
            FakeRunner.script.pop(0) if FakeRunner.script else None
            FakeRunner.cancelled = True
            return ProcessOutcome(exit_code=-1, cancelled=True)

    service = DownloaderService(event_bus=EventBus(), runner_factory=CancellingRunner)
    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.CANCELLED


def test_cancel_pending_task_returns_true(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    # 并发 1，第一个任务占住 worker；第二个仍在排队
    blocker = tmp_path / "out" / "b.mp4"
    fake_runner.created_files = [blocker]
    fake_runner.script = [
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{blocker}"]),
        ProcessOutcome(exit_code=0, lines=[]),
    ]
    options = _options(tmp_path)
    first = service.submit("https://example.com/1", options)
    second = service.submit("https://example.com/2", options)

    service.cancel(second.task_id)
    service.wait(timeout=10)

    assert first.state is TaskState.COMPLETED
    assert second.state in (TaskState.CANCELLED, TaskState.FAILED)


def test_path_traversal_is_rejected(service: DownloaderService, tmp_path: Path, fake_runner) -> None:
    """最终路径逃出下载目录：拒绝并回落到目录扫描/失败。"""
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"x")
    fake_runner.script = [
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{outside}"]),
        ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{outside}"]),
    ]

    task = service.submit("https://example.com/v", _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.FAILED, "越界路径不得当成成功"
    assert task.final_path == ""


def test_convert_reports_missing_source(service: DownloaderService, tmp_path: Path) -> None:
    result = service.convert(tmp_path / "nope.mkv", tmp_path / "out.mp4")

    assert result.ok is False
    assert "不存在" in result.error


def test_service_has_no_qt_imports() -> None:
    """V3 硬验收：下载核心不依赖 Qt。"""
    root = Path(__file__).resolve().parents[2] / "app" / "services" / "downloader"
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith(("import PySide6", "from PySide6", "import shiboken6", "from shiboken6")):
                offenders.append(f"{path.name}:{lineno}")

    assert offenders == [], f"下载服务出现 Qt 依赖：{offenders}"


# ---------------------------------------------------------------------------
# 1.5.1 回归：目录扫描兜底必须按 video id 认领（final_path 被别的任务顶掉）
# ---------------------------------------------------------------------------
BV_A = "BV1WyeG6hEnN"
BV_B = "BV1xx411c7mD"
BV_C = "BV1Ks411f7aQ"

URL_A = f"https://www.bilibili.com/video/{BV_A}"
URL_B = f"https://www.bilibili.com/video/{BV_B}"
URL_C = f"https://www.bilibili.com/video/{BV_C}"

SERVICE_LOGGER = "unifiedmedia.downloader.service"


def _claim_task(
    url: str,
    out: Path,
    *,
    kind: DownloadKind = DownloadKind.VIDEO,
    template: str = "",
    created_at: float | None = None,
) -> DownloadTask:
    """构造一个只用于兜底认领的任务（不走队列、不起线程）。"""
    options = DownloadOptions(output_dir=out, kind=kind, output_template=template).normalized()
    task = DownloadTask(url=url, options=options, kind=kind)
    if created_at is not None:
        task.created_at = created_at
    return task


def _media(path: Path, mtime: float) -> Path:
    """落一个媒体文件并钉死 mtime（mtime 是兜底逻辑的输入之一）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"media")
    os.utime(path, (mtime, mtime))
    return path


def _bare_service() -> DownloaderService:
    """只调私有认领逻辑，不提交任务 → 不需要 shutdown。"""
    return DownloaderService(event_bus=None, runner_factory=FakeRunner)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (URL_A, BV_A),
        (f"{URL_A}/?p=2&spm_id_from=333.999.0.0", BV_A),  # 多 P 视频
        (f"https://bilibili.com/video/{BV_A}", BV_A),  # 无 www
        (f"http://m.bilibili.com/video/{BV_A}?share_source=copy", BV_A),  # 移动端
        (f"https://www.bilibili.com/list/1958703906?sid=547718&bvid={BV_A}", BV_A),  # bvid 查询参数
        (f"https://www.bilibili.com/festival/2023gala?bvid={BV_A}", BV_A),
    ],
)
def test_video_id_of_extracts_bilibili_bv(url: str, expected: str) -> None:
    assert _video_id_of(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://site.test/v.mp4",
        # av 号：yt-dlp 会把 aid 规范化成 BV 号写进文件名，用 av 号匹配永远为假
        "https://www.bilibili.com/video/av170001",
        # 光秃秃的 id 不是地址
        BV_A,
        # 非 B 站主机：不猜
        "https://evil.example/BV1WyeG6hEnN",
        # 畸形：B 站地址但没有 id
        "https://www.bilibili.com/video/",
    ],
)
def test_video_id_of_returns_empty_for_unmatchable(url: str) -> None:
    assert _video_id_of(url) == ""


def test_claimable_video_id_explains_why_av_urls_degrade(tmp_path: Path) -> None:
    """av 号必须走退化分支，且日志原因里说清楚（而不是静默当"没有 id"）。"""
    task = _claim_task("https://www.bilibili.com/video/av170001", tmp_path)

    video_id, reason = _claimable_video_id(task)

    assert video_id == ""
    assert "av" in reason and "BV" in reason


@pytest.mark.parametrize(
    "name",
    [
        f"标题 [{BV_A}].temp.mp4",
        f"标题 [{BV_A}].f100026.mp4",
        f"标题 [{BV_A}].f22.webm",
        "x.TEMP.mp4",
    ],
)
def test_intermediate_names_are_detected(name: str) -> None:
    assert _is_intermediate_media_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        f"标题 [{BV_A}].mp4",
        "标题2026.final.mp4",
        "clip.mp4",
        "",
    ],
)
def test_normal_names_are_not_intermediate(name: str) -> None:
    assert _is_intermediate_media_name(name) is False


def test_fallback_claims_own_file_by_id_even_if_other_is_newer(tmp_path: Path) -> None:
    """同目录里 A、B 两个任务的文件：A 只认领含自己 BV 的那个，哪怕 B 更新。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    mine = _media(out / f"甲视频 [{BV_A}].mp4", now - 50)
    _media(out / f"乙视频 [{BV_B}].mp4", now)  # 更"新"，但不是 A 的文件

    task = _claim_task(URL_A, out, created_at=now - 60)

    assert _bare_service()._newest_media_in_output(task) == str(mine.resolve())


def test_fallback_returns_none_when_own_file_is_missing(tmp_path: Path) -> None:
    """A 的候选不存在 → 返回空，**不许**退回去认领 B 的文件。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    _media(out / f"乙视频 [{BV_B}].mp4", now)

    task = _claim_task(URL_A, out, created_at=now - 60)

    assert _bare_service()._newest_media_in_output(task) is None


def test_fallback_skips_intermediate_products_of_the_same_id(tmp_path: Path) -> None:
    """同一个 BV 的 .temp./.f100026. 不是成品，不能被认领。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    real = _media(out / f"标题 [{BV_A}].mp4", now - 30)
    _media(out / f"标题 [{BV_A}].temp.mp4", now)  # 下载中
    _media(out / f"标题 [{BV_A}].f100026.mp4", now + 5)  # 未合并的分轨

    task = _claim_task(URL_A, out, created_at=now - 60)

    assert _bare_service()._newest_media_in_output(task) == str(real.resolve())


def test_fallback_degrades_to_newest_for_non_bilibili(tmp_path: Path, caplog) -> None:
    """非 B 站站点：退化为"任务开始后最新的那个"，并落 WARNING 说明原因。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    _media(out / "old.mp4", now - 100)  # 本任务开始前就有
    fresh = _media(out / "fresh.mp4", now - 5)

    task = _claim_task("https://site.test/v.mp4", out, created_at=now - 10)
    with caplog.at_level(logging.WARNING, logger=SERVICE_LOGGER):
        picked = _bare_service()._newest_media_in_output(task)

    assert picked == str(fresh.resolve())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "退化必须落 WARNING"
    assert "退化" in warnings[-1]


def test_fallback_degrades_when_template_has_no_id(tmp_path: Path) -> None:
    """课程模板（序号.标题.mp4）文件名里没有 id：不能硬按 id 匹配成"找不到文件"。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    episode = _media(out / "01.第一讲.mp4", now - 5)

    task = _claim_task(
        URL_A,
        out,
        kind=DownloadKind.COURSE,
        template="%(playlist_index)s.%(title)s.%(ext)s",
        created_at=now - 10,
    )

    assert _bare_service()._newest_media_in_output(task) == str(episode.resolve())


def test_fallback_warning_is_diagnosable(tmp_path: Path, caplog) -> None:
    """WARNING 里必须能查到 task_id / url / id / 候选数 / 选中文件 / 前三重失败原因。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    mine = _media(out / f"甲视频 [{BV_A}].mp4", now - 20)
    _media(out / f"乙视频 [{BV_B}].mp4", now)
    _media(out / f"半截 [{BV_A}].temp.mp4", now + 3)

    task = _claim_task(URL_A, out, created_at=now - 60)
    with caplog.at_level(logging.WARNING, logger=SERVICE_LOGGER):
        picked = _bare_service()._newest_media_in_output(
            task, misses=("marker:未出现", "already:出现但无效", "destination:未出现")
        )

    assert picked == str(mine.resolve())
    text = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING][-1]
    assert task.task_id in text
    assert URL_A in text
    assert BV_A in text
    assert "候选=3（去中间产物 2）" in text, f"候选数应含中间产物（目录里 3 个文件）：{text}"
    assert mine.name in text
    assert "marker:未出现" in text


def test_fallback_miss_logs_warning_and_debug_tail_only(tmp_path: Path, caplog) -> None:
    """未命中：WARNING 一行说清，raw_log 只在 DEBUG 且最多末 20 行。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    _media(out / f"乙视频 [{BV_B}].mp4", now)

    task = _claim_task(URL_A, out, created_at=now - 60)
    task.raw_log = [f"line{index}" for index in range(200)]
    with caplog.at_level(logging.DEBUG, logger=SERVICE_LOGGER):
        assert _bare_service()._newest_media_in_output(task) is None

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and "未命中" in warnings[-1]
    assert "line199" not in warnings[-1], "WARNING 不许带 raw_log"

    debugs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert debugs, "未命中应在 DEBUG 留 raw_log 尾巴"
    assert "line199" in debugs[-1] and "line180" in debugs[-1]
    assert "line179" not in debugs[-1], "只允许末 20 行（180..199）"


def test_video_task_fails_instead_of_claiming_foreign_file(
    service: DownloaderService, tmp_path: Path, fake_runner
) -> None:
    """端到端：目录里只有别人的文件 → 任务失败（空路径），不是错记成别人的。"""
    out = tmp_path / "out"
    out.mkdir()
    _media(out / f"乙视频 [{BV_B}].mp4", time.time())
    fake_runner.script = [ProcessOutcome(exit_code=0, lines=["[download] 100% of 1MiB"])]

    task = service.submit(URL_A, _options(tmp_path))
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.FAILED
    assert "未找到最终文件" in task.error
    assert task.final_path == ""


def test_three_tasks_sharing_one_dir_each_claim_their_own_file(
    service: DownloaderService, tmp_path: Path, fake_runner
) -> None:
    """模拟并发：3 个任务共用一个下载目录，三者必须各自拿到含自己 BV 的文件。"""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    files = {
        BV_A: _media(out / f"甲视频 [{BV_A}].mp4", now + 3),
        BV_B: _media(out / f"乙视频 [{BV_B}].mp4", now + 2),
        BV_C: _media(out / f"丙视频 [{BV_C}].mp4", now + 1),
    }
    fake_runner.script = [ProcessOutcome(exit_code=0, lines=["[download] 100%"])] * 3

    tasks = [service.submit(url, _options(tmp_path)) for url in (URL_A, URL_B, URL_C)]
    assert service.wait(timeout=10) is True

    for task in tasks:
        assert task.state is TaskState.COMPLETED, f"{task.url} → {task.state} {task.error}"
    claimed = {task.url: Path(task.final_path).name for task in tasks}
    for bv, path in files.items():
        url = f"https://www.bilibili.com/video/{bv}"
        assert claimed[url] == path.name
    assert len(set(claimed.values())) == 3, f"三个任务拿到的文件必须互不相同：{claimed}"
