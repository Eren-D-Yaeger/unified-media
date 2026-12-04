"""播放引擎契约（服务层视角，纯 Python，零 Qt 依赖）。

两件事：
1. 复用旧项目 ``LocalSpeedPlayer/core/playback_engine.py`` 的 ``PlaybackEngine`` ABC
   与 ``PlaybackState`` 枚举（原样迁到 ``app.adapters.localspeedplayer.playback_engine``）；
2. 额外定义 :class:`PlayerEngine` **结构化协议**——服务层只依赖播放器用到的那一小部分能力，
   因此测试里可以写几十行的 ``FakeEngine``，而不用实现 ABC 的 30 多个方法。

这样"内核可替换"这个旧项目的核心契约在新工程里继续成立：
``MpvPlaybackEngine`` 走真 libmpv，``FakeEngine`` 走内存状态机，``PlayerService`` 两者通吃。
"""

from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

from app.adapters.localspeedplayer.playback_engine import PlaybackEngine as AdapterPlaybackEngine
from app.adapters.localspeedplayer.playback_engine import PlaybackState

logger = logging.getLogger("unifiedmedia.player.engine")

__all__ = [
    "AdapterPlaybackEngine",
    "PlaybackState",
    "PlayerEngine",
    "MpvPlaybackEngine",
]


@runtime_checkable
class PlayerEngine(Protocol):
    """``PlayerService`` 需要引擎提供的最小能力集合。"""

    def initialize(self, wid: int | None = None) -> None: ...

    def shutdown(self) -> None: ...

    def load(self, path: str) -> None: ...

    def play(self) -> None: ...

    def pause(self) -> None: ...

    def toggle_pause(self) -> None: ...

    def stop(self) -> None: ...

    def seek_absolute(self, seconds: float) -> None: ...

    def seek_relative(self, delta: float) -> None: ...

    def set_speed(self, speed: float) -> None: ...

    def get_speed(self) -> float: ...

    def set_volume(self, volume: int) -> None: ...

    def get_volume(self) -> int: ...

    def set_mute(self, muted: bool) -> None: ...

    def get_mute(self) -> bool: ...

    def get_position(self) -> float: ...

    def get_duration(self) -> float: ...

    def get_state(self) -> PlaybackState: ...

    def is_paused(self) -> bool: ...

    def is_eof_reached(self) -> bool: ...

    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None: ...

    def get_subtitle_tracks(self) -> list[dict[str, Any]]: ...

    def set_subtitle_track(self, track_id: str | int | None) -> None: ...

    def get_subtitle_delay(self) -> float: ...

    def set_subtitle_delay(self, seconds: float) -> None: ...

    def get_subtitle_scale(self) -> float: ...

    def set_subtitle_scale(self, scale: float) -> None: ...

    def reload_subtitles(self) -> bool:
        """让播放器**原地重读**当前外挂字幕文件（边译边挂用）。

        返回 ``True`` = 播放器确认已重读；``False`` = 失败/不支持
        （调用方应退化成"重新 add_subtitle"或忽略，**不得**抛异常打断播放）。
        """
        ...


