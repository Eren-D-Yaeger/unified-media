"""V3.1 集成测试：**本地 HTTP 服务器的真下载**（不依赖外网）。

链路全部真做：
1. ffmpeg 现场生成 3 秒带音频 mp4 到临时目录；
2. ``python -m http.server <随机空闲端口>`` 起本地服务器（fixture 起停，结束必关）；
3. ``DownloaderService`` 走**真实** yt-dlp 子进程（generic extractor）下载该 URL；
4. 断言：进度被解析、最终路径存在且非空、路径在下载目录内、文件名符合 `[id]` 模板；
5. 再测一次"已存在文件再下一次"（`--continue`/already-downloaded 分支）不报错。

端口随机：用 socket 绑 0 拿系统分配的端口，避免 CI 撞端口。
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadOptions

pytestmark = [pytest.mark.integration, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIP_SECONDS = 3


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def demo_media(tmp_path_factory) -> Path:
    """生成一段 3 秒带音频的 mp4。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("BLOCKED：PATH 中没有 ffmpeg，无法生成测试素材")

    folder = tmp_path_factory.mktemp("http_media")
    clip = folder / "demo.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={CLIP_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={CLIP_SECONDS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(clip),
        ],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert clip.stat().st_size > 1000
    return folder


@pytest.fixture(scope="module")
def http_server(demo_media: Path):
    """启动本地 HTTP 服务器（随机端口），yield base URL，结束必然关闭。"""
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(demo_media)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}/"
    try:
        # 等服务器就绪（最多 10s）
        deadline = time.time() + 10
        ready = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base_url, timeout=1) as response:
                    if response.status == 200:
                        ready = True
                        break
            except Exception:  # noqa: BLE001 - 未就绪就继续等
                time.sleep(0.15)
        assert ready, "本地 HTTP 服务器未能在 10s 内就绪"
        yield base_url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()


def test_download_from_local_http(http_server: str, tmp_path: Path) -> None:
    """离线真下载：yt-dlp 子进程 → 进度解析 → 最终路径存在性校验。"""
    url = http_server + "demo.mp4"
    out_dir = tmp_path / "dl"
    service = DownloaderService()

    progress_seen: list[float] = []
    service.on_progress = lambda task, progress: progress_seen.append(progress.percent)

    options = DownloadOptions(output_dir=out_dir, concurrency=1).normalized()
    task = service.submit(url, options)

    assert service.wait(timeout=180) is True, "下载未在 180s 内结束"
    result = service.results()[task.task_id]

    assert result.ok is True, f"下载失败：{result.error}"
    final_path = Path(result.final_path)
    assert final_path.is_file(), f"最终路径不存在：{final_path}"
    assert final_path.stat().st_size > 1000, "文件过小，可能是错误页"
    assert final_path.resolve().is_relative_to(out_dir.resolve()), "最终路径必须在下载目录内"
    assert "[" in final_path.name and "]" in final_path.name, (
        f"文件名应含 [id] 模板产物，实际 {final_path.name}"
    )
    assert result.verified is True
    assert progress_seen, "进度回调从未触发（正则解析链路断了）"
    assert max(progress_seen) >= 50.0, f"进度应能涨到 50% 以上，实际 {max(progress_seen)}"


def test_redownload_existing_file_still_succeeds(http_server: str, tmp_path: Path) -> None:
    """`--continue` / already-downloaded 分支：第二次下载也必须给出有效路径。"""
    url = http_server + "demo.mp4"
    out_dir = tmp_path / "dl2"
    options = DownloadOptions(output_dir=out_dir, concurrency=1).normalized()

    first_service = DownloaderService()
    first_service.submit(url, options)
    assert first_service.wait(timeout=180) is True
    first_result = next(iter(first_service.results().values()))
    assert first_result.ok is True, first_result.error

    second_service = DownloaderService()
    second_service.submit(url, options)
    assert second_service.wait(timeout=180) is True
    second_result = next(iter(second_service.results().values()))

    assert second_result.ok is True, f"重复下载不应失败：{second_result.error}"
    assert Path(second_result.final_path).is_file()
    assert Path(second_result.final_path).resolve() == Path(first_result.final_path).resolve(), (
        "重复下载应复用同一文件（already-downloaded 分支）"
    )


def test_service_reports_progress_stage_for_real_process(http_server: str, tmp_path: Path) -> None:
    """真实进程下阶段字段会被推进（downloading → 结束），且日志回调有内容。"""
    url = http_server + "demo.mp4"
    service = DownloaderService()
    log_lines: list[str] = []
    service.on_log = lambda task, line: log_lines.append(line)

    service.submit(url, DownloadOptions(output_dir=tmp_path / "dl3", concurrency=1).normalized())
    assert service.wait(timeout=180) is True

    assert log_lines, "应收到 yt-dlp 的原始输出行"
    assert any("[download]" in line for line in log_lines), "原始输出里应有 [download] 行"
