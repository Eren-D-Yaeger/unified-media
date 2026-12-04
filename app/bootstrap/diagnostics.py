"""运行期诊断信息（版本号 / 路径 / 外部工具），启动时写进日志。

用途：打包版出问题时，用户在日志里就能看到"mpv 版本、ffmpeg 版本、三种路径形态"，
不必远程连过去猜。全部实现都做异常兜底——诊断失败绝不能阻断启动。
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
from pathlib import Path

from app import __version__
from app.bootstrap import resources

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _libmpv_client_version(dll_path: Path) -> str:
    """用 ctypes 读 libmpv 的 client API 版本（不创建 mpv 实例，快且无副作用）。"""
    try:
        lib = ctypes.WinDLL(str(dll_path))  # type: ignore[attr-defined]
        lib.mpv_client_api_version.restype = ctypes.c_ulong
        raw = int(lib.mpv_client_api_version())
        return f"{(raw >> 16) & 0xFFFF}.{raw & 0xFFFF}"
    except Exception as exc:  # noqa: BLE001
        return f"未知（{type(exc).__name__}）"


def _tool_version(executable: str) -> str:
    """跑 `<tool> -version` 取第一行。"""
    try:
        completed = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_CREATE_NO_WINDOW,
        )
        first = (completed.stdout or completed.stderr or "").strip().splitlines()
        return first[0] if first else "未知"
    except Exception as exc:  # noqa: BLE001
        return f"不可用（{type(exc).__name__}）"


def runtime_info() -> dict[str, str]:
    """收集诊断信息（不抛异常）。"""
    info: dict[str, str] = {
        "app_version": __version__,
        "python": sys.version.split()[0],
        "frozen": str(resources.is_frozen()),
        "app_root": str(resources.app_root()),
        "meipass": str(resources.bundle_dir() or ""),
        "exe_dir": str(resources.executable_dir()),
        "libmpv_dir": str(resources.libmpv_dir()),
    }
    dll = resources.libmpv_dir() / "libmpv-2.dll"
    info["libmpv_dll"] = str(dll) if dll.is_file() else "缺失"
    info["libmpv_api"] = _libmpv_client_version(dll) if dll.is_file() else "-"
    info["ffmpeg"] = resources.ffmpeg_path()
    try:
        import importlib.metadata as metadata

        info["yt_dlp"] = metadata.version("yt-dlp")
    except Exception:  # noqa: BLE001
        info["yt_dlp"] = "未知"
    try:
        import PySide6

        info["pyside6"] = PySide6.__version__
    except Exception:  # noqa: BLE001
        info["pyside6"] = "未知"
    return info


def log_runtime_info(logger: logging.Logger | None = None, *, with_tool_versions: bool = True) -> dict[str, str]:
    """把诊断信息写进日志；``with_tool_versions=False`` 时跳过子进程探测（跑测试用）。"""
    log = logger or logging.getLogger("unifiedmedia.diagnostics")
    info = runtime_info()

    if with_tool_versions:
        info["ffmpeg_version"] = _tool_version(resources.ffmpeg_path())
        info["ffprobe_version"] = _tool_version(resources.ffprobe_path())
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--version"],
                capture_output=True, text=True, timeout=15, creationflags=_CREATE_NO_WINDOW,
            )
            info["yt_dlp_version"] = (completed.stdout or "").strip() or "未知"
        except Exception:  # noqa: BLE001
            info["yt_dlp_version"] = "不可用"

    for key, value in info.items():
        log.info("运行环境 | %-16s = %s", key, value)
    return info
