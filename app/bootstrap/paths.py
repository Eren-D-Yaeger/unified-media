"""数据目录解析 + 随包资源（模型 / AI 运行时）解析。

职责：集中提供运行期所有目录与文件路径，业务代码不得硬编码绝对路径。

两套解析，刻意分开：

1. **数据目录**（:func:`resolve_paths`）——用户数据，可写，默认
   ``%LOCALAPPDATA%\\UnifiedMedia``；
2. **随包资源**（:func:`models_dir` / :func:`ai_python`）——只读的大件，
   打包态和源码态的**形态完全不同**（见下），必须多级回退。

冻结态（PyInstaller onedir）为什么需要专门解析：``project_root()`` 在冻结态
只能落到 ``_internal``，而随包分发的模型与 AI 运行时是**放在 exe 同级**
（``dist\\models``、``dist\\.venv_ai``）的——它们不在 ``_internal`` 下，
旧实现因此永远找不到（打包版验收里 ``translate_models_root=""`` 的直接原因）。

:func:`models_dir` / :func:`ai_python` 的探测顺序（先命中先得）：

模型（``models`` 目录，含 ``tiny/base/small`` 与 ``translate\\zh_en``）:

1. 环境变量 ``UNIFIEDMEDIA_MODELS_DIR``
2. 设置项 ``ai_models_dir``（或嵌套 ``{"ai": {"models_dir": ...}}``）
3. ``<exe目录>\\models``
4. ``<exe目录>\\..\\models``
5. ``%LOCALAPPDATA%\\UnifiedMedia\\models``（以及 ``UNIFIEDMEDIA_HOME\\models``）
6. 源码态项目根 ``models\\``

AI 运行时（含 ctranslate2 / sentencepiece / faster-whisper 的解释器）:

1. 环境变量 ``UNIFIEDMEDIA_AI_PYTHON``
2. ``<exe目录>\\.venv_ai\\Scripts\\python.exe``
3. ``<exe目录>\\..\\.venv_ai\\Scripts\\python.exe``
4. ``%LOCALAPPDATA%\\UnifiedMedia\\ai_runtime\\python.exe``
5. 源码态 ``.venv_ai\\Scripts\\python.exe``

**永远不会**把当前进程（冻结态就是 ``UnifiedMedia.exe`` 自己）当成 AI 解释器
——那会把打包版当成 python 启动，弹出一个莫名其妙的 GUI 窗口。

默认布局（Windows）::

    %LOCALAPPDATA%\\UnifiedMedia\\
        config\\     配置（settings.json）
        logs\\       滚动日志（unifiedmedia.log）
        library\\    媒体库索引
        history\\    下载历史 / 播放历史 / 批次恢复
        cache\\      字幕编码缓存、缩略图、AI 分片缓存

覆盖方式（优先级从高到低）：
1. ``resolve_paths(home=...)`` 显式传入（测试用临时目录走这条）
2. 环境变量 ``UNIFIEDMEDIA_HOME``
3. ``%LOCALAPPDATA%\\UnifiedMedia``
4. ``~/.unifiedmedia``（LOCALAPPDATA 不可用的兜底）

本模块只依赖标准库，且不缓存全局单例——测试可安全地反复解析不同目录。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

APP_DIR_NAME: str = "UnifiedMedia"

#: 覆盖数据根目录的环境变量名。
ENV_HOME: str = "UNIFIEDMEDIA_HOME"

#: 数据根下的固定子目录名（顺序即创建顺序）。
SUBDIR_NAMES: tuple[str, ...] = ("config", "logs", "library", "history", "cache")

SETTINGS_FILE_NAME: str = "settings.json"
LOG_FILE_NAME: str = "unifiedmedia.log"


def default_home() -> Path:
    """返回默认数据根目录（不含环境变量覆盖时）。"""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / APP_DIR_NAME
    return Path.home() / f".{APP_DIR_NAME.lower()}"


@dataclass(frozen=True)
class AppPaths:
    """一组已解析的数据目录/文件路径。

    不可变对象：所有派生路径由 ``home`` 计算得出，避免出现"改了 home 但子路径没更新"的错位。
    """

    home: Path

    # ---- 派生目录 -------------------------------------------------------
    @property
    def config_dir(self) -> Path:
        return self.home / "config"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def library_dir(self) -> Path:
        return self.home / "library"

    @property
    def history_dir(self) -> Path:
        return self.home / "history"

    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def subs_cache_dir(self) -> Path:
        """字幕编码转换缓存目录（非 UTF-8 字幕转写成 UTF-8 后存放于此）。"""
        return self.cache_dir / "subs"

    # ---- 派生文件 -------------------------------------------------------
    @property
    def settings_file(self) -> Path:
        return self.config_dir / SETTINGS_FILE_NAME

    @property
    def log_file(self) -> Path:
        return self.logs_dir / LOG_FILE_NAME

    @property
    def library_index_file(self) -> Path:
        return self.library_dir / "library.json"

    @property
    def download_history_file(self) -> Path:
        return self.history_dir / "downloads.json"

    # ---- 行为 -----------------------------------------------------------
    def directories(self) -> tuple[Path, ...]:
        """返回需要存在的全部目录（创建顺序稳定，便于日志与测试断言）。"""
        return (
            self.home,
            self.config_dir,
            self.logs_dir,
            self.library_dir,
            self.history_dir,
            self.cache_dir,
        )

    def ensure(self) -> "AppPaths":
        """创建所有目录（幂等）并返回自身，方便链式使用。"""
        for directory in self.directories():
            directory.mkdir(parents=True, exist_ok=True)
        return self

    def as_summary(self) -> dict[str, str]:
        """调试用摘要（不含敏感信息）。"""
        return {
            "home": str(self.home),
            "config": str(self.config_dir),
            "logs": str(self.logs_dir),
            "library": str(self.library_dir),
            "history": str(self.history_dir),
            "cache": str(self.cache_dir),
        }


def resolve_paths(home: str | Path | None = None) -> AppPaths:
    """解析数据目录。

    Args:
        home: 显式指定的数据根目录；为 ``None`` 时依次回退到
            ``UNIFIEDMEDIA_HOME`` 与 ``default_home()``。

    Returns:
        AppPaths：已 ``expanduser()``/``resolve()`` 的绝对路径集合（不创建目录）。
    """
    if home is not None:
        candidate = Path(home)
    elif os.environ.get(ENV_HOME):
        candidate = Path(os.environ[ENV_HOME])
    else:
        candidate = default_home()
    return AppPaths(home=candidate.expanduser().resolve())


def resolve_paths_ensured(home: str | Path | None = None) -> AppPaths:
    """同 :func:`resolve_paths`，但保证目录已存在。"""
    return resolve_paths(home).ensure()


# ---------------------------------------------------------------------------
# 随包资源：模型目录 / AI 运行时（打包态与源码态形态不同，必须多级回退）
# ---------------------------------------------------------------------------
#: 覆盖模型根目录的环境变量（优先于设置项与自动探测）。
ENV_MODELS_DIR: str = "UNIFIEDMEDIA_MODELS_DIR"

#: 覆盖 AI 解释器的环境变量。
ENV_AI_PYTHON: str = "UNIFIEDMEDIA_AI_PYTHON"

#: 设置服务里保存模型根目录的键（兼容扁平键与 ``{"ai": {"models_dir": …}}``）。
SETTINGS_KEY_MODELS_DIR: str = "ai_models_dir"
SETTINGS_KEY_AI_PYTHON: str = "ai_python"


def is_frozen() -> bool:
    """当前进程是不是 PyInstaller 冻结产物。"""
    return bool(getattr(sys, "frozen", False))


def source_project_root() -> Path:
    """源码态工程根（``app/bootstrap/paths.py`` → 上两级）。

    **无论是否冻结都返回源码树位置**：冻结态下它只用于"万一源码树在旁边"
    的最后一级回退，不会作为主路径。
    """
    return Path(__file__).resolve().parents[2]


def install_root() -> Path:
    """安装根目录：冻结态是 exe 所在目录，源码态是工程根。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return source_project_root()


