"""运行期资源路径解析（源码运行 / PyInstaller ``_MEIPASS`` / exe 同目录 三种形态）。

为什么单独一层：打包后 ``__file__`` 指向 ``_MEIPASS`` 里的解包目录，源码运行时指向仓库，
两者混用会让"找 dll / 找样式表 / 找 ffmpeg"在某个形态下必然失败。所有路径解析集中在这里，
业务代码一律调本模块，禁止自己拼 ``__file__``。

三种形态：
1. **源码运行**：``app_root()`` = 仓库根（含 ``app/``、``pyproject.toml``）
2. **onedir 打包**：``app_root()`` = exe 所在目录（``sys._MEIPASS`` 与之相同）
3. **onefile 打包**（本项目不用，但保持兼容）：``app_root()`` = ``sys._MEIPASS``

ffmpeg / ffprobe：优先 exe/仓库旁的 ``bin\\``（随包携带），回退系统 PATH，
再回退裸命令名（让系统自己找，失败时报可读错误）。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

#: 随包携带的外部二进制目录名（libmpv 在 lib\mpv，ffmpeg 在 bin\）
BIN_DIR_NAME: str = "bin"
LIBMPV_DIR_PARTS: tuple[str, ...] = ("lib", "mpv")

#: 应用图标在 ``app_root`` 下的相对层级。spec 里 ``add_tree(app/resources/icons,
#: "app/resources/icons")`` 把它原样打进包内，因此两种形态用同一条相对路径。
APP_ICON_PARTS: tuple[str, ...] = ("app", "resources", "icons", "app.ico")

FFMPEG_NAME: str = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
FFPROBE_NAME: str = "ffprobe.exe" if os.name == "nt" else "ffprobe"


def is_frozen() -> bool:
    """是否运行在 PyInstaller 产物里。"""
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path | None:
    """``sys._MEIPASS``（打包时的数据根）；源码运行返回 ``None``。"""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if meipass else None


def executable_dir() -> Path:
    """exe 所在目录；源码运行时是 Python 解释器目录（不可用于找资源）。"""
    return Path(sys.executable).resolve().parent


def source_root() -> Path:
    """源码仓库根（``app/bootstrap/resources.py`` → 上两级）。"""
    return Path(__file__).resolve().parents[2]


def app_root() -> Path:
    """程序根目录（三种形态统一入口）。"""
    if is_frozen():
        meipass = bundle_dir()
        if meipass is not None:
            return meipass
        return executable_dir()
    return source_root()


def resource_path(*parts: str) -> Path:
    """返回数据资源路径（样式表、图标等）。

    打包时数据在 ``_MEIPASS`` 下；源码时在仓库里。两种形态都用同一套相对层级。
    """
    return app_root().joinpath(*parts)


def bin_dir() -> Path:
    """外部二进制目录（ffmpeg/ffprobe 随包放在这里）。

    冻结态下探测两个候选：``exe目录\\bin``（部分打包布局）与
    ``exe目录\\_internal\\bin``（PyInstaller 6 onedir 的实际位置）。
    必须带 ``_internal`` 这一级：PyInstaller 6 onedir 把运行文件全放进 ``_internal\\``，
    ``exe目录\\bin`` 并不存在，只认前者会让 ``_resolve_tool`` 退化成依赖系统 PATH 上的 ffmpeg。
    两个候选都没有 ffmpeg 时返回 ``exe目录\\bin``（保持旧行为，继续走 PATH 兜底，不抛异常）。
    """
    if is_frozen():
        base = executable_dir()
        primary = base / BIN_DIR_NAME
        internal = base / "_internal" / BIN_DIR_NAME
        for candidate in (primary, internal):
            try:
                if (candidate / FFMPEG_NAME).is_file():
                    return candidate
            except OSError:
                continue
        return primary
    return source_root() / BIN_DIR_NAME


def libmpv_dir() -> Path:
    """libmpv 目录（``lib\\mpv``）。"""
    return app_root().joinpath(*LIBMPV_DIR_PARTS)


def app_icon_path() -> str:
    """应用图标（``app/resources/icons/app.ico``）的绝对路径；找不到返回空串。

    两种形态（见模块 docstring 的形态表）：

    - **源码态**：``项目根/app/resources/icons/app.ico``（``app_root()`` == 仓库根）
    - **冻结态**：``exe目录/_internal/app/resources/icons/app.ico``
      （PyInstaller 6 onedir 的 ``sys._MEIPASS`` 就是 ``_internal``，
      spec 把 ``app/resources/icons`` 打到同相对层级下）

    额外兜底一次 ``exe目录/_internal``：``_MEIPASS`` 在某些启动方式下可能缺席，
    这时 ``app_root()`` 会退成 ``exe目录``，多探一层能让 onedir 布局照样命中。

    约定：**永不抛异常**。图标只是外观，缺了也必须能启动——``OSError`` 一律吞掉
    返回空串，调用方据此跳过 ``setWindowIcon``。
    """
    try:
        candidate = resource_path(*APP_ICON_PARTS)
        if candidate.is_file():
            return str(candidate)
        if is_frozen():
            fallback = executable_dir().joinpath("_internal", *APP_ICON_PARTS)
            if fallback.is_file():
                return str(fallback)
    except OSError:
        # 路径不可读（权限/单文件残余/盘符离线）不是启动失败的正当理由
        pass
    return ""


def _resolve_tool(name: str, bundled_name: str) -> str:
    """先找随包 ``bin\\``，再找 PATH，最后回退裸命令名。"""
    bundled = bin_dir() / bundled_name
    try:
        if bundled.is_file():
            return str(bundled)
    except OSError:
        pass
    found = shutil.which(bundled_name) or shutil.which(name)
    if found:
        return found
    return name


def ffmpeg_path() -> str:
    """ffmpeg 可执行文件路径（随包优先，其次 PATH，最后裸名）。"""
    return _resolve_tool("ffmpeg", FFMPEG_NAME)


def ffprobe_path() -> str:
    """ffprobe 可执行文件路径。"""
    return _resolve_tool("ffprobe", FFPROBE_NAME)


def describe() -> dict[str, str]:
    """诊断用：把三种形态的关键路径打出来（打包版排障用）。"""
    return {
        "frozen": str(is_frozen()),
        "app_root": str(app_root()),
        "meipass": str(bundle_dir() or ""),
        "executable_dir": str(executable_dir()),
        "bin_dir": str(bin_dir()),
        "libmpv_dir": str(libmpv_dir()),
        "ffmpeg": ffmpeg_path(),
        "ffprobe": ffprobe_path(),
    }
