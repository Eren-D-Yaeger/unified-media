# 迁移来源：LocalSpeedPlayer/src/local_speed_player/utils/mpv_locator.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""定位并加载 libmpv 动态库。

Windows 下 python-mpv 需要能找到 libmpv-2.dll。搜索顺序：
1. PyInstaller 解包目录 (_MEIPASS)
2. 程序根目录
3. 程序根目录/vendor
4. 程序根目录/vendor/mpv
5. 系统 PATH

找到后会把所在目录加入 os.add_dll_directory 与 PATH，方便 python-mpv 加载。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .logging_util import get_logger

logger = get_logger("mpv_locator")

WIN_DLL_NAMES = ("libmpv-2.dll", "mpv-2.dll", "libmpv.dll")
POSIX_LIB_NAMES = ("libmpv.so.2", "libmpv.so.1", "libmpv.so", "libmpv.2.dylib", "libmpv.dylib")


def candidate_dirs() -> list[Path]:
    from .player_config import app_root, resource_dir, vendor_dir

    res = resource_dir()
    ven = vendor_dir()
    dirs: list[Path] = []
    for d in (
        res,                    # PyInstaller 解包根（onedir 的 _internal / onefile 的 _MEIPASS）
        res / "vendor",
        res / "vendor" / "mpv",
        app_root(),             # exe 所在目录（便携模式）
        ven,                    # 源码模式：项目根/vendor
        ven / "mpv",
        app_root() / "mpv",
        Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else None,
    ):
        if d is None:
            continue
        d = Path(d)
        if d not in dirs:
            dirs.append(d)
    return dirs


def find_libmpv() -> Path | None:
    """返回找到的 libmpv 动态库完整路径，找不到返回 None。"""
    names = WIN_DLL_NAMES if sys.platform == "win32" else POSIX_LIB_NAMES
    for d in candidate_dirs():
        try:
            if not d.is_dir():
                continue
        except OSError:
            continue
        for name in names:
            p = d / name
            if p.is_file():
                return p
    return None


def prepare_dll_search_path() -> Path | None:
    """把 libmpv 所在目录注册到 DLL 搜索路径，返回库路径。"""
    lib = find_libmpv()
    if lib is None:
        logger.warning("未找到 libmpv 动态库，候选目录: %s", [str(d) for d in candidate_dirs()])
        return None

    lib_dir = str(lib.parent)
    if sys.platform == "win32":
        try:
            os.add_dll_directory(lib_dir)
        except (AttributeError, FileNotFoundError, OSError) as exc:  # pragma: no cover
            logger.warning("add_dll_directory 失败: %s", exc)
    # 同时加入 PATH，兼容旧式 DLL 加载
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if lib_dir not in path_parts:
        os.environ["PATH"] = lib_dir + os.pathsep + os.environ.get("PATH", "")
    # python-mpv 在没有参数时会尝试从这些环境变量推断
    os.environ.setdefault("PYMPV_DLL", str(lib))
    logger.info("已定位 libmpv: %s", lib)
    return lib


def load_libmpv_ctypes():
    """直接用 ctypes 加载 libmpv，便于在 python-mpv 之前做可用性验证。"""
    import ctypes

    lib = prepare_dll_search_path()
    if lib is None:
        raise FileNotFoundError(
            "未找到 libmpv-2.dll。请将其放入程序目录或 vendor 子目录。"
        )
    if sys.platform == "win32":
        dll = ctypes.CDLL(str(lib))
    else:  # pragma: no cover - 本项目面向 Windows
        dll = ctypes.CDLL(str(lib), mode=ctypes.RTLD_GLOBAL)
    return dll, lib
