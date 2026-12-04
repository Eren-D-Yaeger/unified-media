"""UnifiedMedia —— 统一媒体工作站。

本包整合两个旧项目的能力：
- LocalSpeedPlayer（Python + PySide6 + python-mpv）：本地视频播放、字幕、AI 字幕
- youtube-batch-downloader（Python + tkinter + yt-dlp）：五类批量下载

包内分层约定（强制）：
- ``app.services``：业务服务层，**零 Qt 依赖**（禁止 import PySide6）
- ``app.adapters``：从旧项目迁移的适配层，允许桥接 Qt 信号
- ``app.ui``：Qt 界面层，禁止写业务逻辑（不做 subprocess、不拼 yt-dlp 参数）
- ``app.bootstrap``：启动、路径、日志、异常钩子
"""

from __future__ import annotations

__all__ = ["APP_DISPLAY_NAME", "APP_ID", "__version__"]

APP_DISPLAY_NAME: str = "UnifiedMedia"
APP_ID: str = "UnifiedMedia"
__version__: str = "1.6.0"
