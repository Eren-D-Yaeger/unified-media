"""V6 单元测试：运行期资源路径解析（源码 / _MEIPASS / exe 同目录 三种形态）。

打包后最常见的翻车点是"路径按源码形态算"，本文件把这个契约钉住。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.bootstrap import resources

pytestmark = pytest.mark.unit


def test_source_mode_root_is_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert resources.is_frozen() is False
    assert resources.app_root() == resources.source_root()
    assert (resources.app_root() / "app" / "main.py").is_file()


def test_source_mode_resource_path_points_to_styles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    dark = resources.resource_path("app", "resources", "styles", "dark.qss")
    assert dark.is_file(), dark


def test_frozen_mode_uses_meipass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """打包（onedir/onefile）时数据在 `sys._MEIPASS`。"""
    fake_meipass = tmp_path / "meipass"
    (fake_meipass / "app" / "resources" / "styles").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)

    assert resources.is_frozen() is True
    assert resources.app_root() == fake_meipass
    assert resources.resource_path("app", "resources", "styles") == fake_meipass / "app" / "resources" / "styles"
    assert resources.libmpv_dir() == fake_meipass / "lib" / "mpv"


def test_frozen_without_meipass_falls_back_to_exe_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "UnifiedMedia.exe"), raising=False)

    assert resources.executable_dir() == tmp_path
    assert resources.app_root() == tmp_path


def test_bin_dir_prefers_bundled_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """随包 `bin\\ffmpeg.exe` 必须优先于系统 PATH。"""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ffmpeg = fake_bin / resources.FFMPEG_NAME
    fake_ffmpeg.write_bytes(b"stub")
    monkeypatch.setattr(resources, "bin_dir", lambda: fake_bin)

    resolved = resources.ffmpeg_path()

    assert Path(resolved) == fake_ffmpeg


def test_bin_dir_falls_back_to_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """没有随包工具时回退 PATH（开发机形态）。"""
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    monkeypatch.setattr(resources, "bin_dir", lambda: empty_bin)
    monkeypatch.setattr(resources.shutil, "which", lambda name: r"C:\tools\ffmpeg.exe" if "ffmpeg" in name else None)

    assert resources.ffmpeg_path() == r"C:\tools\ffmpeg.exe"
    # ffprobe 找不到时回退裸命令名（让系统自己报错，而不是给一个错路径）
    monkeypatch.setattr(resources.shutil, "which", lambda name: None)
    assert resources.ffprobe_path() in ("ffprobe", "ffprobe.exe")


def test_describe_contains_all_modes() -> None:
    info = resources.describe()

    assert set(info) == {
        "frozen", "app_root", "meipass", "executable_dir",
        "bin_dir", "libmpv_dir", "ffmpeg", "ffprobe",
    }
    assert info["app_root"]


def test_libmpv_dir_does_not_exist_guard_does_not_crash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """libmpv 目录不存在时 describe() 也不能抛异常（打包失败时排障要用它）。"""
    monkeypatch.setattr(resources, "libmpv_dir", lambda: tmp_path / "nope")
    info = resources.describe()

    assert info["libmpv_dir"].endswith("nope")


# ---------------------------------------------------------------------------
# bin_dir() 冻结态候选目录（PyInstaller 6 onedir 把运行文件放进 _internal\）
# ---------------------------------------------------------------------------


def _fake_frozen_exe(monkeypatch: pytest.MonkeyPatch, exe_dir: Path) -> None:
    """把进程伪装成冻结态，exe 落在 ``exe_dir``（不创建真实进程环境）。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "UnifiedMedia.exe"), raising=False)


def test_bin_dir_frozen_prefers_exe_bin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """冻结态：``<exe>\\bin\\ffmpeg.exe`` 存在时优先用它（兼容某些打包布局）。"""
    exe_dir = tmp_path / "dist"
    bundled = exe_dir / "bin"
    bundled.mkdir(parents=True)
    (bundled / resources.FFMPEG_NAME).write_bytes(b"")  # 空文件占位，不造大文件
    _fake_frozen_exe(monkeypatch, exe_dir)

    assert resources.bin_dir() == bundled


def test_bin_dir_frozen_falls_back_to_internal_bin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """核心用例：``<exe>\\bin`` 不存在，但 ``<exe>\\_internal\\bin\\ffmpeg.exe`` 存在。"""
    exe_dir = tmp_path / "dist"
    internal_bin = exe_dir / "_internal" / "bin"
    internal_bin.mkdir(parents=True)
    internal_ffmpeg = internal_bin / resources.FFMPEG_NAME
    internal_ffmpeg.write_bytes(b"")
    _fake_frozen_exe(monkeypatch, exe_dir)

    assert not (exe_dir / "bin").exists()
    assert resources.bin_dir() == internal_bin
    # 端到端：_resolve_tool 必须命中随包 ffmpeg，而不是系统 PATH
    monkeypatch.setattr(resources.shutil, "which", lambda name: r"C:\winget\ffmpeg.exe")
    assert resources.ffmpeg_path() == str(internal_ffmpeg)


def test_bin_dir_frozen_without_any_candidate_returns_exe_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """两者都不存在：回退旧行为返回 ``<exe>\\bin``，不抛异常（保底不让程序起不来）。"""
    exe_dir = tmp_path / "dist"
    exe_dir.mkdir()
    _fake_frozen_exe(monkeypatch, exe_dir)

    assert resources.bin_dir() == exe_dir / "bin"


def test_bin_dir_source_mode_is_repo_bin(monkeypatch: pytest.MonkeyPatch) -> None:
    """源码态（非冻结）行为不变：仍然用仓库根的 ``bin\\``。"""
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert resources.is_frozen() is False
    assert resources.bin_dir() == resources.source_root() / resources.BIN_DIR_NAME
    # 源码树里随包 ffmpeg 存在时，解析结果必须落在仓库 bin\ 下（不被 _internal 分支影响）
    if (resources.bin_dir() / resources.FFMPEG_NAME).is_file():
        assert Path(resources.ffmpeg_path()) == resources.bin_dir() / resources.FFMPEG_NAME
