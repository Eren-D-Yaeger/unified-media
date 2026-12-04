"""单元测试：「智能下载」的 kind 初判 + 失败后换类型兜底一次。

全部不联网、不跑真子进程：
- yt-dlp 路径用 ``FakeRunner`` 按脚本"播放"输出（照 ``test_downloader_core.py`` 的思路）；
- 图片路径把 ``download_service.run_image_batch`` 换成假货（照 ``test_image_service.py`` 的做法），
  否则 IMAGE 分支会真的发 HTTP 请求。

覆盖：初判 kind / smart=False 行为不变 / 兜底成功 / 兜底只一次 /
不该兜底的错误不兜底 / 取消不兜底 / 兜底后 UI 可见状态正确。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pytest

from app.services.downloader import download_service as ds
from app.services.downloader.download_service import (
    TOPIC_DOWNLOAD_STARTED,
    DownloaderService,
)
from app.services.downloader.image_models import ImageBatchResult, ImageResult
from app.services.downloader.models import (
    FINAL_PATH_MARKER,
    DownloadKind,
    DownloadOptions,
    DownloadTask,
    TaskState,
)
from app.services.downloader.process_runner import ProcessOutcome
from app.services.events.event_bus import EventBus

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# FakeRunner：按脚本"播放" yt-dlp 的输出（无子进程）
# ---------------------------------------------------------------------------
@dataclass
class RunnerState:
    """一次测试里被多个 FakeRunner 实例共享的状态（工厂每次 new 一个 runner）。"""

    #: 依次弹出的执行结果；弹完后再被调用就返回"退出码 0 但没有任何输出"
    script: list[ProcessOutcome] = field(default_factory=list)
    #: 记录每次执行的完整命令（用来数"到底跑了几次"）
    calls: list[list[str]] = field(default_factory=list)
    #: 执行前要先落盘的"产物"文件（对应当前这次执行）
    created_files: list[Path] = field(default_factory=list)
    cancelled: bool = False
    #: 在 run() 一开始执行的回调（模拟"运行期间用户点了取消"）
    on_run: Callable[[], None] | None = None


class FakeRunner:
    """最小的 ProcessRunner 替身：只实现 ``run`` / ``cancel``。"""

    def __init__(self, state: RunnerState) -> None:
        self._state = state

    def cancel(self) -> None:
        self._state.cancelled = True

    def run(self, command, on_line=None, cwd=None, env=None) -> ProcessOutcome:  # noqa: ANN001
        state = self._state
        state.calls.append(list(command))
        if state.on_run is not None:
            state.on_run()
        if state.created_files:
            for path in state.created_files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fake media")
            state.created_files = []
        if state.cancelled:
            return ProcessOutcome(exit_code=-1, cancelled=True)
        outcome = (
            state.script.pop(0) if state.script else ProcessOutcome(exit_code=0, lines=[])
        )
        # 真实 ProcessRunner 会把每一行回调给调用方，这里保持一致
        if on_line is not None:
            for line in outcome.lines:
                on_line(line)
        return outcome


# ---------------------------------------------------------------------------
# 图片管线替身（绝不发请求）
# ---------------------------------------------------------------------------
@dataclass
class ImageState:
    """假图片管线的状态：被调了几次 + 这次返成功还是失败。"""

    calls: int = 0
    ok_path: Path | None = None
    error: str = "图片管线在单元测试里被拦住（没有真的发请求）"
    error_code: str = "IMAGE_HTTP"


def _image_fake(state: ImageState):  # noqa: ANN202
    """生成一个 ``run_image_batch`` 的替身（签名与真货一致）。"""

    def fake_batch(urls, options=None, on_progress=None, *, should_stop=None):  # noqa: ANN001
        state.calls += 1
        first = next(iter(urls), "")
        if state.ok_path is not None:
            return ImageBatchResult(
                results=[ImageResult(url=str(first), ok=True, path=state.ok_path)],
                links=1,
            )
        return ImageBatchResult(
            results=[
                ImageResult(
                    url=str(first),
                    ok=False,
                    error=state.error,
                    error_code=state.error_code,
                )
            ],
            links=1,
        )

    return fake_batch


@pytest.fixture(autouse=True)
def _block_image_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底保险：任何用例误走 IMAGE 分支都只落到假管线，绝不联网。"""
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(ImageState()))


