"""集成测试：libmpv 与 python-mpv 的真实绑定（不是 mock）。

守的是 `docs/ENVIRONMENT.md §7-1`：
**必须先在进程内注入 `lib\\mpv`，再 ``import mpv``，否则抛 OSError**。

为什么用**子进程**做绑定验证：
`python-mpv` 的 mpv 事件线程在 ``terminate()`` 时可能在本进程打印
``Windows fatal exception``（见 KNOWN_ISSUES K11；旧项目用 ``os._exit`` 规避）。
把它隔离在子进程里，既验证了真实绑定，又不让原生层的收尾噪声污染测试进程。
子进程退出码 + 真实打印的 core 版本，才是本测试的证据。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.bootstrap.libmpv_env import prepare_libmpv

pytestmark = [pytest.mark.integration, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 子进程里：先注入 PATH → 再 import mpv → 实例化 → 打印版本 → 释放
_BINDING_PROBE = """
from app.bootstrap.libmpv_env import prepare_libmpv

dll = prepare_libmpv(required=True)
print("DLL=" + str(dll), flush=True)

import mpv

player = mpv.MPV(vo="null", ao="null", ytdl=False)
try:
    print("MPV_VERSION=" + str(player.mpv_version), flush=True)
finally:
    player.terminate()
print("TERMINATED=ok", flush=True)
"""


def test_prepare_finds_the_real_bundled_dll() -> None:
    """真实工程里必须能找到 DLL（且不是占位文件）。"""
    dll = prepare_libmpv(required=True)

    assert dll is not None and dll.is_file()
    assert dll.name == "libmpv-2.dll"
    assert dll.stat().st_size > 100 * 1024 * 1024, "DLL 体积异常，可能是占位文件"


def test_python_mpv_binds_after_prepare_in_subprocess() -> None:
    """端到端：prepare_libmpv() → import mpv → MPV(vo=null) → terminate()。"""
    completed = subprocess.run(
        [sys.executable, "-c", _BINDING_PROBE],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, (
        "python-mpv 绑定失败\n"
        f"--- stdout ---\n{completed.stdout}\n"
        f"--- stderr ---\n{completed.stderr}"
    )
    assert "MPV_VERSION=mpv " in completed.stdout, completed.stdout
    assert "TERMINATED=ok" in completed.stdout, completed.stdout
    assert "libmpv-2.dll" in completed.stdout


def test_overlay_space_contract_is_1280x720() -> None:
    """V2 红线：ASS overlay 坐标空间固定 1280×720（禁止用 osd_dimensions 当坐标系）。

    这里对照旧工程源码固化契约常量；V2 迁入 ``mpv_engine.overlay_space()`` 后必须保持同一数值。
    """
    reference_config = (
        REPO_ROOT.parent
        / "UnifiedMedia_reference"
        / "LocalSpeedPlayer"
        / "src"
        / "local_speed_player"
        / "config.py"
    )
    if not reference_config.is_file():
        pytest.skip(f"参考工程不可用，跳过源码核对：{reference_config}")

    text = reference_config.read_text(encoding="utf-8")
    assert "SUB_OSD_SPACE_W = 1280" in text
    assert "SUB_OSD_SPACE_H = 720" in text
