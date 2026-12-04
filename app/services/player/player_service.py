"""播放器服务（纯 Python，零 Qt 依赖）。

这是"播放中心"的大脑，界面只是它的遥控器：

- **不认识 Qt**：进度靠 UI 定时调 :meth:`PlayerService.tick`，事件用回调 + ``EventBus``；
- **不认识 libmpv**：只依赖 :class:`PlayerEngine` 协议，测试用 ``FakeEngine`` 驱动状态机；
- **状态机沿用旧项目**：``open→加载→等待真正开播(pos<1s)才续播``、EOF 只通知一次、
  每 5 秒节流写断点、接近结尾清除断点、销毁前先撤 ASS overlay。

事件主题（供 V5 媒体库与状态栏订阅）：
``player.opened`` / ``player.position`` / ``player.duration`` /
``player.paused`` / ``player.eof`` / ``player.state`` / ``player.error``
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.adapters.localspeedplayer.speed import SPEED_MAX, SPEED_MIN, clamp_speed
from app.models.errors import ErrorReport
from app.services.events.event_bus import EventBus
from app.services.player.history_service import HistoryService
from app.services.player.playback_engine import MpvPlaybackEngine, PlaybackState, PlayerEngine
from app.services.player.playlist_service import PlaylistService
from app.services.player.subtitle_service import SubtitleService

# ---- 事件主题 --------------------------------------------------------------
TOPIC_PLAYER_OPENED: str = "player.opened"
TOPIC_PLAYER_POSITION: str = "player.position"
TOPIC_PLAYER_DURATION: str = "player.duration"
TOPIC_PLAYER_PAUSED: str = "player.paused"
TOPIC_PLAYER_EOF: str = "player.eof"
TOPIC_PLAYER_STATE: str = "player.state"
TOPIC_PLAYER_ERROR: str = "player.error"

#: 断点续播落盘节流（旧项目同样是 5 s）
RESUME_SAVE_INTERVAL: float = 5.0
#: 等"真的开始播"的判定阈值（pos < 1.0 才跳转，避免跳转被 mpv 丢弃）
RESUME_SEEK_GUARD: float = 1.0
#: 音量/倍速步进
VOLUME_STEP: int = 5
SPEED_STEP: float = 0.25


@dataclass(frozen=True)
class PlaybackSnapshot:
    """某一时刻的播放状态快照（不可变，便于 UI/测试比较）。"""

    path: str = ""
    state: str = "IDLE"
    position: float = 0.0
    duration: float = 0.0
    paused: bool = False
    eof: bool = False
    speed: float = 1.0
    volume: int = 100
    muted: bool = False

    @property
    def idle(self) -> bool:
        return self.state in ("IDLE", "ENDED") and not self.path

    @property
    def progress_percent(self) -> float:
        if self.duration <= 0:
            return 0.0
        return max(0.0, min(100.0, self.position / self.duration * 100.0))


class PlayerService:
    """播放控制服务。

    Args:
        engine: 播放引擎；``None`` 时首次 :meth:`initialize` 才创建真 libmpv 引擎
            （避免在测试/无显示环境下加载 DLL）。
        history: 历史/断点服务。
        playlist: 播放列表服务（可选）。
        event_bus: 事件总线（可选）。
        settings: 设置服务（可选，读 ``volume`` / ``speed_percent`` / ``remember_position``）。
    """

    def __init__(
        self,
        engine: PlayerEngine | None = None,
        *,
        history: HistoryService | None = None,
        playlist: PlaylistService | None = None,
        event_bus: EventBus | None = None,
        settings: Any = None,
    ) -> None:
        self._logger = logging.getLogger("unifiedmedia.player.service")
        self._engine: PlayerEngine | None = engine
        self._owns_engine = engine is None
        self.history = history
        self.playlist = playlist
        self.bus = event_bus
        self.settings = settings

        self._path: str = ""
        self._pending_resume: float | None = None
        self._eof_notified = False
        self._last_resume_save = 0.0
        self._last_state: str = PlaybackState.IDLE.name
        self._last_paused: bool = False
        self._last_duration: float = 0.0
        self._last_position: float = 0.0
        self.subtitles: SubtitleService | None = None

        # 回调（UI 层桥接成 Qt 信号；服务层不认识 Qt）
        self.on_opened: Callable[[str], None] | None = None
        self.on_state_changed: Callable[[PlaybackSnapshot], None] | None = None
        self.on_position: Callable[[float, float], None] | None = None
        self.on_eof: Callable[[], None] | None = None
        self.on_error: Callable[[ErrorReport], None] | None = None

    # ---- 生命周期 -------------------------------------------------------
    @property
    def engine(self) -> PlayerEngine | None:
        return self._engine

    def set_engine(self, engine: PlayerEngine) -> None:
        """注入/替换引擎（测试与"切换渲染后端"用）。"""
        self._engine = engine
        self._owns_engine = False
        self.subtitles = None

    def initialize(self, wid: int | None = None) -> None:
        """初始化引擎（真 libmpv 时才需要 ``wid``；``None`` 表示无窗口）。"""
        if self._engine is None:
            self._engine = MpvPlaybackEngine()
        try:
            self._engine.initialize(wid)
        except Exception as exc:  # noqa: BLE001 - 引擎初始化失败要给出可读错误
            self._report_error(
                f"播放内核初始化失败：{exc}",
                details=str(exc),
                source="player.initialize",
            )
            raise
        self.subtitles = SubtitleService(lambda: self._engine)
        self._apply_initial_settings()

    def _apply_initial_settings(self) -> None:
        if self._engine is None or self.settings is None:
            return
        try:
            volume = int(self.settings.get("volume", 100) or 100)
            speed_percent = int(self.settings.get("speed_percent", 100) or 100)
        except (TypeError, ValueError):
            return
        try:
            self._engine.set_volume(max(0, min(100, volume)))
            self._engine.set_speed(clamp_speed(speed_percent / 100.0))
        except Exception:  # noqa: BLE001 - 设置失败不该阻断播放
            self._logger.debug("应用初始音量/倍速失败", exc_info=True)

    # ---- 打开 / 关闭 ----------------------------------------------------
    def open(self, path: str | Path, *, autoplay: bool = True, resume: bool = True) -> bool:
        """打开文件并开始播放。文件不存在时返回 ``False`` 并报可读错误。"""
        if self._engine is None:
            self._report_error("播放内核尚未初始化", source="player.open")
            return False

        target = Path(path)
        if not target.is_file():
            self._report_error(
                f"文件不存在或不可读：{target}",
                details=str(target),
                source="player.open",
            )
            return False

        # 切文件前把上一个文件的进度落盘
        self._save_progress(force=True)

        self._path = str(target)
        self._eof_notified = False
        self._pending_resume = None

        try:
            self._engine.load(self._path)
            if autoplay:
                self._engine.play()
        except Exception as exc:  # noqa: BLE001
            self._report_error(f"无法打开：{target.name}", details=str(exc), source="player.open")
            return False

        if resume and self.history is not None:
            resume_seconds = self.history.get_resume(self._path)
            if resume_seconds is not None:
                self._pending_resume = resume_seconds
                self._logger.info("发现断点 %.1fs：%s", resume_seconds, target.name)

        if self.history is not None:
            self.history.record_played(self._path, 0.0, 0.0)

        if self.subtitles is not None:
            # 字幕失败不影响播放
            try:
                self.subtitles.attach(Path(self._path))
            except Exception:  # noqa: BLE001
                self._logger.exception("自动加载字幕失败")

        self._publish(TOPIC_PLAYER_OPENED, {"path": self._path})
        if self.on_opened is not None:
            self._safe_call(self.on_opened, self._path)
        self._emit_state(force=True)
        return True

    def shutdown(self) -> None:
        """退出顺序（照抄旧项目，见 KNOWN_ISSUES K11）：

        1. 先落盘进度；
        2. **销毁 mpv 之前先撤掉 ASS overlay**（否则内核仍在渲染 ass-events 会原生崩溃）；
        3. 最后 ``engine.shutdown()``。
        """
        self._save_progress(force=True)
        if self.history is not None:
            try:
                self.history.save()
            except OSError:
                self._logger.exception("保存播放历史失败")
        self._clear_overlay()
        if self._engine is not None:
            try:
                self._engine.shutdown()
            except Exception:  # noqa: BLE001 - 收尾阶段不再抛出
                self._logger.exception("关闭播放内核失败")
            self._engine = None

    def _clear_overlay(self) -> None:
        engine = self._engine
        clear = getattr(engine, "clear_overlay", None)
        if callable(clear):
            try:
                clear()
            except Exception:  # noqa: BLE001
                self._logger.debug("撤销 overlay 失败", exc_info=True)

    # ---- 传输控制 -------------------------------------------------------
    def play(self) -> None:
        self._call_engine("play")
        self._emit_state(force=True)

    def pause(self) -> None:
        self._call_engine("pause")
        self._emit_state(force=True)

    def toggle_pause(self) -> None:
        self._call_engine("toggle_pause")
        self._emit_state(force=True)

    def stop(self) -> None:
        self._save_progress(force=True)
        self._call_engine("stop")
        self._pending_resume = None
        self._eof_notified = False
        self._emit_state(force=True)

    def seek(self, seconds: float) -> None:
        """绝对跳转（秒），自动夹到 [0, duration]。"""
        duration = self.duration
        target = max(0.0, float(seconds))
        if duration > 0:
            target = min(target, duration)
        self._call_engine("seek_absolute", target)

    def seek_relative(self, delta: float) -> None:
        self._call_engine("seek_relative", float(delta))

    def step_forward(self, seconds: float = 5.0) -> None:
        self.seek_relative(abs(seconds))

    def step_backward(self, seconds: float = 5.0) -> None:
        self.seek_relative(-abs(seconds))

    # ---- 速度 / 音量 ----------------------------------------------------
    def set_speed(self, speed: float) -> float:
        value = clamp_speed(float(speed))
        self._call_engine("set_speed", value)
        if self.settings is not None:
            try:
                self.settings.set("speed_percent", int(round(value * 100)))
            except Exception:  # noqa: BLE001
                pass
        self._emit_state(force=True)
        return value

    def step_speed(self, direction: int) -> float:
        """``direction=+1`` 加速、"−1" 减速（步长 0.25x）。"""
        current = self.speed
        step = SPEED_STEP if direction > 0 else -SPEED_STEP
        return self.set_speed(max(SPEED_MIN, min(SPEED_MAX, current + step)))

    def set_volume(self, volume: int) -> int:
        value = max(0, min(100, int(volume)))
        self._call_engine("set_volume", value)
        if self.settings is not None:
            try:
                self.settings.set("volume", value)
            except Exception:  # noqa: BLE001
                pass
        self._emit_state(force=True)
        return value

    def step_volume(self, delta: int) -> int:
        return self.set_volume(self.volume + int(delta))

    def set_mute(self, muted: bool) -> bool:
        self._call_engine("set_mute", bool(muted))
        self._emit_state(force=True)
        return bool(muted)

    def toggle_mute(self) -> bool:
        return self.set_mute(not self.muted)

    # ---- 状态查询 -------------------------------------------------------
    def _get(self, method: str, default: Any) -> Any:
        if self._engine is None:
            return default
        getter = getattr(self._engine, method, None)
        if not callable(getter):
            return default
        try:
            return getter()
        except Exception:  # noqa: BLE001 - 查询失败按未知处理
            return default

    @property
    def path(self) -> str:
        return self._path

    @property
    def position(self) -> float:
        return float(self._get("get_position", 0.0) or 0.0)

    @property
    def duration(self) -> float:
        return float(self._get("get_duration", 0.0) or 0.0)

    @property
    def speed(self) -> float:
        return float(self._get("get_speed", 1.0) or 1.0)

    @property
    def volume(self) -> int:
        return int(self._get("get_volume", 100) or 0)

    @property
    def muted(self) -> bool:
        return bool(self._get("get_mute", False))

    @property
    def paused(self) -> bool:
        return bool(self._get("is_paused", False))

    @property
    def eof(self) -> bool:
        return bool(self._get("is_eof_reached", False))

    @property
    def state(self) -> PlaybackState:
        state = self._get("get_state", PlaybackState.IDLE)
        return state if isinstance(state, PlaybackState) else PlaybackState.IDLE

    def snapshot(self) -> PlaybackSnapshot:
        return PlaybackSnapshot(
            path=self._path,
            state=self.state.name,
            position=self.position,
            duration=self.duration,
            paused=self.paused,
            eof=self.eof,
            speed=self.speed,
            volume=self.volume,
            muted=self.muted,
        )

    # ---- 轮询（由 UI 定时驱动）-------------------------------------------
    def tick(self) -> PlaybackSnapshot:
        """推进一次状态机：处理续播、EOF、节流落盘、事件分发。

        返回最新快照。UI 侧建议 200 ms 调用一次；测试可直接循环调用。
        """
        position = self.position
        duration = self.duration
        snapshot = self.snapshot()

        # 1) 断点续播：等真正开播（pos < 1s）再跳，避免跳转被内核丢弃
        if self._pending_resume is not None and 0 < position < RESUME_SEEK_GUARD:
            target = self._pending_resume
            self._pending_resume = None
            self._logger.info("续播跳转到 %.1fs", target)
            self.seek(target)
            position = target
            snapshot = self.snapshot()

        # 2) 位置/时长事件（变化才发，避免刷屏）
        if abs(position - self._last_position) >= 0.05:
            self._last_position = position
            self._publish(TOPIC_PLAYER_POSITION, {"position": position, "duration": duration})
            if self.on_position is not None:
                self._safe_call(self.on_position, position, duration)
        if duration > 0 and abs(duration - self._last_duration) > 0.01:
            self._last_duration = duration
            self._publish(TOPIC_PLAYER_DURATION, {"duration": duration})

        # 3) EOF：只通知一次
        if snapshot.eof and not self._eof_notified:
            self._eof_notified = True
            self._save_progress(force=True)
            self._publish(TOPIC_PLAYER_EOF, {"path": self._path})
            if self.on_eof is not None:
                self._safe_call(self.on_eof)
        elif not snapshot.eof:
            self._eof_notified = False

        # 4) 暂停/状态变化
        self._emit_state()

        # 5) 节流落盘
        self._save_progress()
        return snapshot

    # ---- 内部 -----------------------------------------------------------
    def _call_engine(self, method: str, *args: Any) -> Any:
        if self._engine is None:
            self._report_error("播放内核尚未初始化", source=f"player.{method}")
            return None
        func = getattr(self._engine, method, None)
        if not callable(func):
            self._logger.debug("引擎不支持 %s", method)
            return None
        try:
            return func(*args)
        except Exception as exc:  # noqa: BLE001
            self._report_error(f"播放操作失败：{method}", details=str(exc), source=f"player.{method}")
            return None

    def _save_progress(self, force: bool = False) -> None:
        if self.history is None or not self._path:
            return
        now = time.monotonic()
        if not force and (now - self._last_resume_save) < RESUME_SAVE_INTERVAL:
            return
        self._last_resume_save = now
        try:
            self.history.update_position(self._path, self.position, self.duration)
            self.history.save()
        except OSError:
            self._logger.exception("保存播放进度失败")

    def _emit_state(self, force: bool = False) -> PlaybackSnapshot:
        snapshot = self.snapshot()
        changed = (
            force
            or snapshot.state != self._last_state
            or snapshot.paused != self._last_paused
        )
        if not changed:
            return snapshot
        self._last_state = snapshot.state
        self._last_paused = snapshot.paused
        self._publish(TOPIC_PLAYER_STATE, {"state": snapshot.state, "paused": snapshot.paused})
        self._publish(TOPIC_PLAYER_PAUSED, {"paused": snapshot.paused})
        if self.on_state_changed is not None:
            self._safe_call(self.on_state_changed, snapshot)
        return snapshot

    def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self.bus is not None:
            self.bus.publish(topic, payload)

    def _report_error(self, summary: str, *, details: str = "", source: str = "player") -> None:
        report = ErrorReport(summary=summary, details=details, source=source)
        self._logger.error("%s（%s）", summary, source)
        if self.bus is not None:
            self.bus.publish(TOPIC_PLAYER_ERROR, report)
            self.bus.publish("error.raised", report)
        if self.on_error is not None:
            self._safe_call(self.on_error, report)

    def _safe_call(self, callback: Callable[..., Any], *args: Any) -> None:
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - 回调异常不能拖垮播放
            self._logger.exception("播放回调失败：%r", callback)