@pytest.fixture()
def services():
    """构造被测服务，并在用例结束后收掉 worker 线程。"""

    created: list[DownloaderService] = []

    def make(
        state: RunnerState, *, max_attempts: int = 1
    ) -> tuple[DownloaderService, EventBus, list[tuple[str, Any]]]:
        bus = EventBus()
        events: list[tuple[str, Any]] = []
        bus.subscribe("*", lambda topic, payload: events.append((topic, payload)))
        service = DownloaderService(
            event_bus=bus,
            runner_factory=lambda: FakeRunner(state),
            max_attempts=max_attempts,
        )
        created.append(service)
        return service, bus, events

    yield make

    for service in created:
        service.shutdown(timeout=2.0)


def _options(tmp_path: Path) -> DownloadOptions:
    return DownloadOptions(output_dir=tmp_path / "out").normalized()


def _failed_outcome(error_line: str) -> ProcessOutcome:
    return ProcessOutcome(exit_code=1, lines=[error_line], stderr_tail=error_line)


def _started_payloads(events: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [payload for topic, payload in events if topic == TOPIC_DOWNLOAD_STARTED]


# ---------------------------------------------------------------------------
# 1. submit(smart=True) 的 kind 初判
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.example.com/pic/cover.jpg", DownloadKind.IMAGE),
        ("https://www.bilibili.com/video/BV1xx411c7mD", DownloadKind.VIDEO),
        ("not a url", DownloadKind.VIDEO),
    ],
)
def test_submit_smart_guesses_initial_kind(
    services, tmp_path: Path, url: str, expected: DownloadKind
) -> None:
    """smart=True 时 kind 由 guess_kind 决定；显式传入的 kind 被忽略。"""
    state = RunnerState()
    service, _bus, _events = services(state)

    task = service.submit(url, _options(tmp_path), kind=DownloadKind.COURSE, smart=True)

    assert task.kind is expected, f"{url} 初判类型不对"
    assert task.smart is True
    assert task.fallback_used is False
    assert service.wait(timeout=5) is True


def test_smart_submit_never_raises_on_malformed_url(services, tmp_path: Path) -> None:
    """畸形 URL 不能让 submit 抛异常（分类器承诺永不抛，服务层也不加 try）。"""
    state = RunnerState()
    service, _bus, _events = services(state)

    task = service.submit("not a url", _options(tmp_path), smart=True)

    assert task.kind is DownloadKind.VIDEO
    assert service.wait(timeout=5) is True


# ---------------------------------------------------------------------------
# 2. submit(smart=False) 行为一字不变
# ---------------------------------------------------------------------------
def test_submit_without_smart_keeps_explicit_kind(services, tmp_path: Path) -> None:
    """smart=False：显式 kind=IMAGE 就是 IMAGE，哪怕 URL 看着像视频。"""
    state = RunnerState()
    service, _bus, _events = services(state)

    task = service.submit(
        "https://www.bilibili.com/video/BV1xx411c7mD",
        _options(tmp_path),
        kind=DownloadKind.IMAGE,
    )

    assert task.kind is DownloadKind.IMAGE
    assert task.smart is False
    assert service.wait(timeout=5) is True


