"""应用上下文：把路径、设置、事件总线打包，注入到 UI 与适配层。

为什么需要：V2–V6 会不断新增服务（播放器、下载器、媒体库），
若每个页面都靠构造参数层层传递，MainWindow 会变成参数垃圾场。
用一个不可变的上下文对象承载"进程级单例"，页面按需取用。

注意：``AppContext`` 属于 bootstrap，**不 import Qt**，因此可以安全地在
服务层测试里构造。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app import APP_DISPLAY_NAME, __version__
from app.bootstrap.paths import AppPaths, resolve_paths_ensured
from app.services.events.event_bus import EventBus
from app.services.settings.settings_service import SettingsService


@dataclass
class AppContext:
    """进程级单例容器。"""

    paths: AppPaths
    settings: SettingsService
    event_bus: EventBus = field(default_factory=EventBus)

    @property
    def display_name(self) -> str:
        return APP_DISPLAY_NAME

    @property
    def version(self) -> str:
        return __version__

    @property
    def log_path(self) -> Path:
        return self.paths.log_file


def create_context(home: str | Path | None = None) -> AppContext:
    """构造上下文：解析目录、创建目录、载入设置。

    Args:
        home: 数据根目录（测试传 ``tmp_path``）；``None`` 时走环境变量/默认位置。
    """
    paths = resolve_paths_ensured(home)
    settings = SettingsService(settings_file=paths.settings_file)
    settings.load()
    return AppContext(paths=paths, settings=settings, event_bus=EventBus())
