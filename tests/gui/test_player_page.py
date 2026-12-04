"""V2 GUI 测试：播放页（offscreen）+ 页面切换不丢播放状态。

用 ``FakeEngine`` 驱动真实 ``PlayerService``：界面逻辑、按钮联动、全屏切换、
导航往返后状态保持全部可测，且不需要真 libmpv（不需要显示环境）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from app.adapters.localspeedplayer.playback_engine import PlaybackState
from app.services.player.history_service import HistoryService
from app.services.player.player_service import PlayerService
from app.services.player.playlist_service import PlaylistService
from app.ui.pages.player.player_page import PlayerPage
from app.ui.shell.main_window import MainWindow
from app.ui.widgets.toast import Toast

pytestmark = pytest.mark.gui


class FakeEngine:
    """最小内存引擎（与单测中的实现一致，只保留本文件需要的接口）。"""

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

    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None:
        self.subtitle_tracks.append({"type": "sub", "id": len(self.subtitle_tracks) + 1,
                                     "title": title, "lang": lang, "external": True,
                                     "filename": path, "selected": select})

    def get_subtitle_tracks(self) -> list[dict]:
        return list(self.subtitle_tracks)

    def set_subtitle_track(self, track_id) -> None:
        for track in self.subtitle_tracks:
            track["selected"] = track_id is not None and str(track["id"]) == str(track_id)

    def get_subtitle_delay(self) -> float:
        return 0.0

    def set_subtitle_delay(self, seconds: float) -> None:
        pass

    def get_subtitle_scale(self) -> float:
        return 1.0

    def set_subtitle_scale(self, scale: float) -> None:
        pass


@pytest.fixture()
def video_file(tmp_path: Path) -> Path:
    path = tmp_path / "demo.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    return path


@pytest.fixture()
def player(tmp_path: Path) -> PlayerService:
    engine = FakeEngine()
    service = PlayerService(
        engine=engine,
        history=HistoryService(tmp_path / "history" / "play_history.json"),
        playlist=PlaylistService(tmp_path / "history" / "playlist.json"),
    )
    service.initialize(None)
    return service


@pytest.fixture()
def page(qtbot, player: PlayerService) -> PlayerPage:
    widget = PlayerPage(player)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.wait(30)
    yield widget
    widget._timer.stop()
    Toast.clear_all()


def test_page_builds_with_all_controls(page: PlayerPage) -> None:
    assert page.btn_play.isEnabled()
    assert page.btn_stop.isEnabled()
    assert page.btn_fullscreen.isEnabled()
    assert page.btn_subtitle.isEnabled()
    assert page.position_slider.isEnabled()
    assert page.speed_combo.count() >= 5
    assert page.playlist_list is not None
    assert page.recent_list is not None
    assert page.video_widget.window_handle() != 0, "视频面必须能提供有效的 winId"


def test_page_without_service_keeps_controls_disabled(qtbot) -> None:
    widget = PlayerPage(None)
    qtbot.addWidget(widget)

    assert widget.btn_play.isEnabled() is False
    assert widget.btn_open.isEnabled() is False
    assert widget.status_summary().startswith("播放器骨架就绪")


def test_open_path_updates_ui(page: PlayerPage, player: PlayerService, video_file: Path, qtbot) -> None:
    assert page.open_path(str(video_file)) is True
    qtbot.wait(60)

    assert player.path == str(video_file)
    assert page.video_empty_state.isHidden()
    assert "demo.mp4" in page.header.subtitle_label.text()
    assert page.playlist_list.count() == 1


def test_play_pause_button_toggles_state(page: PlayerPage, player: PlayerService, video_file: Path, qtbot) -> None:
    page.open_path(str(video_file))
    qtbot.wait(50)
    assert player.paused is False

    page.btn_play.click()
    qtbot.wait(50)
    assert player.paused is True
    assert page.btn_play.text() == "⏸"

    page.btn_play.click()
    qtbot.wait(50)
    assert player.paused is False


def test_volume_slider_applies_to_service(page: PlayerPage, player: PlayerService) -> None:
    page.volume_slider.setValue(35)
    assert player.volume == 35


def test_speed_combo_applies_to_service(page: PlayerPage, player: PlayerService) -> None:
    index = page.speed_combo.findData(1.5)
    page.speed_combo.setCurrentIndex(index)

    assert player.speed == pytest.approx(1.5)


def test_stop_button_resets_state(page: PlayerPage, player: PlayerService, video_file: Path, qtbot) -> None:
    page.open_path(str(video_file))
    qtbot.wait(40)
    player.seek(10.0)

    page.btn_stop.click()
    qtbot.wait(40)

    assert player.state is PlaybackState.IDLE


def test_fullscreen_toggle_is_safe(page: PlayerPage, qtbot) -> None:
    page.toggle_fullscreen()
    qtbot.wait(30)
    assert page.window().isFullScreen() is True

    page.exit_fullscreen()
    qtbot.wait(30)
    assert page.window().isFullScreen() is False


def test_ai_generate_without_media_notifies(page: PlayerPage) -> None:
    """没有打开文件时点"生成字幕"：给出提示，不启动线程、不伪装成功。"""
    page.generate_ai_subtitles(task="transcribe")

    assert page._ai_thread is None
    assert "打开" in page.subtitle_label.text() or "打开" in page.header.subtitle_label.text()


def test_playback_survives_navigation(qtbot, context, tmp_path: Path) -> None:
    """切到下载中心再回到播放中心：页面对象与播放位置都不丢（V5 风险测试铺垫）。"""
    window = MainWindow(context=context)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(50)

    window.player_service.set_engine(FakeEngine())
    window.player_page.player = window.player_service
    window.player_page._bind_service()

    clip = tmp_path / "nav.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    assert window.player_page.open_path(str(clip)) is True

    engine = window.player_service.engine
    engine.position = 12.0  # 模拟播放到 12s
    window.player_page._on_tick()

    page_before = window.player_page
    window.navigate("downloader")
    qtbot.wait(30)
    window.navigate("workbench")
    qtbot.wait(30)

    assert window.player_page is page_before, "播放页实例不能被重建"
    assert window.player_service.path == str(clip)
    assert window.player_service.position == pytest.approx(12.0)
    assert window.player_service.state is PlaybackState.PLAYING
    window.close()


# ---------------------------------------------------------------------------
# K57 回归：AI 按钮状态必须无条件恢复（"点了没反应"的直接症状）
# ---------------------------------------------------------------------------
def test_ai_buttons_recover_after_failed_task(page: PlayerPage) -> None:
    """任务失败后两个按钮必须重新可用、进度条必须隐藏。

    过去 ``_on_ai_completed`` 没有 try/finally：一旦内部抛异常，
    ``setEnabled(True)`` 就永远执行不到 → 按钮永久禁用 → 用户看到"点了没反应"。
    """
    from app.services.player.ai_subtitle import AsrResult

    page.btn_ai_generate.setEnabled(False)
    page.btn_ai_translate.setEnabled(False)
    page.ai_bar.setVisible(True)

    page._on_ai_completed(AsrResult(ok=False, error="模拟失败"))

    assert page.btn_ai_generate.isEnabled() is True
    assert page.btn_ai_translate.isEnabled() is True
    assert page.ai_bar.isVisible() is False


def test_ai_buttons_recover_even_if_handler_raises(page: PlayerPage, monkeypatch) -> None:
    """即使结果处理内部抛异常，按钮也必须恢复（try/finally 的真正用途）。"""
    class _Boom:
        ok = True
        srt_path = "x.srt"
        segments = 1
        model = "small"
        device = "cpu"
        elapsed_sec = 1.0
        language = "zh"

    def _explode(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("模拟加载字幕时崩溃")

    monkeypatch.setattr(page, "_refresh_subtitle_label", _explode)
    page.btn_ai_generate.setEnabled(False)
    page.btn_ai_translate.setEnabled(False)

    page._on_ai_completed(_Boom())

    assert page.btn_ai_generate.isEnabled() is True
    assert page.btn_ai_translate.isEnabled() is True


def test_ai_translate_text_mode_without_srt_notifies(
    page: PlayerPage, video_file: Path, monkeypatch
) -> None:
    player = page.player
    """方案 A：高精度模式下没有 SRT → 提示先生成/加载，**不启动线程**。"""
    page.open_path(str(video_file))
    monkeypatch.setattr(page, "_translate_mode", lambda: "text")
    monkeypatch.setattr(page, "_current_srt_path", lambda: "")

    started: list[str] = []
    monkeypatch.setattr(page, "_notify", lambda msg: started.append(str(msg)))

    page.generate_ai_subtitles(task="translate")

    assert page._ai_thread is None, "无 SRT 时不应启动转写线程"
    assert any("请先用" in m and "生成" in m for m in started), started


def test_ai_translate_text_mode_without_model_reports_reason(
    page: PlayerPage, video_file: Path, monkeypatch
) -> None:
    player = page.player
    """高精度不可用时必须说清原因，**不得静默回退到语音级**。"""
    from app.services.player.translation_service import TranslateUnavailable

    page.open_path(str(video_file))
    monkeypatch.setattr(page, "_translate_mode", lambda: "text")
    monkeypatch.setattr(page, "_current_srt_path", lambda: "a.srt")

    import app.services.player.translation_service as ts

    def _raise(cls, **kwargs):  # noqa: ANN001, ANN003
        raise TranslateUnavailable("未安装翻译模型")

    monkeypatch.setattr(ts.TranslationService, "create", classmethod(_raise))
    notices: list[str] = []
    monkeypatch.setattr(page, "_notify", lambda msg: notices.append(str(msg)))

    page.generate_ai_subtitles(task="translate")

    assert page._ai_thread is None
    assert any("高精度翻译不可用" in m and "未安装翻译模型" in m for m in notices), notices


def test_translate_mode_reads_setting(page: PlayerPage) -> None:
    """``translate_mode`` 必须真的从设置读取（过去只写不读）。"""

    class _Settings:
        def __init__(self) -> None:
            self.data: dict[str, object] = {}

        def get(self, key, default=None):  # noqa: ANN001
            return self.data.get(key, default)

        def set(self, key, value) -> None:  # noqa: ANN001
            self.data[key] = value

    page.player.settings = _Settings()
    page.player.settings.set("translate_mode", "text")
    assert page._translate_mode() == "text"
    page.player.settings.set("translate_mode", "voice")
    assert page._translate_mode() == "voice"
