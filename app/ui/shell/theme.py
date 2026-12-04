"""主题管理：加载 QSS、切换明暗、广播变更。

约束：本模块属于 UI 层，可以用 Qt；服务层不得 import 它。

QSS 文件位于 ``app/resources/styles/{dark,light}.qss``。切换时直接把样式表
重新设到 QApplication 上——Qt 会立即重新 polish 所有控件，不需要重启。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QObject, Signal

THEME_DARK: str = "dark"
THEME_LIGHT: str = "light"
THEME_CHOICES: tuple[str, ...] = (THEME_DARK, THEME_LIGHT)

STYLES_DIR: Path = Path(__file__).resolve().parents[2] / "resources" / "styles"


class ThemeManager(QObject):
    """管理当前主题并在切换时发出 ``theme_changed``。"""

    theme_changed = Signal(str)

    def __init__(self, app: "object | None" = None, theme: str = THEME_DARK, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._logger = logging.getLogger("unifiedmedia.ui.theme")
        self._app = app
        self._theme = theme if theme in THEME_CHOICES else THEME_DARK

    # ---- 查询 -----------------------------------------------------------
    @property
    def current(self) -> str:
        return self._theme

    @staticmethod
    def is_valid(theme: str) -> bool:
        return theme in THEME_CHOICES

    @staticmethod
    def stylesheet_path(theme: str) -> Path:
        return STYLES_DIR / f"{theme}.qss"

    def load_stylesheet(self, theme: str | None = None) -> str:
        """读取 QSS 文本；文件缺失返回空串并记警告（不抛异常，保证能启动）。"""
        name = theme or self._theme
        path = self.stylesheet_path(name)
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            self._logger.warning("主题样式表缺失：%s（界面将使用 Qt 默认样式）", path)
            return ""

    # ---- 应用 -----------------------------------------------------------
    def attach(self, app: "object") -> None:
        """绑定 QApplication（便于先建管理器、后建应用）。"""
        self._app = app

    def apply(self, theme: str | None = None) -> str:
        """应用主题，返回实际生效的主题名。"""
        name = theme or self._theme
        if not self.is_valid(name):
            self._logger.warning("未知主题 %r，回落到 %s", name, THEME_DARK)
            name = THEME_DARK
        changed = name != self._theme
        self._theme = name

        stylesheet = self.load_stylesheet(name)
        if self._app is not None:
            self._app.setStyleSheet(stylesheet)  # type: ignore[attr-defined]
            self._app.setProperty("theme", name)  # type: ignore[attr-defined]

        if changed:
            self.theme_changed.emit(name)
        return name

    def toggle(self) -> str:
        """在明暗之间切换并立即生效。"""
        return self.apply(THEME_LIGHT if self._theme == THEME_DARK else THEME_DARK)
