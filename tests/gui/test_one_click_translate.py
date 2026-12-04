"""一键后台翻译（1.3.0）：不弹框、进度可见、取消可见、边译边挂。

全部**离线**：
- ``TranslationService.create`` 被 monkeypatch 成假工厂（不碰模型、不联网、不要 Key）；
- ``FakeEngine`` 只实现播放页用到的接口，并给 ``reload_subtitles`` 计数；
- 线程用 ``qtbot.waitUntil`` 等，绝不 ``sleep`` 猜时间。

守护的核心不变量：**用户的原始 SRT 一个字节都不会被改**（护栏写在页面里，
测试里用 sha256 前后对比来证明，而不是靠"看代码觉得没写"）。
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.adapters.localspeedplayer.playback_engine import PlaybackState
from app.services.player import translation_service as ts
from app.services.player.history_service import HistoryService
from app.services.player.player_service import PlayerService
from app.services.player.playlist_service import PlaylistService
from app.services.player.translation_service import (
    CUE_OK,
    CUE_SKIPPED,
    TranslatedCue,
    TranslationResult,
    TranslationStats,
    TranslateUnavailable,
)
from app.ui.pages.player.player_page import PlayerPage
from app.ui.widgets.toast import Toast

pytestmark = pytest.mark.gui


# ---------------------------------------------------------------------------
# 假对象
# ---------------------------------------------------------------------------
class FakeEngine:
    """最小内存引擎（只保留播放页需要的接口）。"""

    def __init__(self) -> None:
        self.path = ""
        self.position = 0.0
        self.duration = 30.0
        self.paused = False
        self.speed = 1.0
        self.volume = 80
        self.muted = False
        self.stopped = True
        self.wid: int | None = None
        self.subtitle_tracks: list[dict] = []
        #: ``reload_subtitles`` 被调了几次（边译边挂的"证据"）
        self.reload_count = 0

    # ---- 播放 -----------------------------------------------------------
    def initialize(self, wid: int | None = None) -> None:
        self.wid = wid

    def shutdown(self) -> None:
        pass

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
        self.position = max(0.0, float(seconds))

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
        return False

    def get_state(self) -> PlaybackState:
        if self.stopped or not self.path:
            return PlaybackState.IDLE
        return PlaybackState.PAUSED if self.paused else PlaybackState.PLAYING

    # ---- 字幕 -----------------------------------------------------------
    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None:
        if select:
            for track in self.subtitle_tracks:
                track["selected"] = False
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

    def get_subtitle_tracks(self) -> list[dict]:
        return list(self.subtitle_tracks)

    def set_subtitle_track(self, track_id) -> None:  # noqa: ANN001
        for track in self.subtitle_tracks:
            track["selected"] = track_id is not None and str(track["id"]) == str(track_id)

    def reload_subtitles(self) -> bool:
        self.reload_count += 1
        return True

    def get_subtitle_delay(self) -> float:
        return 0.0

    def set_subtitle_delay(self, seconds: float) -> None:
        pass

    def get_subtitle_scale(self) -> float:
        return 1.0

    def set_subtitle_scale(self, scale: float) -> None:
        pass


class FakeSettings:
    """最小设置对象（只实现 ``get`` / ``set``）。"""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = dict(data or {})

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class FakeTranslationService:
    """假翻译服务：逐窗口回调 ``on_progress`` / ``on_partial``，完全离线。"""

    def __init__(
        self,
        *,
        window: int = 2,
        hold: threading.Event | None = None,
        spin_until_stop: bool = False,
    ) -> None:
        self.window = window
        self.hold = hold
        self.spin_until_stop = spin_until_stop
        self.entered = threading.Event()
        self.stop_seen = False
        self.emitted = 0
        self.received: dict[str, Any] = {}

    def _snapshot(self, cues: list, translated: dict[int, str]) -> list:
        return [
            replace(cue, text=translated.get(index, cue.text)) for index, cue in enumerate(cues)
        ]

    def translate_cues(
        self,
        cues,
        src: str | None = None,
        dst: str | None = None,
        on_progress=None,
        should_stop=None,
        on_partial=None,
    ) -> TranslationResult:
        self.received = {"src": src, "dst": dst}
        cue_list = list(cues)
        total = len(cue_list)
        translated: dict[int, str] = {}

        def emit(done: int) -> None:
            self.emitted += 1
            if on_progress is not None:
                on_progress(done, total)
            if on_partial is not None:
                on_partial(self._snapshot(cue_list, translated), done, total)

        if self.spin_until_stop:
            # 模拟"长任务"：一直推进进度，直到被取消
            done = 0
            while not (should_stop is not None and should_stop()):
                if done < total:
                    done += 1
                    for index in range(done):
                        translated.setdefault(index, f"译文{index + 1}")
                    emit(done)
                time.sleep(0.01)
            self.stop_seen = True
            return self._result(cue_list, translated)

        for start in range(0, total, self.window):
            if should_stop is not None and should_stop():
                self.stop_seen = True
                break
            for index in range(start, min(start + self.window, total)):
                translated[index] = f"译文{index + 1}"
            emit(min(start + self.window, total))
            self.entered.set()
            if self.hold is not None:
                deadline = time.monotonic() + 30.0
                while not self.hold.is_set() and time.monotonic() < deadline:
                    time.sleep(0.005)
        return self._result(cue_list, translated)

    def _result(self, cues: list, translated: dict[int, str]) -> TranslationResult:
        items = [
            TranslatedCue(
                cue=cue,
                text=translated.get(index, cue.text),
                status=CUE_OK if index in translated else CUE_SKIPPED,
            )
            for index, cue in enumerate(cues)
        ]
        stats = TranslationStats(
            total=len(cues), translated=len(translated), windows=1, skipped=len(cues) - len(translated)
        )
        return TranslationResult(cues=tuple(items), stats=stats, backend="fake")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
def _srt_text(count: int = 6) -> str:
    blocks: list[str] = []
    for index in range(count):
        start = index * 2
        blocks.append(
            f"{index + 1}\n"
            f"00:00:{start:02d},000 --> 00:00:{start + 1:02d},500\n"
            f"source line {index + 1}\n"
        )
    return "\n".join(blocks)


@pytest.fixture()
def fake_engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture()
def settings() -> FakeSettings:
    return FakeSettings(
        {
            "translate_mode": "text",
            "translate_src": "en",
            "translate_dst": "zh",
            "translate_quality": "fast",
            "translate_engine": "argos",
        }
    )


@pytest.fixture()
def clip(tmp_path: Path) -> Path:
    path = tmp_path / "demo.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    return path


@pytest.fixture()
def srt_file(tmp_path: Path) -> Path:
    path = tmp_path / "demo.srt"
    path.write_text(_srt_text(), encoding="utf-8")
    return path


@pytest.fixture()
def player(tmp_path: Path, fake_engine: FakeEngine, settings: FakeSettings) -> PlayerService:
    service = PlayerService(
        engine=fake_engine,
        history=HistoryService(tmp_path / "history" / "play_history.json"),
        playlist=PlaylistService(tmp_path / "history" / "playlist.json"),
        settings=settings,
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
    # 兜底：绝不让后台线程在页面析构时还在跑（QThread 活着被销毁会让 Qt 直接崩溃，
    # 崩溃会把真正的断言失败信息一起吞掉）。
    thread = widget._translate_thread
    if thread is not None:
        thread.request_stop()
        thread.wait(10000)
    widget._timer.stop()
    if widget._translate_error_box is not None:
        widget._translate_error_box.close()
    Toast.clear_all()


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _patch_create(monkeypatch: pytest.MonkeyPatch, service: object) -> None:
    monkeypatch.setattr(
        ts.TranslationService, "create", classmethod(lambda cls, **kwargs: service)
    )


def _patch_create_error(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    def _raise(cls, **kwargs):  # noqa: ANN001, ANN003
        raise TranslateUnavailable(message)

    monkeypatch.setattr(ts.TranslationService, "create", classmethod(_raise))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _open_clip(page: PlayerPage, clip: Path, qtbot) -> None:
    assert page.open_path(str(clip)) is True
    qtbot.wait(30)


def _wait_done(page: PlayerPage, qtbot) -> None:
    qtbot.waitUntil(lambda: page._translate_thread is None, timeout=10000)


def _wait_label(page: PlayerPage, expected: str, qtbot, timeout_ms: int = 5000) -> None:
    """等状态文字出现；超时**带上下文**报错（否则只知道"超时"，不知道卡在哪）。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if expected in page.subtitle_label.text():
            return
        qtbot.wait(10)
    thread = page._translate_thread
    running: object = "n/a"
    try:
        running = thread.isRunning() if thread is not None else None
    except RuntimeError:  # 线程对象已被回收
        running = "deleted"
    raise AssertionError(
        f"等待状态文字 {expected!r} 超时：当前={page.subtitle_label.text()!r}，"
        f"线程运行中={running}，模式={page._translate_mode()!r}，"
        f"SRT={page._current_srt_path()!r}"
    )