class MpvPlaybackEngine:
    """真 libmpv 引擎适配器（薄包装，逻辑全在迁移来的 ``LibMpvAdapter`` 里）。

    包装而不是继承，目的：
    - 让服务层只看见 :class:`PlayerEngine` 协议；
    - 把"libmpv 缺失 / 初始化失败"翻译成服务层能理解的中文错误；
    - 任何时刻都能用一个 Fake 顶替，不影响 ``PlayerService`` 的其余逻辑。
    """

    def __init__(self, *, hwdec: str = "auto-safe", pitch_correction: bool = True) -> None:
        # [迁移] 延迟导入：确保 prepare_libmpv() 已先执行（见 app/bootstrap/libmpv_env.py）
        from app.adapters.localspeedplayer.libmpv_adapter import LibMpvAdapter

        self._adapter = LibMpvAdapter(hwdec=hwdec, pitch_correction=pitch_correction)
        self._initialized = False

    # ---- 生命周期 -------------------------------------------------------
    def initialize(self, wid: int | None = None) -> None:
        self._adapter.initialize(wid)
        self._initialized = True

    def shutdown(self) -> None:
        self._adapter.shutdown()
        self._initialized = False

    @property
    def raw(self) -> object:
        """底层 ``LibMpvAdapter``（overlay、截图等高级能力从这里取）。"""
        return self._adapter

    @property
    def available(self) -> bool:
        return bool(getattr(self._adapter, "available", False))

    @property
    def backend_name(self) -> str:
        return str(getattr(self._adapter, "backend_name", "libmpv"))

    # ---- 全部转发 -------------------------------------------------------
    def load(self, path: str) -> None:
        self._adapter.load(path)

    def play(self) -> None:
        self._adapter.play()

    def pause(self) -> None:
        self._adapter.pause()

    def toggle_pause(self) -> None:
        self._adapter.toggle_pause()

    def stop(self) -> None:
        self._adapter.stop()

    def seek_absolute(self, seconds: float) -> None:
        self._adapter.seek_absolute(seconds)

    def seek_relative(self, delta: float) -> None:
        self._adapter.seek_relative(delta)

    def set_speed(self, speed: float) -> None:
        self._adapter.set_speed(speed)

    def get_speed(self) -> float:
        return float(self._adapter.get_speed())

    def set_volume(self, volume: int) -> None:
        self._adapter.set_volume(volume)

    def get_volume(self) -> int:
        return int(self._adapter.get_volume())

    def set_mute(self, muted: bool) -> None:
        self._adapter.set_mute(muted)

    def get_mute(self) -> bool:
        return bool(self._adapter.get_mute())

    def get_position(self) -> float:
        return float(self._adapter.get_position())

    def get_duration(self) -> float:
        return float(self._adapter.get_duration())

    def get_state(self) -> PlaybackState:
        return self._adapter.get_state()

    def is_paused(self) -> bool:
        return bool(self._adapter.is_paused())

    def is_eof_reached(self) -> bool:
        return bool(self._adapter.is_eof_reached())

    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None:
        self._adapter.add_subtitle(path, select=select, title=title, lang=lang)

    def get_subtitle_tracks(self) -> list[dict[str, Any]]:
        return list(self._adapter.get_subtitle_tracks())

    def set_subtitle_track(self, track_id: str | int | None) -> None:
        self._adapter.set_subtitle_track(track_id)

    def get_subtitle_delay(self) -> float:
        return float(self._adapter.get_subtitle_delay())

    def set_subtitle_delay(self, seconds: float) -> None:
        self._adapter.set_subtitle_delay(seconds)

    def get_subtitle_scale(self) -> float:
        return float(self._adapter.get_subtitle_scale())

    def set_subtitle_scale(self, scale: float) -> None:
        self._adapter.set_subtitle_scale(scale)

    def reload_subtitles(self) -> bool:
        """转调底层 ``LibMpvAdapter.reload_subtitles()``（执行 mpv ``sub-reload``）。

        边译边挂的实现基础：字幕文件被"限频写 SRT"覆盖后，用这个接口让 mpv
        **原地重读**，避免 `add_subtitle` 造成字幕轨堆积与播放位置跳动
        （前置实验见 1.3.0 E1/E2：sub-reload 可原地刷新、16ms 零停滞）。

        底层没有该方法（旧适配器 / Fake）时返回 ``False``，绝不抛异常。
        """
        reloader = getattr(self._adapter, "reload_subtitles", None)
        if not callable(reloader):
            return False
        try:
            return bool(reloader())
        except Exception as exc:  # noqa: BLE001 - 刷新失败不得打断播放
            logger.debug("reload_subtitles 失败: %s", exc)
            return False

    # ---- 高级能力（可选）-----------------------------------------------
    def overlay_space(self) -> tuple[int, int]:
        """ASS overlay 坐标空间，**固定 1280×720**（不是 osd_dimensions）。"""
        return tuple(self._adapter.overlay_space())  # type: ignore[return-value]

    def set_overlay(self, payload: str | None, overlay_id: int = 1) -> None:
        """写/清 ASS overlay（payload 为 None 时清除）。"""
        if payload is None:
            self._adapter.clear_overlay(overlay_id)
        else:
            self._adapter.set_overlay_payload(overlay_id, payload)

    def clear_overlay(self, overlay_id: int = 1) -> None:
        self._adapter.clear_overlay(overlay_id)

    def capture_frame(self, path: str) -> bool:
        return bool(self._adapter.capture_frame(path))
