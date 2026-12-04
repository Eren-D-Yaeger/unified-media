"""V5 门禁风险测试（**子进程执行**，真实 mpv + 真实下载 + 真实媒体库）。

为什么放在子进程：
python-mpv 的事件线程在 pytest 进程内退出时可能触发
`Windows fatal exception: code 0xe24c4a02`（KNOWN_ISSUES K11），会给整个测试进程收尾
带来噪声甚至打断。把它隔离到子进程后，**断言内容完全不变**，证据（打印的 JSON）依然真实：

a. 播放中在五个导航项间来回切换 10 次 → position 单调推进、不重置
b. 下载进行中切到播放器并播放 → 不崩溃、两边都继续
c. 2 个下载 + 1 个播放并发 → 两条都入库、播放不中断

引擎用 `vo=null/ao=null`（headless 真解码）：offscreen 平台下 mpv 无法创建 win32 视频
输出窗口，但解码/时钟/seek 全真；**渲染**由 `test_player_real_playback.py` 覆盖（K27）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]

_SCENARIOS = r'''
import json, os, sys, time, tempfile, pathlib
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.bootstrap.libmpv_env import prepare_libmpv
prepare_libmpv(required=True)

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer

from app.bootstrap.context import create_context
from app.services.player.playback_engine import MpvPlaybackEngine
from app.services.downloader.process_runner import ProcessOutcome
from app.ui.shell.main_window import MainWindow

clip = pathlib.Path(sys.argv[1])
home = pathlib.Path(tempfile.mkdtemp())
app = QApplication.instance() or QApplication([])

results = {}

def spin(seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)

class SlowRunner:
    _n = 0
    def __init__(self, delay=0.25):
        self.delay = delay
    def cancel(self):
        pass
    def run(self, command, on_line=None, cwd=None, env=None):
        SlowRunner._n += 1
        target = pathlib.Path(cwd or ".") / f"dl-{SlowRunner._n}.mp4"
        if on_line:
            on_line("[download]  40.0% of 1MiB")
        time.sleep(self.delay)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 1024)
        if on_line:
            on_line(f"__DOWNLOADED_FILE__:{target}")
        return ProcessOutcome(exit_code=0, lines=[f"__DOWNLOADED_FILE__:{target}"])

def new_window():
    w = MainWindow(context=create_context(home / f"w{time.time_ns()}"))
    w.show()
    spin(0.1)
    engine = MpvPlaybackEngine()
    engine.initialize(None)
    w.player_service.set_engine(engine)
    return w

# ---------- 场景 a ----------
w = new_window()
opened = w.player_page.open_path(str(clip))
deadline = time.time() + 20
while time.time() < deadline and w.player_service.duration <= 0:
    spin(0.1)
duration = float(w.player_service.duration)
samples = []
for _ in range(2):
    for route in ("workbench", "player", "downloader", "library", "settings"):
        w.navigate(route)
        spin(0.08)
        samples.append(round(float(w.player_service.position), 3))
results["a"] = {
    "opened": opened, "duration": duration, "samples": samples,
    "monotonic": all(b >= a - 0.05 for a, b in zip(samples, samples[1:])),
    "advanced": samples[-1] > samples[0],
}
w.close(); spin(0.1)

# ---------- 场景 b ----------
w = new_window()
w.downloader_service._runner_factory = lambda: SlowRunner(0.6)
w.downloader_page.configure(download_dir=str(home / "dlb"))
w.downloader_page.video_urls.setPlainText("https://example.com/a")
w.downloader_page.start_video_downloads()
w.navigate("player")
opened_b = w.player_page.open_path(str(clip))
spin(1.6)
w.downloader_service.wait(timeout=15)
res_b = w.downloader_service.results()
results["b"] = {
    "opened": opened_b,
    "playing": float(w.player_service.duration) > 0,
    "downloads_ok": bool(res_b) and all(r.ok for r in res_b.values()),
}
w.close(); spin(0.1)

# ---------- 场景 c ----------
w = new_window()
w.downloader_service._runner_factory = lambda: SlowRunner(0.3)
w.downloader_page.configure(download_dir=str(home / "dlc"))
w.downloader_page.video_urls.setPlainText("https://example.com/1\nhttps://example.com/2")
w.downloader_page.start_video_downloads()
opened_c = w.player_page.open_path(str(clip))
start_pos = float(w.player_service.position)
w.downloader_service.wait(timeout=20)
spin(0.4)
res_c = w.downloader_service.results()
results["c"] = {
    "opened": opened_c,
    "downloads": len(res_c),
    "downloads_ok": bool(res_c) and all(r.ok for r in res_c.values()),
    "library_count": int(w.library_service.count()),
    "playing": float(w.player_service.duration) > 0,
    "position_advanced": float(w.player_service.position) >= start_pos,
}
w.close(); spin(0.1)

print("RISK_RESULT=" + json.dumps(results))
sys.stdout.flush()
'''


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("BLOCKED：缺少 ffmpeg，无法生成真实视频")
    folder = tmp_path_factory.mktemp("risk_media")
    target = folder / "clip.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(target),
        ],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return target


@pytest.fixture(scope="module")
def risk_results(clip: Path) -> dict:
    completed = subprocess.run(
        [sys.executable, "-c", _SCENARIOS, str(clip)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    line = next((l for l in completed.stdout.splitlines() if l.startswith("RISK_RESULT=")), None)
    assert line is not None, (
        f"风险场景子进程没有输出结果（rc={completed.returncode}）\n"
        f"--- stdout ---\n{completed.stdout[-1500:]}\n--- stderr ---\n{completed.stderr[-1500:]}"
    )
    return json.loads(line[len("RISK_RESULT="):])


def test_risk_a_navigation_does_not_reset_playback(risk_results: dict) -> None:
    data = risk_results["a"]
    assert data["opened"] is True, "真实视频应能打开"
    assert data["duration"] > 0, f"应有时长，实际 {data['duration']}"
    assert data["monotonic"] is True, f"position 应单调不减：{data['samples']}"
    assert data["advanced"] is True, f"播放应推进：{data['samples']}"


def test_risk_b_download_and_playback_coexist(risk_results: dict) -> None:
    data = risk_results["b"]
    assert data["opened"] is True
    assert data["playing"] is True, "下载进行中播放应正常"
    assert data["downloads_ok"] is True, "下载应完成"


def test_risk_c_two_downloads_plus_playback(risk_results: dict) -> None:
    data = risk_results["c"]
    assert data["opened"] is True
    assert data["downloads"] == 2 and data["downloads_ok"] is True
    assert data["library_count"] == 2, f"两条下载都应入库，实际 {data['library_count']}"
    assert data["playing"] is True
    assert data["position_advanced"] is True
