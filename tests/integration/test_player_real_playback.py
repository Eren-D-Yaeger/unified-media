"""V2 集成测试：用 ffmpeg 生成 5 秒真实视频，交给真实 libmpv 播放。

为什么全程在**子进程**里跑：
- 需要真实 libmpv（``prepare_libmpv()`` 注入 PATH → ``import mpv``）；
- K11：python-mpv 的 mpv 事件线程在 ``terminate()`` 时可能在 pytest 进程里打印
  ``Windows fatal exception``。放进子进程后，证据（退出码 + 打印出来的
  duration/seek/speed/eof）依然真实，但不污染测试进程。

断言的是**行为**而不是"没报错"：
``duration > 0``、``seek(2.0) 后 position ≥ 1.9``、``set_speed(2.0) 读回 2.0``、``eof 触发``。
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
CLIP_SECONDS = 5

_PLAYBACK_PROBE = r'''
import json, sys, time
from app.bootstrap.libmpv_env import prepare_libmpv
prepare_libmpv(required=True)

from app.services.player.player_service import PlayerService
from app.services.player.playback_engine import MpvPlaybackEngine
from app.services.player.history_service import HistoryService
import tempfile, pathlib

video = sys.argv[1]
tmp = pathlib.Path(tempfile.mkdtemp())
engine = MpvPlaybackEngine()
service = PlayerService(engine=engine, history=HistoryService(tmp / "h.json"))
service.initialize(None)          # 无窗口：vo=null / ao=null，headless 但真实解码

out = {}
ok = service.open(video)
out["opened"] = ok

deadline = time.time() + 20
duration = 0.0
while time.time() < deadline:
    snap = service.tick()
    duration = snap.duration
    if duration > 0:
        break
    time.sleep(0.05)
out["duration"] = round(float(duration), 2)

# seek 到 2.0s 后读位置
service.seek(2.0)
time.sleep(0.45)
service.tick()
out["seek_position"] = round(float(service.position), 2)

# 倍速：设 2.0 读回
service.set_speed(2.0)
time.sleep(0.2)
out["speed"] = round(float(service.speed), 2)

# 放完触发 EOF（2x 速度下剩余约 1.5s，给足余量）
eof_seen = False
deadline = time.time() + 25
while time.time() < deadline:
    snap = service.tick()
    if snap.eof:
        eof_seen = True
        break
    time.sleep(0.05)
out["eof"] = eof_seen

# 按旧项目顺序收尾：先撤 overlay，再 shutdown
service.shutdown()
print("RESULT=" + json.dumps(out))
sys.stdout.flush()
'''


@pytest.fixture(scope="module")
def test_clip(tmp_path_factory) -> Path:
    """用 ffmpeg 生成 5 秒测试视频（不提交二进制，运行时合成）。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("PATH 中没有 ffmpeg，跳过真实播放集成测试")

    folder = tmp_path_factory.mktemp("media")
    clip = folder / "clip.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={CLIP_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={CLIP_SECONDS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(clip),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, f"ffmpeg 生成测试视频失败：{completed.stderr}"
    assert clip.is_file() and clip.stat().st_size > 1000
    return clip


def test_real_mpv_playback_duration_seek_speed_eof(test_clip: Path) -> None:
    """真实 libmpv：打开 → duration → seek → 倍速 → EOF → 收尾。"""
    completed = subprocess.run(
        [sys.executable, "-c", _PLAYBACK_PROBE, str(test_clip)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, (
        f"播放子进程失败（{completed.returncode}）\n"
        f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    )

    line = next((l for l in completed.stdout.splitlines() if l.startswith("RESULT=")), None)
    assert line, f"子进程没有输出结果：{completed.stdout}\n{completed.stderr}"
    result = json.loads(line[len("RESULT="):])

    assert result["opened"] is True
    assert result["duration"] > 0, f"duration 应大于 0，实际 {result['duration']}"
    assert abs(result["duration"] - CLIP_SECONDS) < 1.0, f"时长应接近 {CLIP_SECONDS}s，实际 {result['duration']}"
    assert result["seek_position"] >= 1.9, f"seek(2.0) 后位置应 ≥1.9，实际 {result['seek_position']}"
    assert result["speed"] == pytest.approx(2.0, abs=0.01), f"倍速读回应等于设定值，实际 {result['speed']}"
    assert result["eof"] is True, "5 秒视频在 2 倍速下应能播到 EOF"


def test_speed_pitch_correction_setting_is_passed() -> None:
    """倍速不变调：确认迁移层把 audio-pitch-correction 传给了 mpv（源码级契约）。"""
    source = (REPO_ROOT / "app" / "adapters" / "localspeedplayer" / "libmpv_adapter.py").read_text(
        encoding="utf-8"
    )

    assert "audio_pitch_correction" in source
    assert "idle=\"yes\"" in source or 'idle="yes"' in source
    assert "keep_open=\"yes\"" in source or 'keep_open="yes"' in source
    assert 'sub_auto="no"' in source
    assert "SUB_OSD_SPACE_W" in source and "SUB_OSD_SPACE_H" in source


def test_overlay_space_is_fixed_1280x720(tmp_path: Path) -> None:
    """红线：overlay 坐标空间是 1280×720，与窗口/osd_dimensions 无关。"""
    from app.adapters.localspeedplayer import player_config

    assert (player_config.SUB_OSD_SPACE_W, player_config.SUB_OSD_SPACE_H) == (1280, 720)