# ---------------------------------------------------------------------------
# 1) 一键 = 后台，不建面板
# ---------------------------------------------------------------------------
def test_quick_button_runs_in_background_without_panel(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    service = FakeTranslationService()
    _patch_create(monkeypatch, service)
    _open_clip(page, clip, qtbot)
    assert page._current_srt_path().endswith("demo.srt")

    page.btn_translate_quick.click()
    _wait_done(page, qtbot)

    assert page._translation_panel is None, "一键翻译绝不能创建翻译面板"
    assert "翻译完成" in page.subtitle_label.text()
    assert service.received["dst"] == "zh"
    assert service.received["src"] == "en"


# ---------------------------------------------------------------------------
# 2) 没有 SRT：只提示，不起线程
# ---------------------------------------------------------------------------
def test_quick_without_subtitle_only_notifies(
    page: PlayerPage, clip: Path, monkeypatch, qtbot
) -> None:
    notices: list[str] = []
    monkeypatch.setattr(page, "_notify", lambda message: notices.append(str(message)))
    _open_clip(page, clip, qtbot)  # 目录里没有 .srt

    page.btn_translate_quick.click()

    assert page._translate_thread is None
    assert any("当前没有字幕" in message for message in notices), notices


# ---------------------------------------------------------------------------
# 3) 进度可见：subtitle_label 显示「翻译中 x/y」
# ---------------------------------------------------------------------------
def test_progress_updates_subtitle_label(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    hold = threading.Event()
    service = FakeTranslationService(window=2, hold=hold)
    _patch_create(monkeypatch, service)
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    _wait_label(page, "翻译中", qtbot)
    qtbot.waitUntil(lambda: service.entered.is_set(), timeout=5000)

    assert "翻译中" in page.subtitle_label.text()
    assert "6" in page.subtitle_label.text(), page.subtitle_label.text()
    assert page.btn_translate_quick.isEnabled() is False, "翻译期间「翻译」按钮必须禁用"
    assert page.ai_bar.isVisible() is True

    hold.set()
    _wait_done(page, qtbot)
    assert "翻译完成" in page.subtitle_label.text()
    assert page.btn_translate_quick.isEnabled() is True


# ---------------------------------------------------------------------------
# 4) 边译边挂：副本被写入 + 播放器重载
# ---------------------------------------------------------------------------
def test_partial_writes_copy_and_reloads_player(
    page: PlayerPage, clip: Path, srt_file: Path, fake_engine: FakeEngine, monkeypatch, qtbot
) -> None:
    hold = threading.Event()
    service = FakeTranslationService(window=2, hold=hold)
    _patch_create(monkeypatch, service)
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    qtbot.waitUntil(lambda: bool(page._translate_copy), timeout=5000)
    copy_path = Path(page._translate_copy)

    qtbot.waitUntil(
        lambda: copy_path.exists() and "译文1" in copy_path.read_text(encoding="utf-8"),
        timeout=5000,
    )
    assert fake_engine.reload_count >= 1, "边译边挂必须调用 reload_subtitles()"
    titles = [track.get("title") for track in fake_engine.get_subtitle_tracks()]
    assert "翻译中" in titles, titles

    hold.set()
    _wait_done(page, qtbot)


# ---------------------------------------------------------------------------
# 5) 护栏：原始 SRT 逐字节不变
# ---------------------------------------------------------------------------
def test_source_srt_is_never_modified(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    _patch_create(monkeypatch, FakeTranslationService())
    _open_clip(page, clip, qtbot)
    before = _sha256(srt_file)
    before_bytes = srt_file.read_bytes()

    page.btn_translate_quick.click()
    _wait_done(page, qtbot)

    assert srt_file.read_bytes() == before_bytes
    assert _sha256(srt_file) == before, "用户的原始字幕被改写了（P0 级事故）"


# ---------------------------------------------------------------------------
# 6) 失败路径：提示原因 + 按钮恢复
# ---------------------------------------------------------------------------
def test_create_failure_notifies_and_restores_button(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    _patch_create_error(monkeypatch, "未安装翻译模型（argos）")
    notices: list[str] = []
    monkeypatch.setattr(page, "_notify", lambda message: notices.append(str(message)))
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    qtbot.wait(30)

    assert page._translate_thread is None
    assert any("未安装翻译模型" in message for message in notices), notices
    assert page.btn_translate_quick.isEnabled() is True
    assert page.ai_bar.isVisible() is False


# ---------------------------------------------------------------------------
# 7) 取消：should_stop 生效 + 按钮恢复 + 已译部分保留
# ---------------------------------------------------------------------------
def test_cancel_stops_task_and_keeps_partial(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    service = FakeTranslationService(window=2, spin_until_stop=True)
    _patch_create(monkeypatch, service)
    notices: list[str] = []
    monkeypatch.setattr(page, "_notify", lambda message: notices.append(str(message)))
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    # 等到**真的译出东西**再取消（否则"立刻取消"当然一条都没译，测不到保留逻辑）。
    # 不能等某个瞬时进度值（服务推进很快，轮询会漏掉中间态）。
    qtbot.waitUntil(lambda: service.emitted >= 1, timeout=5000)

    page._request_translate_cancel()
    _wait_done(page, qtbot)

    assert service.stop_seen is True, "should_stop 没有生效"
    assert "已取消" in page.subtitle_label.text()
    assert any("已取消" in message for message in notices), notices
    assert page.btn_translate_quick.isEnabled() is True
    copy_path = Path(page._translate_copy)
    assert copy_path.exists() and "译文1" in copy_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 8) 完成：最终文件存在且是译文
# ---------------------------------------------------------------------------
def test_completion_writes_translated_file(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    _patch_create(monkeypatch, FakeTranslationService())
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    _wait_done(page, qtbot)

    final_path = Path(page._translate_final)
    assert final_path.name == "demo.zh.srt"
    assert final_path.exists()
    text = final_path.read_text(encoding="utf-8")
    # 1.3.1：``translate_bilingual`` 默认 True → 默认产物是「原文在上、译文在下」两行。
    assert "译文1" in text
    assert "source line 1" in text, "双语模式下原文应保留"
    assert "01:00:02,500" not in text
    assert "00:00:00,000 --> 00:00:01,500" in text, "时间轴必须原样保留"


def test_completion_writes_translated_only_when_bilingual_off(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    """关掉双雨后只出译文（两条路径都要有回归，否则改坏一边没人发现）。"""
    _patch_create(monkeypatch, FakeTranslationService())
    page.player.settings.set("translate_bilingual", False)
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    _wait_done(page, qtbot)

    text = Path(page._translate_final).read_text(encoding="utf-8")
    assert "译文1" in text
    assert "source line 1" not in text, "仅译文模式不应包含原文"
    assert "00:00:00,000 --> 00:00:01,500" in text


# ---------------------------------------------------------------------------
# 附加守护：语音级（whisper）入口没被删掉，只是一键入口按设置路由过去
# ---------------------------------------------------------------------------
def test_voice_mode_routes_to_whisper_branch(
    page: PlayerPage, clip: Path, monkeypatch, qtbot
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(page, "_translate_mode", lambda: "voice")
    monkeypatch.setattr(
        page, "generate_ai_subtitles", lambda *, task="transcribe": calls.append(task)
    )
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()

    assert calls == ["translate"], "语音级模式下必须走 whisper 分支"


# ---------------------------------------------------------------------------
# 附加守护：源语言 == 目标语言时（服务层全部 skipped）不许报"翻译完成 0/N"
# ---------------------------------------------------------------------------
def test_all_skipped_is_reported_as_not_needed(
    page: PlayerPage, clip: Path, srt_file: Path, monkeypatch, qtbot
) -> None:
    class _SkippedService:
        def translate_cues(self, cues, src=None, dst=None, on_progress=None,
                           should_stop=None, on_partial=None):  # noqa: ANN001
            items = tuple(
                TranslatedCue(cue=cue, text=cue.text, status=CUE_SKIPPED) for cue in cues
            )
            stats = TranslationStats(total=len(items), translated=0, skipped=len(items))
            if on_progress is not None:
                on_progress(len(items), len(items))
            return TranslationResult(
                cues=items, stats=stats, warnings=("源语言与目标语言相同（中文）",), backend="fake"
            )

    _patch_create(monkeypatch, _SkippedService())
    _open_clip(page, clip, qtbot)

    page.btn_translate_quick.click()
    _wait_done(page, qtbot)

    text = page.subtitle_label.text()
    assert "无需翻译" in text and "源语言与目标语言相同" in text, text
    assert page.btn_translate_quick.isEnabled() is True


# ---------------------------------------------------------------------------
# 附加守护：进度标签点了能弹出「取消翻译 / 打开详细面板」
# ---------------------------------------------------------------------------
def test_progress_label_menu_offers_cancel_and_panel(page: PlayerPage) -> None:
    page._open_translate_menu()
    menu = page._translate_menu
    assert menu is not None
    labels = [action.text() for action in menu.actions()]
    assert "取消翻译" in labels and "打开详细面板" in labels
    menu.close()
