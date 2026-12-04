# 迁移来源：LocalSpeedPlayer/src/local_speed_player/ui/video_surface.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""视频显示区域。

关键点：mpv 需要通过窗口句柄(winId)把画面渲染进这个 QWidget。
这里强制其成为原生窗口并提供稳定的 winId。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from .logging_util import get_logger

logger = get_logger("video_surface")


class VideoSurface(QWidget):
    """承载 mpv 渲染画面的容器控件。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # 必须是原生窗口，mpv 才能在它内部创建渲染子窗口
        self.setAttribute(Qt.WA_NativeWindow, True)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAutoFillBackground(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self._placeholder = "把视频文件拖到这里，或点击\u201c打开文件\u201d"
        self._hint = ""
        self._video_ready = False

    # ------------------------------------------------------------------ 句柄
    def win_id(self) -> int:
        """返回原生窗口句柄（Windows 下为 HWND）。"""
        return int(self.winId())

    # ------------------------------------------------------------------ 覆盖提示
    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.update()

    def set_hint(self, text: str) -> None:
        self._hint = text
        self.update()

    def set_video_ready(self, ready: bool) -> None:
        if self._video_ready != ready:
            self._video_ready = ready
            self.update()

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0))

        if self._video_ready and not self._hint:
            painter.end()
            return

        painter.setPen(QColor(150, 150, 155))
        font = QFont()
        font.setPointSize(13)
        painter.setFont(font)
        text = self._hint or self._placeholder
        painter.drawText(self.rect(), Qt.AlignCenter | Qt.TextWordWrap, text)
        painter.end()
