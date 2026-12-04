"""libmpv DLL 定位与进程内 PATH 注入。

**为什么存在这个模块**：``python-mpv`` 在 ``import mpv`` 时用 ctypes 按 ``%PATH%``
搜索 ``libmpv-2.dll``。项目把 DLL 放在 ``lib\\mpv\\``（不在系统 PATH 里），
所以必须在**任何 ``import mpv`` 之前**把该目录前置到进程 PATH，否则直接抛::

    OSError: Cannot find mpv-1.dll, mpv-2.dll or libmpv-2.dll in your system %PATH%

三条硬约束：
1. 只改进程内 ``os.environ["PATH"]``，**绝不修改系统 PATH**；
2. 调用顺序不可颠倒——``app/main.py`` 在 ``run()`` 的第一件事就调用 :func:`prepare_libmpv`；
3. 路径解析要同时支持**源码运行**与 **PyInstaller**（``sys._MEIPASS`` / exe 同级目录）。

Windows 上额外调用 ``os.add_dll_directory``（句柄必须保活，否则目录会被移除），
因为 Python 3.8+ 不再把 PATH 用于依赖 DLL 的搜索。

本模块只依赖标准库，不 import Qt、不 import mpv。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

DLL_NAME: str = "libmpv-2.dll"

#: 覆盖 libmpv 目录的环境变量（便于测试与特殊部署）。
ENV_LIBMPV_DIR: str = "UNIFIEDMEDIA_LIBMPV_DIR"

#: libmpv 在项目/打包产物内的相对位置。
LIBMPV_RELATIVE: tuple[str, str] = ("lib", "mpv")

_logger = logging.getLogger("unifiedmedia.bootstrap.libmpv")

#: ``os.add_dll_directory`` 返回的句柄必须保活，否则搜索目录会被撤销。
_dll_handles: list[object] = []

#: 已经注入过的目录（幂等标记）。
_prepared_dir: Path | None = None


def project_root() -> Path:
    """源码模式下的项目根目录（``app/bootstrap/libmpv_env.py`` → 上两级）。"""
    return Path(__file__).resolve().parents[2]


def bundled_root() -> Path:
    """运行期根目录：PyInstaller 下是 ``sys._MEIPASS``，源码模式是项目根。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return project_root()


def candidate_dirs() -> tuple[Path, ...]:
    """按优先级返回可能存放 ``libmpv-2.dll`` 的目录（去重保序）。"""
    candidates: list[Path] = []

    override = os.environ.get(ENV_LIBMPV_DIR)
    if override:
        candidates.append(Path(override))

    root = bundled_root()
    candidates.append(root.joinpath(*LIBMPV_RELATIVE))

    # 源码模式：即使被 PyInstaller 覆盖过 _MEIPASS，也允许回落到仓库内 DLL
    candidates.append(project_root().joinpath(*LIBMPV_RELATIVE))

    # onedir 打包：exe 同级的 lib\mpv
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent.joinpath(*LIBMPV_RELATIVE))

    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return tuple(unique)


def find_libmpv() -> Path | None:
    """返回找到的 DLL 绝对路径；找不到返回 ``None``（不抛异常）。"""
    for directory in candidate_dirs():
        dll = directory / DLL_NAME
        try:
            if dll.is_file():
                return dll.resolve()
        except OSError:  # pragma: no cover - 权限/网络路径异常
            continue
    return None


def prepare_libmpv(*, required: bool = False) -> Path | None:
    """把 libmpv 目录注入进程 PATH（幂等）。

    Args:
        required: ``True`` 时找不到 DLL 会抛 :class:`FileNotFoundError`；
            启动早期只打印警告、不阻断（GUI 在缺少播放能力时仍应能打开）。

    Returns:
        找到的 DLL 路径，或 ``None``。

    Raises:
        FileNotFoundError: 仅当 ``required=True`` 且未找到 DLL。
    """
    global _prepared_dir

    dll = find_libmpv()
    if dll is None:
        message = (
            f"未找到 {DLL_NAME}；已搜索："
            + "、".join(str(path) for path in candidate_dirs())
        )
        if required:
            raise FileNotFoundError(message)
        _logger.warning("%s（播放功能将不可用）", message)
        return None

    directory = dll.parent
    if _prepared_dir == directory:
        return dll  # 幂等：不重复改 PATH、不重复加 DLL 目录

    current = os.environ.get("PATH", "")
    entries = [part for part in current.split(os.pathsep) if part]
    directory_str = str(directory)
    if os.path.normcase(directory_str) not in {os.path.normcase(part) for part in entries}:
        os.environ["PATH"] = directory_str + (os.pathsep + current if current else "")

    add_dll_directory = getattr(os, "add_dll_directory", None)
    if add_dll_directory is not None:
        try:
            _dll_handles.append(add_dll_directory(directory_str))
        except OSError:  # pragma: no cover - 极少见
            _logger.debug("add_dll_directory 失败：%s", directory_str)

    _prepared_dir = directory
    _logger.info("libmpv 目录已注入 PATH：%s（%s）", directory_str, dll.name)
    return dll


def prepared_dir() -> Path | None:
    """已注入的 libmpv 目录（未注入时为 ``None``，供诊断与测试使用）。"""
    return _prepared_dir


def reset_for_tests() -> None:
    """清空幂等标记与句柄（仅测试使用，不撤销已改的 PATH）。"""
    global _prepared_dir
    _prepared_dir = None
    _dll_handles.clear()