def worker_root() -> Path:
    """AI 子进程的 ``PYTHONPATH`` 根（必须能 import 到 ``app`` 包）。

    冻结态：``_MEIPASS``（onedir 即 ``_internal``），打包时会把 ``app`` 的
    Python 源码一并复制进去，因此 ``python -m app.services.player.ai_worker``
    在外部解释器里可用；源码态：工程根。
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return install_root() / "_internal"
    return source_project_root()


@dataclass(frozen=True)
class PathResolution:
    """一次资源解析的完整结果（含**全部**候选，便于给出可操作提示）。

    Attributes:
        kind: ``"models"`` / ``"ai_python"``（用于日志与人话说明）。
        path: 命中的绝对路径；全都没命中时为 ``None``（**不伪造**）。
        source: 命中的那一条规则的说明（如 ``"exe目录/models"``）。
        candidates: 按探测顺序去重后的 ``(说明, 绝对路径)`` 列表。
        hint: 未命中时的可操作提示（告诉用户把东西放到哪）。
    """

    kind: str
    path: Path | None
    source: str
    candidates: tuple[tuple[str, Path], ...] = ()
    hint: str = ""

    @property
    def found(self) -> bool:
        return self.path is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": str(self.path) if self.path else "",
            "source": self.source,
            "found": self.found,
            "candidates": [{"rule": rule, "path": str(path)} for rule, path in self.candidates],
            "hint": self.hint,
        }

    def describe(self) -> str:
        """一行人话（日志 / 状态栏直接用）。"""
        if self.found:
            return f"{self.kind}={self.path}（命中规则：{self.source}）"
        return f"{self.kind}=未找到；{self.hint}"


def _resolve_first(
    kind: str,
    raw_candidates: list[tuple[str, Path | str | None]],
    *,
    pred,
    hint: str,
) -> PathResolution:
    """按顺序挑第一个满足 ``pred`` 的候选（去重、展开 ``~``、转绝对路径）。"""
    seen: set[str] = set()
    ordered: list[tuple[str, Path]] = []
    for rule, value in raw_candidates:
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        candidate = Path(os.path.expandvars(text)).expanduser()
        try:
            candidate = candidate.resolve()
        except OSError:  # pragma: no cover - 极端路径（无权限/长度）不阻断探测
            candidate = candidate.absolute()
        key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        ordered.append((rule, candidate))

    for rule, candidate in ordered:
        try:
            if pred(candidate):
                return PathResolution(kind, candidate, rule, tuple(ordered), "")
        except OSError:  # pragma: no cover - 探测本身不该改变结果
            continue
    return PathResolution(kind, None, "", tuple(ordered), hint)


def _settings_models_dir(settings: Any) -> str:
    """从设置对象/字典里取模型根目录（兼容扁平键与嵌套 ``ai`` 段）。"""
    if settings is None:
        return ""
    value: Any = None
    if isinstance(settings, Mapping):
        value = settings.get(SETTINGS_KEY_MODELS_DIR)
        if not value:
            nested = settings.get("ai")
            if isinstance(nested, Mapping):
                value = nested.get("models_dir")
    else:
        getter = getattr(settings, "get", None)
        if callable(getter):
            value = getter(SETTINGS_KEY_MODELS_DIR, "")
            if not value:
                nested = getter("ai", None)
                if isinstance(nested, Mapping):
                    value = nested.get("models_dir")
    return str(value or "").strip()


def models_dir(settings: Any = None, *, install: str | Path | None = None) -> PathResolution:
    """解析模型根目录（**不创建、不下载**，只回答"在哪"）。

    Args:
        settings: 设置对象（``SettingsService``）或字典；用来读 ``ai_models_dir``。
        install: 覆盖安装根（测试用；默认 :func:`install_root`）。
    """
    root = Path(install).resolve() if install is not None else install_root()
    raw: list[tuple[str, Path | str | None]] = [
        ("env:UNIFIEDMEDIA_MODELS_DIR", os.environ.get(ENV_MODELS_DIR)),
        ("settings:ai_models_dir", _settings_models_dir(settings)),
        ("exe目录/models", root / "models"),
        ("exe目录/../models", root.parent / "models"),
        ("%LOCALAPPDATA%/UnifiedMedia/models", default_home() / "models"),
        ("UNIFIEDMEDIA_HOME/models", os.environ.get(ENV_HOME) and Path(os.environ[ENV_HOME]) / "models"),
        ("源码树根/models", source_project_root() / "models"),
    ]
    hint = (
        f"把模型目录放到 {root / 'models'}（faster-whisper 的 tiny/base/small 子目录 + "
        f"translate\\zh_en 语言包），或把 {ENV_MODELS_DIR} 指向已有的 models 目录"
    )
    return _resolve_first("models", raw, pred=lambda p: p.is_dir(), hint=hint)


def ai_python(settings: Any = None, *, install: str | Path | None = None) -> PathResolution:
    """解析 AI 解释器（含 ctranslate2 / sentencepiece / faster-whisper）。

    绝不返回当前进程自身：冻结态 ``sys.executable`` 是 ``UnifiedMedia.exe``，
    把它当解释器会启动第二个 GUI 进程（旧实现的真实缺陷）。
    """
    root = Path(install).resolve() if install is not None else install_root()
    own = Path(sys.executable).resolve()
    override = ""
    if settings is not None:
        if isinstance(settings, Mapping):
            override = str(settings.get(SETTINGS_KEY_AI_PYTHON) or "").strip()
        else:
            getter = getattr(settings, "get", None)
            if callable(getter):
                override = str(getter(SETTINGS_KEY_AI_PYTHON, "") or "").strip()

    raw: list[tuple[str, Path | str | None]] = [
        ("env:UNIFIEDMEDIA_AI_PYTHON", os.environ.get(ENV_AI_PYTHON)),
        ("settings:ai_python", override),
        ("exe目录/.venv_ai/Scripts/python.exe", root / ".venv_ai" / "Scripts" / "python.exe"),
        ("exe目录/../.venv_ai/Scripts/python.exe", root.parent / ".venv_ai" / "Scripts" / "python.exe"),
        ("%LOCALAPPDATA%/UnifiedMedia/ai_runtime/python.exe", default_home() / "ai_runtime" / "python.exe"),
        ("源码态 .venv_ai/Scripts/python.exe", source_project_root() / ".venv_ai" / "Scripts" / "python.exe"),
    ]
    hint = (
        f"把 AI 运行时放到 {root / '.venv_ai' / 'Scripts' / 'python.exe'}"
        f"（含 ctranslate2 / sentencepiece / faster-whisper），"
        f"或把 {ENV_AI_PYTHON} 指向该解释器"
    )
    return _resolve_first(
        "ai_python",
        raw,
        pred=lambda p: p.is_file() and os.path.normcase(str(p)) != os.path.normcase(str(own)),
        hint=hint,
    )
