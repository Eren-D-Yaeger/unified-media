"""播放器「真全屏」GUI 测试（offscreen + 真实 libmpv 子进程两层）。

要解决的三个真实风险（只看"没报错"抓不到）：

1. **假全屏**：只把主窗口放大、侧边栏/下载区还在 → 视频区占比远低于 90%；
2. **黑屏**：把视频控件 reparent（mpv ``wid`` 变了）→ 画面消失；
3. **打断播放**：全屏切换里顺手 ``open()``/``set_speed()``/重建引擎 → 进度/倍速/
   音量/字幕/播放列表被重置。

因此用例分两层：
- 进程内 offscreen：``FakeEngine`` 驱动真实 ``PlayerService`` + 真实 ``MainWindow``，
  验证窗口状态、可见性、几何占比、布局还原、双击、自动隐藏、5 次循环；
- 子进程 + 真实 libmpv：ffmpeg 生成 5s 视频，真解码播放，验证切换全屏不打断播放。
  放子进程的原因同 ``tests/integration/test_player_real_playback.py``（K11：python-mpv
  的事件线程在 pytest 进程内 terminate 可能打印 Windows fatal exception）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from app.adapters.localspeedplayer.playback_engine import PlaybackState
from app.services.player.history_service import HistoryService
from app.services.player.player_service import PlayerService
from app.services.player.playlist_service import PlaylistService
from app.ui.pages.player.fullscreen import (
    OVERLAY_HIDE_MS,
    available_area_ratio,
    screen_for_window,
)
from app.ui.shell.main_window import MainWindow
from app.ui.widgets.toast import Toast

pytestmark = [pytest.mark.gui]

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIP_SECONDS = 5
SETTLE_MS = 150
#: 最小可判定面积比（需求：视频区 ≥ 屏幕可用面积的 90%）
MIN_AREA_RATIO = 0.90
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42unifiedmedia"


# ---------------------------------------------------------------------------
# 假引擎（不加载 DLL，但走真实 PlayerService 状态机）
# ---------------------------------------------------------------------------
class FakeEngine:
    """最小内存引擎：接口与单测/其它 GUI 测试一致。"""

    def __init__(self) -> None:
        self.path = ""
        self.position = 0.0
        self.duration = 0.0
        self.paused = False
        self.speed = 1.0
        self.volume = 80
        self.muted = False
        self.stopped = True
        self.wid: int | None = None
        self.shutdown_called = False
        self.subtitle_tracks: list[dict] = []
        self.delay = 0.0
        self.scale = 1.0

    def initialize(self, wid: int | None = None) -> None:
        self.wid = wid

    def shutdown(self) -> None:
        self.shutdown_called = True

    def load(self, path: str) -> None:
        self.path = path
        self.position = 0.0
        self.duration = 30.0
        self.paused = False
        self.stopped = False

    def play(self) -> None:
        self.stopped = False
        self.paused = False

    def pause(self) -> None:
        self.paused = True

    def toggle_pause(self) -> None:
        self.paused = not self.paused

    def stop(self) -> None:
        self.stopped = True
        self.position = 0.0

    def seek_absolute(self, seconds: float) -> None:
        self.position = max(0.0, min(float(seconds), self.duration or float(seconds)))

    def seek_relative(self, delta: float) -> None:
        self.seek_absolute(self.position + float(delta))

    def set_speed(self, speed: float) -> float:
        self.speed = float(speed)
        return self.speed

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

    # --- 字幕 -------------------------------------------------------
    def add_subtitle(self, path: str, *, select: bool = True, title: str = "", lang: str = "") -> bool:
        self.subtitle_tracks.append(
            {
                "type": "sub",
                "id": len(self.subtitle_tracks) + 1,
                "title": title,
                "lang": lang,
                "external": True,
                "filename": path,
                "selected": select,
            }
        )
        return True

    def get_subtitle_tracks(self) -> list[dict]:
        return list(self.subtitle_tracks)

    def set_subtitle_track(self, track_id) -> None:
        for track in self.subtitle_tracks:
            track["selected"] = track_id is not None and str(track["id"]) == str(track_id)

    def get_subtitle_delay(self) -> float:
        return self.delay

    def set_subtitle_delay(self, seconds: float) -> float:
        self.delay = float(seconds)
        return self.delay

    def get_subtitle_scale(self) -> float:
        return self.scale

    def set_subtitle_scale(self, scale: float) -> float:
        self.scale = float(scale)
        return self.scale

    def get_current_subtitle_text(self) -> str:
        return ""


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def fake_engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture()
def window(qtbot, context, fake_engine: FakeEngine, tmp_path: Path):
    """已 show 的真实主窗口，但播放引擎换成 FakeEngine（无需 DLL/显示环境）。"""
    win = MainWindow(context=context)
    qtbot.addWidget(win)
    win.show()
    qtbot.wait(SETTLE_MS)

    service = win.player_service
    service.set_engine(fake_engine)
    service.initialize(None)  # 建好 SubtitleService（字幕状态要参与断言）
    win.player_page.player = service
    win.player_page._bind_service()
    qtbot.wait(30)
    try:
        yield win
    finally:
        win.player_page._auto_hide_timer.stop()
        win.player_page._uninstall_activity_filter()
        Toast.clear_all()
        win.close()


@pytest.fixture()
def clip(tmp_path: Path) -> Path:
    """用 ffmpeg 生成 5 秒真实视频（不提交二进制，运行时合成）。"""
    if shutil.which("ffmpeg") is None:
        pytest.skip("PATH 中没有 ffmpeg，跳过需要真实视频的用例")
    path = tmp_path / "fullscreen_clip.mp4"
    completed = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={CLIP_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={CLIP_SECONDS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, f"ffmpeg 生成测试视频失败：{completed.stderr}"
    assert path.is_file() and path.stat().st_size > 1000
    return path


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _median(values: list[int]) -> float:
    return sum(values) / len(values) if values else 0.0


def _layout_state(window: MainWindow) -> dict:
    """布局快照：分栏尺寸 + 外壳/面板可见性 + 窗口几何与状态。"""
    page = window.player_page
    workbench = window.workbench_page
    assert workbench is not None
    return {
        "workbench_sizes": list(workbench.splitter.sizes()),
        "player_sizes": list(page.main_splitter.sizes()),
        "nav": window.side_nav.isVisible(),
        "top_bar": window.top_bar.isVisible(),
        "status": window.statusBar().isVisible(),
        "downloader": window.downloader_page.isVisible(),
        "page_header": page.header.isVisible(),
        "playlist": page.playlist_panel.isVisible(),
        "recent": page.recent_list.isVisible(),
        "subtitle": page.subtitle_scroll.isVisible(),
        "transport": page.transport_scroll.isVisible(),
        "geometry": (
            window.geometry().x(), window.geometry().y(),
            window.geometry().width(), window.geometry().height(),
        ),
        "margins": (
            page.layout().contentsMargins().left(),
            page.layout().contentsMargins().top(),
        ),
        "window_state": window.windowState().name,
    }


def _playback_state(window: MainWindow) -> dict:
    """播放状态快照：进度 / 倍速 / 音量 / 字幕 / 播放列表长度。"""
    service = window.player_service
    tracks = list(service.engine.get_subtitle_tracks()) if service.engine is not None else []
    return {
        "position": float(service.position),
        "duration": float(service.duration),
        "speed": float(service.speed),
        "volume": int(service.volume),
        "subtitle_tracks": len(tracks),
        "subtitle_selected": [t.get("id") for t in tracks if t.get("selected")],
        "subtitle_label": window.player_page.subtitle_label.text(),
        "playlist_length": len(service.playlist.items()) if service.playlist is not None else 0,
        "path": service.path,
        "alive": service.engine is not None,
    }


def _sizes_close(left: list[int], right: list[int], tolerance: int = 2) -> bool:
    if len(left) != len(right):
        return False
    return all(abs(a - b) <= tolerance for a, b in zip(left, right))


def _dblclick(widget) -> None:
    """发一个全新的双击事件（每次都要新对象：Qt 会把被忽略的事件复制给父控件）。"""
    event = QMouseEvent(
        QEvent.Type.MouseButtonDblClick,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, event)


def _open_fake_clip(window: MainWindow, folder: Path, position: float = 1.6) -> Path:
    """打开一个占位 mp4 并把"播放进度"推到 position 秒（FakeEngine 无真实解码）。"""
    clip = folder / "clip.mp4"
    clip.write_bytes(FAKE_MP4)
    assert window.player_page.open_path(str(clip)) is True
    engine = window.player_service.engine
    engine.position = position
    window.player_page._on_tick()
    return clip


# ---------------------------------------------------------------------------
# 1. 进入全屏：外壳隐藏 + 视频铺满
# ---------------------------------------------------------------------------
def test_enter_fullscreen_hides_chrome_and_fills_screen(window: MainWindow, qtbot) -> None:
    page = window.player_page
    screen = screen_for_window(window)
    assert screen is not None

    page.enter_fullscreen()
    qtbot.wait(SETTLE_MS)

    assert window.isFullScreen() is True, "必须真的进入系统全屏状态（不只是把窗口放大）"
    # 需求 2：全屏时这些面板一个都不能留
    assert window.side_nav.isVisible() is False, "左侧导航必须隐藏"
    assert window.top_bar.isVisible() is False, "顶部栏必须隐藏"
    assert window.statusBar().isVisible() is False, "状态栏必须隐藏"
    assert window.downloader_page.isVisible() is False, "下载区必须隐藏"
    assert page.playlist_panel.isVisible() is False, "播放列表必须隐藏"
    assert page.recent_list.isVisible() is False, "最近播放必须隐藏"
    assert page.subtitle_scroll.isVisible() is False, "字幕条必须隐藏"
    assert page.header.isVisible() is False, "播放页标题栏必须隐藏"

    # 需求 1：视频画面铺满（≥ 屏幕可用面积的 90%）
    ratio = available_area_ratio(page.video_widget, screen)
    assert ratio >= MIN_AREA_RATIO, (
        f"视频区只占屏幕可用面积的 {ratio:.1%}，未达到 {MIN_AREA_RATIO:.0%}"
        f"（video={page.video_widget.size()}, 屏幕={screen.availableGeometry()}）"
    )

    # 需求 3：控制条变成悬浮覆盖层（不是布局里的独立行）
    assert page.control_overlay.isVisible() is True, "全屏时控制条应以悬浮层出现"
    assert page.transport_scroll.parent() is page.control_overlay, "控制条必须挂在悬浮覆盖层里"


# ---------------------------------------------------------------------------
# 2. 退出全屏：布局精确还原
# ---------------------------------------------------------------------------
def test_exit_fullscreen_restores_previous_layout(window: MainWindow, qtbot, tmp_path: Path) -> None:
    page = window.player_page
    window.resize(1600, 900)
    qtbot.wait(SETTLE_MS)
    _open_fake_clip(window, tmp_path)

    before = _layout_state(window)

    page.enter_fullscreen()
    qtbot.wait(SETTLE_MS)
    page.exit_fullscreen()
    qtbot.wait(SETTLE_MS)

    after = _layout_state(window)

    assert window.isFullScreen() is False, "退出后必须回到普通窗口"
    for key in ("nav", "top_bar", "status", "downloader", "page_header", "playlist",
                "recent", "subtitle", "transport"):
        assert after[key] == before[key], f"{key} 可见性未还原：{before[key]} → {after[key]}"

    assert _sizes_close(before["workbench_sizes"], after["workbench_sizes"]), (
        f"工作台分栏尺寸未还原：{before['workbench_sizes']} → {after['workbench_sizes']}"
    )
    assert _sizes_close(before["player_sizes"], after["player_sizes"]), (
        f"播放器分栏尺寸未还原：{before['player_sizes']} → {after['player_sizes']}"
    )
    assert after["geometry"] == before["geometry"], (
        f"窗口几何未还原：{before['geometry']} → {after['geometry']}"
    )
    assert after["margins"] == before["margins"], "页面边距未还原"
    assert page.transport_scroll.parent() is page, "控制条必须回到页面布局"
    assert page.control_overlay.isVisible() is False, "退出后悬浮层必须隐藏"


# ---------------------------------------------------------------------------
# 3. 视频控件不 reparent（mpv 的 wid 不能变，否则黑屏）
# ---------------------------------------------------------------------------
def test_fullscreen_never_reparents_video_surface(window: MainWindow, qtbot) -> None:
    page = window.player_page
    handle_before = page.video_widget.window_handle()
    parent_before = page.video_widget.parentWidget()
    assert handle_before != 0
    assert parent_before is page.video_container

    for _ in range(5):
        page.enter_fullscreen()
        qtbot.wait(80)
        assert page.video_widget.window_handle() == handle_before, (
            "全屏期间视频控件 winId 变了 —— mpv 会渲染到旧句柄（黑屏）"
        )
        assert page.video_widget.parentWidget() is parent_before
        page.exit_fullscreen()
        qtbot.wait(80)

    assert page.video_widget.window_handle() == handle_before
    assert page.video_widget.parentWidget() is parent_before


# ---------------------------------------------------------------------------
# 4. 状态保持：进度 / 倍速 / 音量 / 字幕 / 播放列表
# ---------------------------------------------------------------------------
def test_playback_state_survives_fullscreen_toggle(window: MainWindow, qtbot, clip: Path) -> None:
    """真实 5s 视频 open 后播放到 position>1.0，进出全屏这五项状态必须不变。

    说明：本用例用 FakeEngine 驱动真实 ``PlayerService``（不做真实解码，进度由
    引擎属性给出）；**真实解码下的播放连续性**由文件末尾的子进程用例
    ``test_real_mpv_playback_survives_five_fullscreen_cycles`` 覆盖。
    """
    page = window.player_page
    assert page.open_path(str(clip)) is True, "5s 测试视频必须能打开"

    engine = window.player_service.engine
    engine.position = 1.6  # 相当于已播到 1.6s
    page._on_tick()

    # 五项状态先都改成非默认值，否则"被重置成默认值"也看不出来
    window.player_service.set_speed(1.5)
    window.player_service.set_volume(35)
    subtitle = clip.with_suffix(".srt")
    subtitle.write_text("1\n00:00:00,000 --> 00:00:02,000\n测试字幕\n", encoding="utf-8")
    engine.add_subtitle(str(subtitle), select=True, title="测试字幕", lang="zh")
    page._refresh_subtitle_label()
    qtbot.wait(60)

    before = _playback_state(window)
    assert before["position"] > 1.0
    assert before["speed"] == pytest.approx(1.5)
    assert before["volume"] == 35
    assert before["subtitle_tracks"] == 1
    assert before["playlist_length"] == 1

    page.enter_fullscreen()
    qtbot.wait(SETTLE_MS)
    page.exit_fullscreen()
    qtbot.wait(SETTLE_MS)

    after = _playback_state(window)
    assert after["path"] == before["path"], "全屏切换不得重新打开或切换媒体"
    assert after["alive"] is True, "mpv 引擎必须仍然存活"
    assert after["speed"] == pytest.approx(before["speed"]), "倍速被重置"
    assert after["volume"] == before["volume"], "音量被重置"
    assert after["subtitle_tracks"] == before["subtitle_tracks"], "字幕轨丢失"
    assert after["subtitle_selected"] == before["subtitle_selected"], "字幕选中轨被改"
    assert after["subtitle_label"] == before["subtitle_label"], "字幕状态文本被改"
    assert after["playlist_length"] == before["playlist_length"], "播放列表被改动"
    assert after["duration"] == before["duration"], "时长被重置（引擎被重建）"
    assert after["position"] >= before["position"] - 0.01, (
        f"进度回退：{before['position']} → {after['position']}"
    )
    assert after["position"] > 0.0, "进度被清零"


# ---------------------------------------------------------------------------
# 5. 连续 5 次进入/退出后状态仍一致
# ---------------------------------------------------------------------------
def test_five_fullscreen_cycles_keep_state_and_layout(window: MainWindow, qtbot, clip: Path) -> None:
    page = window.player_page
    assert page.open_path(str(clip)) is True
    window.player_service.engine.position = 1.2
    window.player_service.set_speed(1.25)
    window.player_service.set_volume(55)
    page._on_tick()
    qtbot.wait(60)

    screen = screen_for_window(window)
    assert screen is not None
    before_layout = _layout_state(window)
    before_playback = _playback_state(window)

    for index in range(5):
        page.enter_fullscreen()
        qtbot.wait(120)
        assert window.isFullScreen() is True, f"第 {index + 1} 次进入全屏失败"
        assert window.side_nav.isVisible() is False, f"第 {index + 1} 次导航栏未隐藏"
        assert window.downloader_page.isVisible() is False, f"第 {index + 1} 次下载区未隐藏"
        ratio = available_area_ratio(page.video_widget, screen)
        assert ratio >= MIN_AREA_RATIO, f"第 {index + 1} 次视频只有 {ratio:.1%}，未铺满"

        page.exit_fullscreen()
        qtbot.wait(160)

        after_layout = _layout_state(window)
        after_playback = _playback_state(window)
        assert window.isFullScreen() is False, f"第 {index + 1} 次退出失败"
        assert after_layout["nav"] is True, f"第 {index + 1} 次导航栏未还原"
        assert after_layout["downloader"] is True, f"第 {index + 1} 次下载区未还原"
        assert _sizes_close(before_layout["player_sizes"], after_layout["player_sizes"]), (
            f"第 {index + 1} 次播放器分栏未还原："
            f"{before_layout['player_sizes']} → {after_layout['player_sizes']}"
        )
        assert _sizes_close(before_layout["workbench_sizes"], after_layout["workbench_sizes"]), (
            f"第 {index + 1} 次工作台分栏未还原："
            f"{before_layout['workbench_sizes']} → {after_layout['workbench_sizes']}"
        )
        assert after_playback["speed"] == pytest.approx(before_playback["speed"])
        assert after_playback["volume"] == before_playback["volume"]
        assert after_playback["playlist_length"] == before_playback["playlist_length"]
        assert after_playback["position"] >= before_playback["position"]
        # 引擎仍存活：duration > 0 且没有被 shutdown
        assert window.player_service.engine is not None, f"第 {index + 1} 次后引擎丢失"
        assert window.player_service.duration > 0, f"第 {index + 1} 次后 duration 归零"
        assert window.player_service.engine.shutdown_called is False


# ---------------------------------------------------------------------------
# 6. 双击视频画面切换
# ---------------------------------------------------------------------------
def test_double_click_video_toggles_fullscreen(window: MainWindow, qtbot) -> None:
    page = window.player_page

    _dblclick(page.video_widget)
    qtbot.wait(120)
    assert window.isFullScreen() is True, "双击视频控件应进入全屏"

    _dblclick(page.video_widget)
    qtbot.wait(160)
    assert window.isFullScreen() is False, "再次双击应退出全屏（不是连切两次）"

    # 双击落在容器空白处也要有效
    _dblclick(page.video_container)
    qtbot.wait(120)
    assert window.isFullScreen() is True
    _dblclick(page.video_container)
    qtbot.wait(160)
    assert window.isFullScreen() is False


# ---------------------------------------------------------------------------
# 7. 悬浮控制条：2s 自动隐藏 + 鼠标/按键唤出
# ---------------------------------------------------------------------------
def test_overlay_controls_auto_hide_then_wake_up(window: MainWindow, qtbot) -> None:
    page = window.player_page
    page.enter_fullscreen()
    qtbot.wait(80)

    assert page.control_overlay.isVisible() is True
    assert page._auto_hide_timer.interval() == OVERLAY_HIDE_MS
    assert OVERLAY_HIDE_MS == 2000, "需求写死：鼠标静止 2s 隐藏"

    # 缩短计时器只为测试，生产间隔仍是 2000ms
    page._auto_hide_timer.setInterval(60)
    page._auto_hide_timer.start()
    qtbot.wait(300)
    assert page.control_overlay.isVisible() is False, "鼠标静止 2s 后控制条应自动隐藏"
    assert page.video_widget.cursor().shape() == Qt.CursorShape.BlankCursor, "隐藏时应藏光标"

    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(12, 12),
        QPointF(12, 12),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(page.video_widget, move)
    qtbot.wait(60)
    assert page.control_overlay.isVisible() is True, "鼠标移动应唤出控制条"
    assert page.video_widget.cursor().shape() != Qt.CursorShape.BlankCursor, "唤出后光标要恢复"

    # 任意按键也能唤出（先把计时器恢复成生产值 2s，否则刚唤出就被 60ms 计时器收走）
    page._auto_hide_timer.setInterval(60)
    page._auto_hide_timer.start()
    qtbot.wait(300)
    assert page.control_overlay.isVisible() is False
    page._auto_hide_timer.setInterval(OVERLAY_HIDE_MS)
    qtbot.keyClick(page, Qt.Key.Key_A)
    qtbot.wait(80)
    assert page.control_overlay.isVisible() is True, "按键应唤出控制条"

    page.exit_fullscreen()
    qtbot.wait(80)
    assert page.control_overlay.isVisible() is False
    assert page.video_widget.cursor().shape() != Qt.CursorShape.BlankCursor


# ---------------------------------------------------------------------------
# 8. 幂等：重复进入 / 重复退出
# ---------------------------------------------------------------------------
def test_enter_twice_then_exit_once_returns_to_normal(window: MainWindow, qtbot) -> None:
    page = window.player_page
    before = _layout_state(window)

    page.enter_fullscreen()
    qtbot.wait(100)
    page.enter_fullscreen()  # 重复进入不得覆盖快照
    qtbot.wait(100)
    assert page.is_fullscreen is True

    page.exit_fullscreen()
    qtbot.wait(160)
    assert window.isFullScreen() is False
    assert page.is_fullscreen is False

    after = _layout_state(window)
    assert after["nav"] is True and after["playlist"] is True and after["transport"] is True
    assert _sizes_close(before["player_sizes"], after["player_sizes"]), (
        f"重复进入后分栏未还原：{before['player_sizes']} → {after['player_sizes']}"
    )

    page.exit_fullscreen()  # 重复退出不应报错或再改布局
    qtbot.wait(80)
    assert window.isFullScreen() is False


# ---------------------------------------------------------------------------
# 9. "播放中心"独占视图下退出全屏：下载区必须仍然隐藏
# ---------------------------------------------------------------------------
def test_exit_fullscreen_respects_focus_mode(window: MainWindow, qtbot) -> None:
    window.navigate("player")
    qtbot.wait(SETTLE_MS)
    assert window.downloader_page.isVisible() is False, "播放中心视图下下载区本就隐藏"

    page = window.player_page
    page.enter_fullscreen()
    qtbot.wait(120)
    page.exit_fullscreen()
    qtbot.wait(160)

    assert window.downloader_page.isVisible() is False, "退出全屏不得把下载区强行显示出来"
    assert window.workbench_page is not None and window.workbench_page.mode == "player"


# ---------------------------------------------------------------------------
# 10. 真实 libmpv：5 次全屏循环不打断播放（子进程，避免污染 pytest 进程）
# ---------------------------------------------------------------------------
_FULLSCREEN_PROBE = r'''
import json, os, sys, time, pathlib
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")
sys.path.insert(0, os.getcwd())
from app.bootstrap.libmpv_env import prepare_libmpv
prepare_libmpv(required=True)

from PySide6.QtWidgets import QApplication
from app.bootstrap.context import create_context
from app.services.player.playback_engine import MpvPlaybackEngine
from app.ui.pages.player.fullscreen import available_area_ratio, screen_for_window
from app.ui.shell.main_window import MainWindow

app = QApplication([])
window = MainWindow(context=create_context(pathlib.Path(sys.argv[2]) / "appdata"))
window.show()


def pump(ms):
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


pump(400)
service = window.player_service
# 无显示环境：真实解码但不出画（vo=null），避免把 mpv 嵌入不存在的 HWND
service.set_engine(MpvPlaybackEngine())
service.initialize(None)
window.player_page.player = service
window.player_page._bind_service()

out = {"cycles": []}
out["opened"] = bool(window.player_page.open_path(sys.argv[1]))

deadline = time.monotonic() + 25
while time.monotonic() < deadline:
    pump(100)
    if service.position > 1.0:
        break

out["position_before"] = round(float(service.position), 2)
out["duration"] = round(float(service.duration), 2)
service.set_speed(1.25)
service.set_volume(45)
pump(200)
out["speed_before"] = round(float(service.speed), 2)
out["volume_before"] = int(service.volume)
out["playlist_before"] = len(service.playlist.items())

screen = screen_for_window(window)
for _index in range(5):
    window.player_page.enter_fullscreen()
    pump(300)
    entry = {
        "full_screen": bool(window.isFullScreen()),
        "ratio": round(float(available_area_ratio(window.player_page.video_widget, screen)), 4),
        "nav_hidden": not window.side_nav.isVisible(),
        "downloader_hidden": not window.downloader_page.isVisible(),
        "position": round(float(service.position), 2),
        "video_handle": int(window.player_page.video_widget.window_handle()),
    }
    window.player_page.exit_fullscreen()
    pump(300)
    entry.update({
        "back": not window.isFullScreen(),
        "restored_nav": window.side_nav.isVisible(),
        "restored_downloader": window.downloader_page.isVisible(),
        "position_after": round(float(service.position), 2),
    })
    out["cycles"].append(entry)

out["position_after"] = round(float(service.position), 2)
out["duration_after"] = round(float(service.duration), 2)
out["speed_after"] = round(float(service.speed), 2)
out["volume_after"] = int(service.volume)
out["playlist_after"] = len(service.playlist.items())
out["engine_alive"] = service.engine is not None
out["path_same"] = service.path == sys.argv[1]
out["handle_before"] = out["cycles"][0]["video_handle"]
out["handle_stable"] = len({c["video_handle"] for c in out["cycles"]}) == 1
service.shutdown()
print("RESULT=" + json.dumps(out))
sys.stdout.flush()
'''


@pytest.mark.slow
def test_real_mpv_playback_survives_five_fullscreen_cycles(clip: Path, tmp_path: Path) -> None:
    """真实 libmpv + 真实 5s 视频：5 次进入/退出全屏，播放不中断、引擎不死。"""
    completed = subprocess.run(
        [sys.executable, "-c", _FULLSCREEN_PROBE, str(clip), str(tmp_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, (
        f"全屏子进程失败（{completed.returncode}）\n"
        f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    )
    line = next((l for l in completed.stdout.splitlines() if l.startswith("RESULT=")), None)
    assert line, f"子进程没有输出结果：{completed.stdout}\n{completed.stderr}"
    result = json.loads(line[len("RESULT="):])

    assert result["opened"] is True
    assert result["duration"] > 0, f"真实解码应给出时长，实际 {result['duration']}"
    assert result["position_before"] > 1.0, (
        f"应真实播放到 position>1.0，实际 {result['position_before']}"
    )

    for index, cycle in enumerate(result["cycles"], start=1):
        assert cycle["full_screen"] is True, f"第 {index} 次未进入全屏"
        assert cycle["ratio"] >= MIN_AREA_RATIO, (
            f"第 {index} 次视频只占 {cycle['ratio']:.1%}，未铺满屏幕"
        )
        assert cycle["nav_hidden"] is True, f"第 {index} 次导航栏未隐藏"
        assert cycle["downloader_hidden"] is True, f"第 {index} 次下载区未隐藏"
        assert cycle["back"] is True, f"第 {index} 次未退出全屏"
        assert cycle["restored_nav"] is True, f"第 {index} 次导航栏未还原"
        assert cycle["restored_downloader"] is True, f"第 {index} 次下载区未还原"
        assert cycle["position_after"] >= result["position_before"] - 0.05, (
            f"第 {index} 次切换后进度回退：{result['position_before']} → {cycle['position_after']}"
        )

    assert result["handle_stable"] is True, "全屏期间视频控件 winId 变化（mpv 会黑屏）"
    assert result["speed_after"] == pytest.approx(1.25, abs=0.02), "倍速被重置"
    assert result["volume_after"] == 45, f"音量被重置：{result['volume_after']}"
    assert result["playlist_after"] == result["playlist_before"], "播放列表被改动"
    assert result["engine_alive"] is True, "mpv 引擎被销毁"
    assert result["path_same"] is True, "当前播放文件变了（被重新打开）"
    assert result["duration_after"] > 0, "duration 归零（引擎状态被重置）"
    assert result["position_after"] >= result["position_before"], (
        f"播放被打断：{result['position_before']} → {result['position_after']}"
    )


# ---------------------------------------------------------------------------
# 11. --fullscreen-selftest（打包版可判定入口）
# ---------------------------------------------------------------------------
def test_parser_accepts_fullscreen_selftest() -> None:
    from app import main as cli

    args = cli.build_parser().parse_args(
        ["--fullscreen-selftest", "D:/media/clip.mp4", "--result-json", "D:/tmp/fs.json"]
    )
    assert args.fullscreen_selftest == "D:/media/clip.mp4"
    assert args.result_json == "D:/tmp/fs.json"


def test_parser_default_fullscreen_selftest_is_empty() -> None:
    from app import main as cli

    assert cli.build_parser().parse_args([]).fullscreen_selftest == ""


def _build_window_with_fake_engine(qtbot, context, fake_engine: FakeEngine) -> MainWindow:
    win = MainWindow(context=context)
    qtbot.addWidget(win)
    service = win.player_service
    service.set_engine(fake_engine)
    service.initialize(None)
    win.player_page.player = service
    win.player_page._bind_service()
    return win


def test_fullscreen_selftest_passes_and_writes_json(
    qtbot, context, fake_engine: FakeEngine, tmp_path: Path, monkeypatch
) -> None:
    """自检能如实产出 PASS：几何、外壳隐藏、退出还原、播放连续都进 checks。"""
    import logging

    from app import main as cli

    win = _build_window_with_fake_engine(qtbot, context, fake_engine)
    page = win.player_page
    clip = tmp_path / "selftest.mp4"
    clip.write_bytes(FAKE_MP4)

    real_open = page.open_path

    def open_and_advance(path: str, **kwargs) -> bool:
        ok = real_open(path, **kwargs)
        if ok:  # 模拟"已经播到 1.8s"
            fake_engine.position = 1.8
            page._on_tick()
        return ok

    monkeypatch.setattr(page, "open_path", open_and_advance)
    result_json = tmp_path / "fullscreen.json"

    code = cli._run_cli_fullscreen_selftest(
        str(clip),
        str(result_json),
        logger=logging.getLogger("unifiedmedia.test.fullscreen"),
        context=context,
        window_factory=lambda _context: win,
        settle_ms=120,
        play_timeout_s=1.0,
    )

    payload = json.loads(result_json.read_text(encoding="utf-8"))
    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["opened"] is True
    assert payload["fullscreen"]["is_full_screen"] is True
    assert payload["fullscreen"]["video_area_ratio"] >= MIN_AREA_RATIO
    assert payload["fullscreen"]["video_handle_stable"] is True
    assert payload["checks"]["entered_fullscreen"] is True
    assert payload["checks"]["video_area_ratio_ge_0_90"] is True
    assert payload["checks"]["chrome_hidden"] is True
    assert payload["checks"]["panels_hidden"] is True
    assert payload["checks"]["exited_fullscreen"] is True
    assert payload["checks"]["layout_restored"] is True
    assert payload["checks"]["playback_continuous"] is True


def test_fullscreen_selftest_fails_when_playback_never_starts(
    qtbot, context, fake_engine: FakeEngine, tmp_path: Path
) -> None:
    """未真正开播（position 一直 0）时自检必须报 FAIL，不能"看起来成功"。"""
    import logging

    from app import main as cli

    win = _build_window_with_fake_engine(qtbot, context, fake_engine)
    clip = tmp_path / "silent.mp4"
    clip.write_bytes(FAKE_MP4)
    result_json = tmp_path / "fullscreen_fail.json"

    code = cli._run_cli_fullscreen_selftest(
        str(clip),
        str(result_json),
        logger=logging.getLogger("unifiedmedia.test.fullscreen"),
        context=context,
        window_factory=lambda _context: win,
        settle_ms=80,
        play_timeout_s=0.2,
    )

    payload = json.loads(result_json.read_text(encoding="utf-8"))
    assert code == 1, payload
    assert payload["ok"] is False
    assert payload["checks"]["playback_continuous"] is False
    assert payload["error"], "失败必须给出可读原因"


