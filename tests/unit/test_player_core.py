"""V2 单元测试：播放服务状态机 / 历史断点 / 播放列表（零 Qt，FakeEngine 驱动）。

为什么要 FakeEngine：真实 libmpv 不能在 CI 里反复实例化（且 K11 有收尾噪声）。
``PlayerService`` 只依赖 ``PlayerEngine`` 协议，所以用内存状态机就能把
"续播、EOF 只通知一次、节流落盘、错误上报、stop 语义"全部覆盖。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.localspeedplayer.playback_engine import PlaybackState
from app.services.events.event_bus import EventBus
from app.services.player.history_service import (
    MIN_RESUME_SECONDS,
    HistoryService,
    is_near_end,
    should_store_resume,
)
from app.services.player.player_service import (
    TOPIC_PLAYER_EOF,
    TOPIC_PLAYER_OPENED,
    PlayerService,
)
from app.services.player.playlist_service import (
    MODE_REPEAT_ONE,
    MODE_SEQUENTIAL,
    MODE_SHUFFLE,
    PlaylistService,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# FakeEngine：内存里的播放内核
# ---------------------------------------------------------------------------
class FakeEngine:
    """实现 ``PlayerEngine`` 协议的内存引擎（秒级时间推进由测试控制）。"""

    def __init__(self) -> None:
        self.initialized = False
        self.wid: int | None = None
        self.path: str = ""
        self.position = 0.0
        self.duration = 0.0
        self.paused = False
        self.speed = 1.0
        self.volume = 100
        self.muted = False
        self.stopped = True
        self.shutdown_called = False
        self.subtitles: list[str] = []
        self.subtitle_tracks: list[dict] = []
        self.delay = 0.0
        self.scale = 1.0
        self.calls: list[tuple[str, tuple]] = []

    # ---- 生命周期 ----
    def initialize(self, wid: int | None = None) -> None:
        self.initialized = True
        self.wid = wid

    def shutdown(self) -> None:
        self.shutdown_called = True
        self.initialized = False

    def load(self, path: str) -> None:
        self.calls.append(("load", (path,)))
        self.path = path
        self.position = 0.0
        self.duration = 5.0
        self.paused = False
        self.stopped = False

    # ---- 传输 ----
    def play(self) -> None:
        self.calls.append(("play", ()))
        self.paused = False
        self.stopped = False

    def pause(self) -> None:
        self.paused = True

    def toggle_pause(self) -> None:
        self.paused = not self.paused

    def stop(self) -> None:
        self.stopped = True
        self.paused = False
        self.position = 0.0

    def seek_absolute(self, seconds: float) -> None:
        self.calls.append(("seek_absolute", (seconds,)))
        self.position = max(0.0, min(seconds, self.duration or seconds))

    def seek_relative(self, delta: float) -> None:
        self.calls.append(("seek_relative", (delta,)))
        self.seek_absolute(self.position + delta)

    # ---- 属性 ----
    def set_speed(self, speed: float) -> None:
        self.speed = float(speed)

    def get_speed(self) -> float:
        return self.speed

    def set_volume(self, volume: float) -> None:
        self.volume = int(volume)

    def get_volume(self) -> int:
        return self.volume

    def set_mute(self, muted: bool) -> None:
        self.muted = bool(muted)

    def get_mute(self) -> bool:
        return self.muted

    def get_position(self) -> float:
        return self.position

    def get_duration(self) -> float:
        return self.duration

    def is_paused(self) -> bool:
        return self.paused

    def is_eof_reached(self) -> bool:
        return bool(self.duration) and self.position >= self.duration

    def get_state(self) -> PlaybackState:
        if self.stopped or not self.path:
            return PlaybackState.IDLE
        if self.is_eof_reached():
            return PlaybackState.ENDED
        return PlaybackState.PAUSED if self.paused else PlaybackState.PLAYING

    # ---- 字幕 ----
    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None:
        self.subtitles.append(path)
        self.subtitle_tracks.append(
            {"type": "sub", "id": len(self.subtitle_tracks) + 1, "title": title,
             "lang": lang, "external": True, "filename": path, "codec": "subrip", "selected": select}
        )

    def get_subtitle_tracks(self) -> list[dict]:
        return list(self.subtitle_tracks)

    def set_subtitle_track(self, track_id) -> None:
        for track in self.subtitle_tracks:
            track["selected"] = str(track["id"]) == str(track_id)

    def get_subtitle_delay(self) -> float:
        return self.delay

    def set_subtitle_delay(self, seconds: float) -> None:
        self.delay = float(seconds)

    def get_subtitle_scale(self) -> float:
        return self.scale

    def set_subtitle_scale(self, scale: float) -> None:
        self.scale = float(scale)

    # ---- 测试辅助 ----
    def advance(self, seconds: float) -> None:
        """把播放位置推进指定秒数（模拟时间流逝）。"""
        self.position = min(self.duration, self.position + seconds)


@pytest.fixture()
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture()
def history(tmp_path: Path) -> HistoryService:
    return HistoryService(tmp_path / "history" / "play_history.json")


@pytest.fixture()
def service(engine: FakeEngine, history: HistoryService) -> PlayerService:
    svc = PlayerService(engine=engine, history=history, event_bus=EventBus())
    svc.initialize(None)
    return svc


@pytest.fixture()
def video(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    return path


# ---------------------------------------------------------------------------
# 播放状态机
# ---------------------------------------------------------------------------
def test_initialize_passes_wid_and_defaults(engine: FakeEngine) -> None:
    service = PlayerService(engine=engine, event_bus=EventBus())
    service.initialize(12345)

    assert engine.initialized is True
    assert engine.wid == 12345
    assert service.subtitles is not None


def test_open_missing_file_reports_error(service: PlayerService, tmp_path: Path) -> None:
    errors: list[object] = []
    service.on_error = errors.append

    assert service.open(tmp_path / "nope.mp4") is False
    assert errors, "打开不存在的文件必须上报错误"
    assert "不存在" in errors[0].summary


def test_open_plays_and_publishes(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    bus_events: list[tuple[str, object]] = []
    assert service.bus is not None
    service.bus.subscribe("*", lambda topic, payload: bus_events.append((topic, payload)))

    assert service.open(video) is True
    assert engine.path == str(video)
    assert engine.paused is False
    assert any(topic == TOPIC_PLAYER_OPENED for topic, _ in bus_events)


def test_toggle_pause_and_state_snapshot(service: PlayerService) -> None:
    assert service.snapshot().state == "PLAYING" or service.snapshot().state == "IDLE"
    service.play()
    service.toggle_pause()
    assert service.paused is True
    assert service.snapshot().paused is True
    service.toggle_pause()
    assert service.paused is False


def test_stop_returns_to_idle(service: PlayerService) -> None:
    service.play()
    service.seek(2.0)
    service.stop()

    assert service.state is PlaybackState.IDLE
    assert service.position == 0.0


def test_seek_is_clamped_to_duration(service: PlayerService, engine: FakeEngine) -> None:
    engine.duration = 5.0
    service.play()

    service.seek(-3.0)
    assert engine.position == 0.0

    service.seek(99.0)
    assert engine.position == 5.0


def test_step_relative_seek(service: PlayerService, engine: FakeEngine) -> None:
    engine.duration = 30.0
    service.play()
    service.seek(10.0)

    service.step_forward(5.0)
    assert engine.position == 15.0
    service.step_backward(5.0)
    assert engine.position == 10.0


def test_speed_clamped_and_applied(service: PlayerService, engine: FakeEngine) -> None:
    assert service.set_speed(99.0) <= 6.0
    assert engine.speed <= 6.0
    assert service.set_speed(0.01) >= 0.25
    assert engine.speed >= 0.25

    service.set_speed(1.5)
    assert service.speed == pytest.approx(1.5)


def test_volume_clamped_and_step(service: PlayerService, engine: FakeEngine) -> None:
    assert service.set_volume(999) == 100
    assert engine.volume == 100
    assert service.set_volume(-5) == 0
    assert service.step_volume(5) == 5


def test_mute_toggle(service: PlayerService) -> None:
    assert service.toggle_mute() is True
    assert service.muted is True
    assert service.toggle_mute() is False


# ---------------------------------------------------------------------------
# 断点续播
# ---------------------------------------------------------------------------
def test_resume_seek_waits_for_real_playback_start(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    service.history.record_played(video, 20.0, 120.0)  # 先埋一个断点
    service.open(video)
    assert engine.position == 0.0, "刚打开时不该立刻跳转"

    engine.duration = 120.0      # FakeEngine 默认 5s，续播点 20s 需要更长时长
    engine.advance(0.3)          # 真正开始播（pos<1s）
    service.tick()
    assert engine.position == pytest.approx(20.0), "开播后应跳到断点"
    assert any(call[0] == "seek_absolute" for call in engine.calls)


def test_resume_skipped_when_near_end(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    service.history.record_played(video, 118.0, 120.0)  # 距结尾 <10s → 不记断点
    service.open(video)
    engine.advance(0.3)
    service.tick()

    assert engine.position == pytest.approx(0.3), "看完过的文件应从头播"


def test_progress_saved_on_threshold(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    service.open(video)
    engine.duration = 100.0
    engine.advance(30.0)
    service.tick()

    entry = service.history.entry(video)
    assert entry is not None
    assert entry.position == pytest.approx(30.0)


def test_stop_saves_progress(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    service.open(video)
    engine.duration = 100.0
    engine.advance(40.0)
    service.stop()

    entry = service.history.entry(video)
    assert entry is not None and entry.position == pytest.approx(40.0)


# ---------------------------------------------------------------------------
# EOF
# ---------------------------------------------------------------------------
def test_eof_notified_once(service: PlayerService, engine: FakeEngine, video: Path) -> None:
    events: list[tuple[str, object]] = []
    eof_calls: list[int] = []
    assert service.bus is not None
    service.bus.subscribe(TOPIC_PLAYER_EOF, lambda topic, payload: events.append((topic, payload)))
    service.on_eof = lambda: eof_calls.append(1)

    service.open(video)
    engine.duration = 5.0
    engine.advance(5.0)
    service.tick()
    service.tick()
    service.tick()

    assert len(eof_calls) == 1, f"EOF 只应通知一次，实际 {len(eof_calls)}"
    assert len(events) == 1


def test_shutdown_clears_overlay_before_engine_shutdown(engine: FakeEngine) -> None:
    """退出顺序：先撤 overlay → 再 shutdown 引擎（旧项目硬约束）。"""
    order: list[str] = []

    class OrderedEngine(FakeEngine):
        def clear_overlay(self, overlay_id: int = 1) -> None:  # type: ignore[override]
            order.append("clear_overlay")

        def shutdown(self) -> None:
            order.append("shutdown")

    engine = OrderedEngine()
    service = PlayerService(engine=engine, event_bus=EventBus())
    service.initialize(None)
    service.shutdown()

    assert order == ["clear_overlay", "shutdown"]


# ---------------------------------------------------------------------------
# 历史 / 断点阈值
# ---------------------------------------------------------------------------
def test_resume_thresholds() -> None:
    assert should_store_resume(4.9, 100.0) is False, "<5s 不记"
    assert should_store_resume(5.0, 100.0) is True
    assert should_store_resume(95.0, 100.0) is False, "距结尾 <10s 视为看完"
    assert is_near_end(95.0, 100.0) is True
    assert is_near_end(50.0, 0.0) is False, "duration 未知时不算看完"


def test_history_roundtrip_and_corrupt_file(tmp_path: Path, video: Path) -> None:
    path = tmp_path / "h.json"
    service = HistoryService(path)
    service.record_played(video, 30.0, 100.0)
    service.save()

    reloaded = HistoryService(path).load()
    assert reloaded.get_resume(video) == pytest.approx(30.0)

    path.write_text("{ 坏掉的 JSON", encoding="utf-8")
    broken = HistoryService(path).load()
    assert broken.count() == 0, "损坏 JSON 必须回落到空而不是抛异常"


def test_history_dedupes_and_limits_recent(tmp_path: Path, video: Path) -> None:
    service = HistoryService(tmp_path / "h.json")
    for _ in range(3):
        service.record_played(video, 10.0, 100.0)

    assert service.recent_files().count(str(video)) == 1
    assert service.entry(video).play_count == 3

    for index in range(30):
        other = tmp_path / f"v{index}.mp4"
        other.write_bytes(b"x")
        service.record_played(other, 10.0, 100.0)
    assert len(service.recent_files()) == 20


def test_history_remember_position_off(tmp_path: Path, video: Path) -> None:
    service = HistoryService(tmp_path / "h.json", remember_position=False)
    service.record_played(video, 30.0, 100.0)

    assert service.get_resume(video) is None
    assert service.entry(video).position == 0.0


def test_history_prune_missing(tmp_path: Path) -> None:
    existing = tmp_path / "keep.mp4"
    existing.write_bytes(b"x")
    gone = tmp_path / "gone.mp4"
    service = HistoryService(tmp_path / "h.json")
    service.record_played(existing, 10.0, 100.0)
    service.record_played(gone, 10.0, 100.0)

    assert service.prune_missing() == 1
    assert service.entry(gone) is None
    assert service.entry(existing) is not None


def test_history_clear_resume_and_all(tmp_path: Path, video: Path) -> None:
    service = HistoryService(tmp_path / "h.json")
    service.record_played(video, 30.0, 100.0)

    service.clear_resume(video)
    assert service.get_resume(video) is None

    service.record_played(video, 30.0, 100.0)
    service.clear_all()
    assert service.count() == 0
    assert service.recent_files() == []


# ---------------------------------------------------------------------------
# 播放列表
# ---------------------------------------------------------------------------
@pytest.fixture()
def playlist(tmp_path: Path) -> PlaylistService:
    return PlaylistService(tmp_path / "playlist.json")


def _media(tmp_path: Path, count: int) -> list[Path]:
    files: list[Path] = []
    for index in range(count):
        path = tmp_path / f"m{index}.mp4"
        path.write_bytes(b"x")
        files.append(path)
    return files


def test_playlist_add_dedupe_and_current(playlist: PlaylistService, tmp_path: Path) -> None:
    files = _media(tmp_path, 3)
    added = playlist.add_paths(files)
    assert added == 3
    assert len(playlist) == 3

    again = playlist.add_paths(files)
    assert again == 0, "重复加入应被去重"
    assert playlist.current == str(files[0])


def test_playlist_rejects_non_media(playlist: PlaylistService, tmp_path: Path) -> None:
    text = tmp_path / "note.txt"
    text.write_text("hello", encoding="utf-8")

    assert playlist.add_paths([text]) == 0
    assert len(playlist) == 0


def test_playlist_move_and_remove_keeps_current(playlist: PlaylistService, tmp_path: Path) -> None:
    files = _media(tmp_path, 3)
    playlist.add_paths(files)
    playlist.select(2)

    playlist.move_up(2)
    assert playlist.items()[1] == str(files[2])
    assert playlist.current == str(files[2]), "移动后当前项身份不能变"

    playlist.remove(0)
    assert playlist.current == str(files[2]), "删除前面的项后当前项不能跳变"


def test_playlist_modes(playlist: PlaylistService, tmp_path: Path) -> None:
    files = _media(tmp_path, 3)
    playlist.add_paths(files)

    playlist.set_mode(MODE_REPEAT_ONE)
    assert playlist.next_path() == playlist.current

    playlist.set_mode(MODE_SEQUENTIAL)
    first = playlist.current
    assert playlist.next_path() != first

    playlist.set_mode(MODE_SHUFFLE)
    seen = set()
    for _ in range(3):
        seen.add(playlist.next_path())
    assert len(seen) >= 2, "随机模式在本轮内不应一直重复同一首"

    assert playlist.cycle_mode() in (MODE_SEQUENTIAL, MODE_REPEAT_ONE, MODE_SHUFFLE)


def test_playlist_persistence(playlist: PlaylistService, tmp_path: Path) -> None:
    files = _media(tmp_path, 3)
    playlist.add_paths(files)
    playlist.select(1)
    playlist.set_mode(MODE_SHUFFLE)
    path = playlist.save()

    assert path is not None and path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["mode"] == MODE_SHUFFLE
    assert payload["index"] == 1

    restored = PlaylistService(playlist.state_file).load()
    assert restored.items() == [str(p) for p in files]
    assert restored.index == 1
    assert restored.mode == MODE_SHUFFLE


def test_playlist_load_drops_missing_files(playlist: PlaylistService, tmp_path: Path) -> None:
    files = _media(tmp_path, 2)
    playlist.add_paths(files)
    playlist.save()
    files[0].unlink()

    restored = PlaylistService(playlist.state_file).load()
    assert restored.items() == [str(files[1])], "载入时应剔除失效文件"


def test_playlist_load_corrupt_file(tmp_path: Path) -> None:
    state = tmp_path / "playlist.json"
    state.write_text("{ nope", encoding="utf-8")

    restored = PlaylistService(state).load()
    assert len(restored) == 0