# ---------------------------------------------------------------------------
# 3. 视频失败 → 兜底成功
# ---------------------------------------------------------------------------
def test_video_failure_falls_back_to_image_and_succeeds(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    cover = out / "cover.png"
    cover.write_bytes(b"png")

    image_state = ImageState(ok_path=cover)
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(script=[_failed_outcome("ERROR: Unsupported URL: https://example.com/x")])
    # max_attempts=1：把"视频内部重试"排除掉，只验证"换类型"这一次
    service, _bus, events = services(state, max_attempts=1)

    task = service.submit("https://example.com/x", _options(tmp_path), smart=True)
    assert task.kind is DownloadKind.VIDEO
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.COMPLETED, task.error
    assert task.fallback_used is True
    assert task.kind is DownloadKind.IMAGE, "兜底后 kind 应切到另一种"
    assert task.attempts == 1, "第二轮应重新计数（_apply_fallback 里 attempts 归零）"
    assert task.final_path == str(cover)
    assert len(state.calls) == 1, "视频只跑一次（max_attempts=1）"
    assert image_state.calls == 1, "图片管线被调用一次"

    started = _started_payloads(events)
    # 视频开始 + 兜底重启 + 图片开始 = 3 条（每台下载器自己也会 publish 一次 STARTED）
    assert len(started) == 3
    assert [payload["state"] for payload in started] == ["running", "pending", "running"]
    assert started[1]["fallback_used"] is True, "中间那条就是兜底重启"
    assert started[2]["smart"] is True


# ---------------------------------------------------------------------------
# 4. 兜底只发生一次（两种类型都不支持时不许 A→B→A 循环）
# ---------------------------------------------------------------------------
def test_fallback_happens_only_once(services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 图片侧也回一个"Unsupported URL"：若缺少 fallback_used 守卫，就会切回视频再来一遍
    image_state = ImageState(error="Unsupported URL: 图片侧同样处理不了")
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(script=[_failed_outcome("ERROR: Unsupported URL")])
    service, _bus, _events = services(state, max_attempts=1)
    failures: list[str] = []
    service.on_failed = lambda task, error: failures.append(error)

    task = service.submit("https://example.com/x", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.fallback_used is True
    assert task.kind is DownloadKind.IMAGE
    assert len(state.calls) == 1, "视频 1 次"
    assert image_state.calls == 1, "图片 1 次（总共 2 次，不是 3 次以上）"
    # 每一轮失败都各自走完收尾（mark_failed + publish FAILED + on_failed），
    # 所以这里是 2 次回调；最终 task.error 必须是最后一轮（图片）的原因。
    assert len(failures) == 2
    assert "图片侧同样处理不了" in failures[-1]
    assert "图片侧同样处理不了" in task.error


# ---------------------------------------------------------------------------
# 5. 不该兜底的错误不兜底
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "error_line",
    [
        "ERROR: Requested format is not available",
        "ERROR: cookies required to access this video",
        "ERROR: HTTP Error 403: Forbidden",
    ],
)
def test_non_unsupported_errors_do_not_fall_back(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_line: str
) -> None:
    image_state = ImageState()
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(script=[_failed_outcome(error_line)])
    service, _bus, _events = services(state, max_attempts=1)

    task = service.submit("https://example.com/v", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.kind is DownloadKind.VIDEO, "画质/登录/HTTP 错误不该换类型"
    assert task.fallback_used is False
    assert len(state.calls) == 1, "只跑一次，没有换类型重试"
    assert image_state.calls == 0


def test_plain_video_retry_still_works_with_default_max_attempts(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：默认 max_attempts=2 时，同一类型内部仍要重试一次（不被兜底逻辑吃掉）。"""
    image_state = ImageState()
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(
        script=[
            _failed_outcome("ERROR: Requested format is not available"),
            _failed_outcome("ERROR: Requested format is not available"),
        ]
    )
    service, _bus, _events = services(state, max_attempts=2)

    task = service.submit("https://example.com/v", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.attempts == 2, "同类型内部重试一次"
    assert len(state.calls) == 2, "两次都是视频，没有换类型"
    assert image_state.calls == 0
    assert task.fallback_used is False


# ---------------------------------------------------------------------------
# 6. 非 smart 任务失败不兜底
# ---------------------------------------------------------------------------
def test_non_smart_failure_does_not_fall_back(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_state = ImageState()
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    # 这个错误对 smart 任务是"该兜底"的；smart=False 时必须原地失败
    state = RunnerState(script=[_failed_outcome("ERROR: Unsupported URL")])
    service, _bus, _events = services(state, max_attempts=1)

    task = service.submit("https://example.com/v", _options(tmp_path), kind=DownloadKind.VIDEO)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.smart is False
    assert task.fallback_used is False
    assert task.kind is DownloadKind.VIDEO
    assert len(state.calls) == 1
    assert image_state.calls == 0


# ---------------------------------------------------------------------------
# 7. 取消不触发兜底
# ---------------------------------------------------------------------------
def test_cancel_does_not_trigger_fallback(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_state = ImageState()
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(script=[_failed_outcome("ERROR: Unsupported URL")])
    service, _bus, _events = services(state, max_attempts=1)

    def cancel_now() -> None:
        # 运行期间用户点取消：runner.cancel() 会把自己标记成 cancelled
        service.cancel(service.tasks()[0].task_id)

    state.on_run = cancel_now

    task = service.submit("https://example.com/v", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.cancel_requested is True
    assert task.state is TaskState.CANCELLED
    assert task.fallback_used is False, "取消不是失败，不得换类型"
    assert len(state.calls) == 1
    assert image_state.calls == 0


def test_cancelled_outcome_does_not_trigger_fallback(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """另一种取消形态：进程被终止，outcome.cancelled=True（进程树 kill 的真实返回）。"""
    image_state = ImageState()
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(cancelled=True)
    service, _bus, _events = services(state, max_attempts=1)

    task = service.submit("https://example.com/v", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.CANCELLED
    assert task.fallback_used is False
    assert image_state.calls == 0


# ---------------------------------------------------------------------------
# 8. 兜底后 UI 可见状态（白盒）
# ---------------------------------------------------------------------------
def test_apply_fallback_resets_ui_visible_state(services, tmp_path: Path) -> None:
    state = RunnerState()
    service, _bus, events = services(state)

    task = DownloadTask(
        url="https://example.com/v", options=_options(tmp_path), kind=DownloadKind.VIDEO,
        smart=True,
    )
    task_id_before = task.task_id
    # 造出"上一轮刚失败"的现场
    task.state = TaskState.FAILED
    task.error = "Unsupported URL: https://example.com/v"
    task.message = "失败：Unsupported URL"
    task.attempts = 2
    task.progress = 100.0
    task.speed = "3.20MiB/s"
    task.eta = "00:00"
    task.stage = "downloading"
    task.started_at = 1000.0
    task.finished_at = time.time()

    service._apply_fallback(task)

    assert task.fallback_used is True
    assert task.kind is DownloadKind.IMAGE, "VIDEO → IMAGE"
    assert task.state is TaskState.PENDING
    assert task.error == "" and task.message == ""
    assert task.attempts == 0, "不归零的话 _run_video_task 的 while 直接不进循环"
    assert task.progress == 0.0
    assert task.speed == "" and task.eta == "" and task.stage == ""
    assert task.finished_at is None, "否则 duration 会算上上一轮失败的耗时"
    assert task.task_id == task_id_before, "task_id 必须不变，否则 UI 那一行会卡在失败"

    started = _started_payloads(events)
    assert len(started) == 1, "兜底要重新 publish 一次 STARTED 让 UI 知道重开了"
    assert started[0]["state"] == "pending"
    assert started[0]["smart"] is True
    assert started[0]["fallback_used"] is True
    assert started[0]["task_id"] == task_id_before


def test_apply_fallback_switches_back_to_video(services, tmp_path: Path) -> None:
    """反方向也要能切：IMAGE → VIDEO（图片站粘了个视频链接）。"""
    state = RunnerState()
    service, _bus, _events = services(state)
    task = DownloadTask(
        url="https://example.com/v", options=_options(tmp_path), kind=DownloadKind.IMAGE,
        smart=True,
    )
    task.state = TaskState.FAILED
    task.error = "Unsupported URL"

    service._apply_fallback(task)

    assert task.kind is DownloadKind.VIDEO


# ---------------------------------------------------------------------------
# 9. 边界：非单链接 kind 不参与兜底
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kind",
    [DownloadKind.PROFILE, DownloadKind.PLAYLIST, DownloadKind.COURSE, DownloadKind.CONVERT],
)
def test_should_fallback_ignores_batch_and_convert_kinds(
    services, tmp_path: Path, kind: DownloadKind
) -> None:
    state = RunnerState()
    service, _bus, _events = services(state)
    task = DownloadTask(url="https://example.com/v", options=_options(tmp_path), kind=kind, smart=True)
    task.state = TaskState.FAILED
    task.error = "Unsupported URL"

    assert service._should_fallback(task) is False


def test_should_fallback_false_after_used(services, tmp_path: Path) -> None:
    """fallback_used 一旦为真就再也不兜底（这条是"只兜一次"的根本保证）。"""
    state = RunnerState()
    service, _bus, _events = services(state)
    task = DownloadTask(
        url="https://example.com/v", options=_options(tmp_path), kind=DownloadKind.VIDEO, smart=True
    )
    task.state = TaskState.FAILED
    task.error = "Unsupported URL"

    assert service._should_fallback(task) is True
    task.fallback_used = True
    assert service._should_fallback(task) is False


# ---------------------------------------------------------------------------
# 9. 反向兜底：图片失败 → 换视频（按图片错误码判定，不依赖中文文案）
#
# 这一组补的是原清单漏掉的方向。原实现里 _should_fallback 对图片失败也调
# is_unsupported_error()（只认英文关键词），而图片管线报的是中文 +
# "[IMAGE_xxx]"，于是"被判成图片、实际是视频"的链接永远不会被救回来。
# 现在改成按错误码白名单判定（_image_failure_suggests_wrong_kind）。
# ---------------------------------------------------------------------------
def _video_success(out: Path) -> tuple[Path, RunnerState]:
    """造一次"视频下载成功"：产物落盘 + 打最终路径 mark。"""
    out.mkdir(parents=True, exist_ok=True)
    clip = out / "clip.mp4"
    clip.write_bytes(b"fake mp4")
    state = RunnerState(
        script=[ProcessOutcome(exit_code=0, lines=[f"{FINAL_PATH_MARKER}:{clip}"])]
    )
    return clip, state


def test_image_failure_falls_back_to_video_and_succeeds(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """图片管线报"页面里没有图片" → 换成视频下载并成功。"""
    clip, state = _video_success(tmp_path / "out")

    image_state = ImageState(error="没找到图片", error_code="IMAGE_NO_IMAGE_FOUND")
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    service, _bus, events = services(state, max_attempts=1)
    # .jpg 结尾 → guess_kind 判 IMAGE（前置条件，先断言住）
    task = service.submit("https://cdn.example.com/mv/cover.jpg", _options(tmp_path), smart=True)
    assert task.kind is DownloadKind.IMAGE, "前置：分类器应判成图片"
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.COMPLETED, task.error
    assert task.fallback_used is True
    assert task.kind is DownloadKind.VIDEO, "兜底后应切到视频"
    assert task.final_path == str(clip.resolve())
    assert image_state.calls == 1, "图片管线只试一次"
    assert len(state.calls) == 1, "视频只跑一次（max_attempts=1）"

    started = _started_payloads(events)
    assert [p["state"] for p in started] == ["running", "pending", "running"]
    assert started[1]["fallback_used"] is True, "中间那条就是兜底重启"


@pytest.mark.parametrize(
    "code",
    [
        "IMAGE_NETWORK",
        "IMAGE_HTTP",
        "IMAGE_FORBIDDEN",
        "IMAGE_RATE_LIMITED",
        "IMAGE_WRITE_FAILED",
        "IMAGE_TOO_SMALL",
    ],
)
def test_image_transient_errors_do_not_fall_back(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """网络/权限/限流/写盘/尺寸类失败，换视频也是白跑一轮，必须原地失败。"""
    image_state = ImageState(error="请求失败", error_code=code)
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState()
    service, _bus, _events = services(state, max_attempts=1)
    task = service.submit("https://cdn.example.com/mv/cover.jpg", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.fallback_used is False
    assert len(state.calls) == 0, "不该去调视频下载器"
    assert image_state.calls == 1


def test_image_fallback_also_happens_only_once(
    services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """图片→视频兜底之后视频也失败：不许再切回图片（A→B→A 循环）。"""
    image_state = ImageState(error="没找到图片", error_code="IMAGE_NO_IMAGE_FOUND")
    monkeypatch.setattr(ds, "run_image_batch", _image_fake(image_state))

    state = RunnerState(
        script=[_failed_outcome("ERROR: Unsupported URL: https://cdn.example.com/mv/cover.jpg")]
    )
    service, _bus, _events = services(state, max_attempts=1)
    task = service.submit("https://cdn.example.com/mv/cover.jpg", _options(tmp_path), smart=True)
    assert service.wait(timeout=5) is True

    assert task.state is TaskState.FAILED
    assert task.fallback_used is True
    assert image_state.calls == 1, "图片只试一次"
    assert len(state.calls) == 1, "视频只试一次——不能再回到图片"

