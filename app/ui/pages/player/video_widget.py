"""视频渲染面（把 QWidget 的 winId 交给 mpv）。

真正的实现是旧项目原样迁来的 ``VideoSurface``（``app/adapters/localspeedplayer/video_surface.py``）：
它强制 Qt 创建原生窗口、提供稳定的 ``winId()``，并在没有画面时画一层提示。

**为什么必须复用而不是新写**：mpv 通过 ``wid`` 把自己的渲染子窗口挂到这个句柄上，
一旦这个 QWidget 被重建或重父，mpv 的子窗口就会失效（黑屏）。
所以本控件在整个进程里**只创建一次**，页面切换只切可见性（见 workbench 的 focus 模式）。
"""

from __future__ import annotations

from PySide6.QtWidgets import QWidget

from app.adapters.localspeedplayer.video_surface import VideoSurface

__all__ = ["VideoWidget", "VideoSurface"]


class VideoWidget(VideoSurface):
    """播放页的视频面（VideoSurface + 一点播放页所需的状态显示）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("VideoWidget")
        self.set_placeholder("尚未打开视频")
        self.set_hint("V2 已接入 libmpv：支持播放/暂停、快进、倍速、字幕与全屏")

    # ---- 语义化包装（页面代码不用记住旧方法名）--------------------------
    def window_handle(self) -> int:
        """交给 mpv ``wid`` 的原生窗口句柄。"""
        return int(self.win_id())

    def show_video_ready(self, ready: bool) -> None:
        self.set_video_ready(ready)

    def show_message(self, text: str, hint: str = "") -> None:
        self.set_placeholder(text)
        if hint:
            self.set_hint(hint)
