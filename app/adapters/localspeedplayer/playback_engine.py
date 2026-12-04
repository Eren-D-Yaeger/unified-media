# 迁移来源：LocalSpeedPlayer/src/local_speed_player/core/playback_engine.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""播放引擎抽象接口。

上层 PlayerController 只依赖本接口，不依赖 mpv 细节。
这样更换播放内核（mpv / 其他）时不需要改动 UI。
"""
from __future__ import annotations

import enum
from abc import ABC, abstractmethod


class PlaybackState(enum.Enum):
    """播放状态。"""

    IDLE = "idle"          # 无文件
    LOADING = "loading"    # 正在打开文件
    PAUSED = "paused"
    PLAYING = "playing"
    ENDED = "ended"        # 播放到结尾
    ERROR = "error"


class PlaybackEngine(ABC):
    """播放引擎抽象基类。"""

    # --- 生命周期 ---
    @abstractmethod
    def initialize(self, wid: int | None = None) -> None:
        """初始化内核，wid 为要嵌入的窗口句柄。"""

    @abstractmethod
    def shutdown(self) -> None:
        """释放内核资源。"""

    @property
    @abstractmethod
    def available(self) -> bool:
        """内核是否可用。"""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """内核名称与版本，例如 mpv/x.y.z。"""

    # --- 媒体加载与播放控制 ---
    @abstractmethod
    def load(self, path: str) -> None: ...

    @abstractmethod
    def play(self) -> None: ...

    @abstractmethod
    def pause(self) -> None: ...

    @abstractmethod
    def toggle_pause(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def seek_absolute(self, seconds: float) -> None: ...

    @abstractmethod
    def seek_relative(self, offset_seconds: float) -> None: ...

    # --- 状态读取 ---
    @abstractmethod
    def get_position(self) -> float | None: ...

    @abstractmethod
    def get_duration(self) -> float | None: ...

    @abstractmethod
    def is_paused(self) -> bool: ...

    @abstractmethod
    def is_eof_reached(self) -> bool: ...

    @abstractmethod
    def get_state(self) -> PlaybackState: ...

    # --- 倍速 ---
    @abstractmethod
    def set_speed(self, speed: float) -> float:
        """设置倍速，返回内核实际生效的倍速。"""

    @abstractmethod
    def get_speed(self) -> float: ...

    @abstractmethod
    def set_pitch_correction(self, enabled: bool) -> None: ...

    @abstractmethod
    def get_pitch_correction(self) -> bool: ...

    # --- 音量 ---
    @abstractmethod
    def set_volume(self, volume: float) -> None: ...

    @abstractmethod
    def get_volume(self) -> float: ...

    @abstractmethod
    def set_mute(self, muted: bool) -> None: ...

    @abstractmethod
    def get_mute(self) -> bool: ...

    # --- 字幕 ---
    @abstractmethod
    def add_subtitle(
        self, path: str, select: bool = True, title: str | None = None, lang: str | None = None
    ) -> bool: ...

    @abstractmethod
    def set_subtitle_visibility(self, visible: bool) -> None: ...

    @abstractmethod
    def get_subtitle_tracks(self) -> list[dict]: ...

    @abstractmethod
    def set_subtitle_track(self, track_id: str | int | None) -> None: ...

    @abstractmethod
    def get_current_subtitle_track(self): ...

    @abstractmethod
    def get_subtitle_delay(self) -> float: ...

    @abstractmethod
    def set_subtitle_delay(self, seconds: float) -> float: ...

    @abstractmethod
    def get_subtitle_scale(self) -> float: ...

    @abstractmethod
    def set_subtitle_scale(self, scale: float) -> float: ...

    @abstractmethod
    def get_current_subtitle_text(self) -> str: ...

    # --- 硬件解码 ---
    @abstractmethod
    def set_hwdec(self, mode: str) -> None: ...

    @abstractmethod
    def get_hwdec(self) -> str: ...

    @abstractmethod
    def get_video_params(self) -> dict: ...

    @abstractmethod
    def get_last_error(self) -> str | None: ...
