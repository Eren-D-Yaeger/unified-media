"""单元测试：`DownloadKind.IMAGE` 的分派（服务层接线，不联网）。

核心回归点（旧缺陷）：**图片任务绝不能再被拼成 yt-dlp 视频命令**
（`-f bestvideo*+bestaudio/best --merge-output-format mp4`）。
这里用"一被调用就爆炸"的 runner 工厂证明这一点。

管线本身被 monkeypatch 掉：本文件只验证
`DownloaderService → image_pipeline.run_batch → DownloadResult` 的接线。
管线行为由 `tests/unit/test_image_pipeline.py` 覆盖。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader import download_service as ds
from app.services.downloader.download_service import DownloaderService
from app.services.downloader.image_models import (
    ImageBatchResult,
    ImageOptions,
    ImageProgress,
    ImageResult,
)
from app.services.downloader.models import (
    DownloadKind,
    DownloadOptions,
    DownloadTask,
    TaskState,
)
from app.services.downloader.ytdlp_commands import build_download_command

pytestmark = pytest.mark.unit


def _explode_runner_factory():  # noqa: ANN202
    raise AssertionError("图片任务不能构造 yt-dlp 进程（说明 IMAGE 分派没生效）")


@pytest.fixture()
def service() -> DownloaderService:
    created = DownloaderService(runner_factory=_explode_runner_factory)
    yield created
    created.shutdown(timeout=2.0)


def _image_options(tmp_path: Path, **kwargs) -> DownloadOptions:  # noqa: ANN003
    return DownloadOptions(
        output_dir=tmp_path / "out", kind=DownloadKind.IMAGE, **kwargs
    ).normalized()


def test_image_kind_is_not_sent_to_ytdlp(tmp_path: Path) -> None:
    """`build_download_command` 必须明确拒绝 IMAGE（而不是偷偷拼视频命令）。"""
    options = _image_options(tmp_path)

    with pytest.raises(ValueError) as excinfo:
        build_download_command("https://site.test/a.jpg", options)

    assert "image_pipeline" in str(excinfo.value)


def test_image_task_dispatches_to_pipeline(service: DownloaderService, tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "out"
    out.mkdir(parents=True)
    first = out / "01.png"
    second = out / "02.png"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    seen: list[tuple[list[str], ImageOptions]] = []

    def fake_batch(urls, options, on_progress, *, should_stop=None):  # noqa: ANN001, ANN202
        seen.append((list(urls), options))
        if on_progress is not None:
            on_progress(ImageProgress(done=1, total=2, message="已处理 1/2 张"))
        return ImageBatchResult(
            results=[
                ImageResult(url="u1", ok=True, path=first),
                ImageResult(url="u2", ok=True, path=second),
            ],
            links=1,
        )

    monkeypatch.setattr(ds, "run_image_batch", fake_batch)

    task = service.submit("https://site.test/gallery/", _image_options(tmp_path), kind=DownloadKind.IMAGE)
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.COMPLETED, task.error
    assert seen[0][0] == ["https://site.test/gallery/"]
    assert task.files == [str(first), str(second)]
    assert task.final_path == str(first), "非每链接子目录时 final_path 给首张文件"


def test_image_task_per_link_folder_final_path_is_directory(
    service: DownloaderService, tmp_path: Path, monkeypatch
) -> None:
    folder = tmp_path / "out" / "site.test_gallery"
    folder.mkdir(parents=True)
    image = folder / "01.png"
    image.write_bytes(b"a")

    def fake_batch(urls, options, on_progress, *, should_stop=None):  # noqa: ANN001, ANN202
        return ImageBatchResult(
            results=[ImageResult(url="u1", ok=True, path=image)],
            directories=[folder],
            links=1,
        )

    monkeypatch.setattr(ds, "run_image_batch", fake_batch)

    task = service.submit(
        "https://site.test/gallery/", _image_options(tmp_path, per_link_folder=True), kind=DownloadKind.IMAGE
    )
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.COMPLETED, task.error
    assert task.final_path == str(folder)
    assert task.files == [str(image)]


def test_image_task_reports_readable_failure(service: DownloaderService, tmp_path: Path, monkeypatch) -> None:
    def fake_batch(urls, options, on_progress, *, should_stop=None):  # noqa: ANN001, ANN202
        return ImageBatchResult(
            results=[
                ImageResult(url="u1", ok=False, error="HTTP 404", error_code="IMAGE_HTTP"),
                ImageResult(url="u2", ok=False, error="图片尺寸过小", error_code="IMAGE_TOO_SMALL"),
            ],
            links=1,
        )

    monkeypatch.setattr(ds, "run_image_batch", fake_batch)

    task = service.submit("https://site.test/x.jpg", _image_options(tmp_path), kind=DownloadKind.IMAGE)
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.FAILED
    assert "HTTP 404" in task.error
    assert "共 2 张失败" in task.error


def test_image_task_cancel_is_honoured(service: DownloaderService, tmp_path: Path, monkeypatch) -> None:
    def fake_batch(urls, options, on_progress, *, should_stop=None):  # noqa: ANN001, ANN202
        return ImageBatchResult(results=[], links=1, cancelled=True)

    monkeypatch.setattr(ds, "run_image_batch", fake_batch)

    task = service.submit("https://site.test/x.jpg", _image_options(tmp_path), kind=DownloadKind.IMAGE)
    assert service.wait(timeout=10) is True

    assert task.state is TaskState.CANCELLED


def test_image_options_mapping(tmp_path: Path) -> None:
    """UI 三个参数 → ImageOptions 的映射（最小尺寸同时作用于宽和高）。"""
    options = _image_options(
        tmp_path, per_link_folder=True, min_image_size=200, image_concurrency=7, proxy="http://p:1"
    )
    task = DownloadTask(url="u", options=options, kind=DownloadKind.IMAGE)

    image_options = DownloaderService._image_options(task)

    assert image_options.per_link_folder is True
    assert (image_options.min_width, image_options.min_height) == (200, 200)
    assert image_options.concurrency == 7
    assert image_options.proxy == "http://p:1"
    assert image_options.output_dir == tmp_path / "out"


def test_video_tasks_still_use_ytdlp(service: DownloaderService, tmp_path: Path) -> None:
    """回归保护：非 IMAGE 任务仍然走 yt-dlp（这里断言它确实会去构造 runner）。"""
    from app.services.downloader.process_runner import ProcessOutcome

    class OkRunner:
        def cancel(self) -> None:
            return None

        def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
            return ProcessOutcome(exit_code=1, lines=["ERROR: 测试用失败"])

    created = DownloaderService(runner_factory=lambda: OkRunner())
    try:
        options = DownloadOptions(output_dir=tmp_path / "out", kind=DownloadKind.VIDEO).normalized()
        task = created.submit("https://example.com/v", options)
        assert created.wait(timeout=10) is True
        assert task.state is TaskState.FAILED
        assert "测试用失败" in task.error
    finally:
        created.shutdown(timeout=2.0)
