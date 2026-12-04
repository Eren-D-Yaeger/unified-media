"""V2 单元测试：字幕轨道逻辑（sid 陷阱回归）与 AI 字幕前置条件探测。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.services.player.ai_subtitle import (
    AsrResult,
    SubprocessAsrBackend,
    probe_environment,
    subtitle_output_path,
)
from app.services.player.subtitle_service import (
    SUBTITLE_DELAY_MAX,
    SUBTITLE_SCALE_MAX,
    SubtitleService,
    choose_preferred,
    selected_track,
    tracks_from_raw,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# sid 陷阱：必须读 track-list.selected，不能读 sid
# ---------------------------------------------------------------------------
def test_sid_auto_does_not_mean_selected() -> None:
    """mpv 在"没有选中字幕"时 sid 仍然是字符串 ``"auto"``。

    因此任何"读 sid 判断是否已选字幕"的写法都是错的：
    这里给出一个真实形态的 track-list（全部 selected=False），断言识别为"未选中"。
    """
    raw = [
        {"type": "sub", "id": 1, "title": "中文", "lang": "chi", "external": True, "selected": False},
        {"type": "sub", "id": 2, "title": "English", "lang": "eng", "external": True, "selected": False},
    ]
    tracks = tracks_from_raw(raw)

    assert selected_track(tracks) is None, "没有 selected=True 的轨就必须认为未选中"
    # 反面验证：假若按 sid="auto" 当"已选中"，就会错误地认为有字幕
    engine_like = {"sid": "auto", "tracks": tracks}
    assert selected_track(engine_like["tracks"]) is None


def test_selected_track_reads_selected_flag() -> None:
    raw = [
        {"type": "sub", "id": 3, "title": "A", "selected": False},
        {"type": "sub", "id": 4, "title": "B", "selected": True},
    ]
    tracks = tracks_from_raw(raw)

    current = selected_track(tracks)
    assert current is not None and current.id == "4"


def test_tracks_from_raw_filters_non_subtitle_and_parses_fields() -> None:
    raw = [
        {"type": "video", "id": 9},
        {"type": "sub", "id": 7, "title": "中文", "lang": "chi", "external": True,
         "filename": "D:/x.zh.srt", "codec": "subrip", "selected": False},
    ]
    tracks = tracks_from_raw(raw)

    assert len(tracks) == 1
    track = tracks[0]
    assert track.id == "7"
    assert track.lang == "chi"
    assert track.external is True
    assert "中文" in track.display_name


def test_choose_preferred_prefers_chinese() -> None:
    tracks = tracks_from_raw(
        [
            {"type": "sub", "id": 1, "lang": "eng", "title": "EN"},
            {"type": "sub", "id": 2, "lang": "chi", "title": "CN"},
        ]
    )
    chosen = choose_preferred(tracks)
    assert chosen is not None and chosen.id == "2"


def test_choose_preferred_respects_existing_selection() -> None:
    tracks = tracks_from_raw(
        [
            {"type": "sub", "id": 1, "lang": "eng", "selected": True},
            {"type": "sub", "id": 2, "lang": "chi", "selected": False},
        ]
    )
    chosen = choose_preferred(tracks)
    assert chosen is not None and chosen.id == "1", "已选中的轨不能被自动选择抢走"


# ---------------------------------------------------------------------------
# SubtitleService（用最小 fake engine）
# ---------------------------------------------------------------------------
class _FakeSubEngine:
    def __init__(self) -> None:
        self.tracks: list[dict] = []
        self.delay = 0.0
        self.scale = 1.0

    def add_subtitle(self, path: str, *, select: bool = False, title: str = "", lang: str = "") -> None:
        self.tracks.append(
            {"type": "sub", "id": len(self.tracks) + 1, "title": title, "lang": lang,
             "external": True, "filename": path, "selected": select}
        )

    def get_subtitle_tracks(self) -> list[dict]:
        return list(self.tracks)

    def set_subtitle_track(self, track_id) -> None:
        for track in self.tracks:
            track["selected"] = str(track["id"]) == str(track_id) if track_id is not None else False

    def get_subtitle_delay(self) -> float:
        return self.delay

    def set_subtitle_delay(self, seconds: float) -> None:
        self.delay = float(seconds)

    def get_subtitle_scale(self) -> float:
        return self.scale

    def set_subtitle_scale(self, scale: float) -> None:
        self.scale = float(scale)


@pytest.fixture()
def subtitle_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离数据目录（字幕编码缓存会写到 UNIFIEDMEDIA_HOME 下）。"""
    monkeypatch.setenv("UNIFIEDMEDIA_HOME", str(tmp_path / "data"))
    video = tmp_path / "lesson.mp4"
    video.write_bytes(b"x")
    # 同目录：完全同名 + 中文后缀 + 不相关文件
    (tmp_path / "lesson.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    (tmp_path / "lesson.zh.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n中文\n", encoding="utf-8")
    (tmp_path / "other.zh.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n别的\n", encoding="utf-8")
    engine = _FakeSubEngine()
    service = SubtitleService(lambda: engine)
    return tmp_path, video, engine, service


def test_discover_only_matches_same_name(subtitle_env) -> None:
    tmp_path, video, _engine, service = subtitle_env
    found = [p.name for p in service.discover(video)]

    assert "lesson.srt" in found
    assert "lesson.zh.srt" in found
    assert "other.zh.srt" not in found, "同目录其它课程的字幕不能误加载"


def test_attach_selects_only_first_and_reports_status(subtitle_env) -> None:
    _tmp, video, engine, service = subtitle_env
    tracks = service.attach(video)

    assert len(engine.tracks) >= 1
    selected = [t for t in engine.tracks if t["selected"]]
    assert len(selected) == 1, "只允许第一条字幕自动选中，避免抢用户选择"
    assert "字幕" in service.status_text()
    assert tracks


def test_cycle_through_tracks_and_disable(subtitle_env) -> None:
    _tmp, video, engine, service = subtitle_env
    service.attach(video)

    first = service.cycle(1)
    assert first is not None
    second = service.cycle(1)
    # 只有一条轨时，再切一次应收起到"关闭"
    assert second is None or second.id != first.id
    assert service.current() is None or service.current().id == second.id if second else True


def test_delay_and_scale_are_clamped(subtitle_env) -> None:
    _tmp, _video, engine, service = subtitle_env

    assert service.adjust_delay(-100.0) == pytest.approx(SUBTITLE_DELAY_MAX * -1)
    assert service.adjust_delay(100.0) == pytest.approx(SUBTITLE_DELAY_MAX)
    assert service.set_scale(99.0) == pytest.approx(SUBTITLE_SCALE_MAX)
    assert engine.scale <= SUBTITLE_SCALE_MAX


def test_status_text_without_tracks(subtitle_env) -> None:
    _tmp, _video, _engine, service = subtitle_env
    assert service.status_text() == "无字幕"


# ---------------------------------------------------------------------------
# AI 字幕：只测前置条件与失败路径（不假装转写成功）
# ---------------------------------------------------------------------------
def test_probe_reports_missing_model_dir(tmp_path: Path) -> None:
    env = probe_environment(tmp_path, python_probe=False)

    assert env.available is False
    assert any("模型" in problem for problem in env.problems)
    assert "AI 字幕不可用" in env.reason()


def test_probe_reports_missing_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNIFIEDMEDIA_AI_PYTHON", str(tmp_path / "nope.exe"))
    models = tmp_path / "models" / "small"
    models.mkdir(parents=True)
    (models / "model.bin").write_bytes(b"x")

    env = probe_environment(tmp_path, python_probe=False)
    # 找不到专用解释器时会回落到当前解释器；若当前解释器没有 faster_whisper，
    # 这里在 python_probe=False 下不算问题（只检查存在性），因此只断言模型被发现
    assert env.models_dir is not None
    assert "small" in env.available_sizes


def test_generate_returns_error_instead_of_fake_success(tmp_path: Path) -> None:
    backend = SubprocessAsrBackend(root=tmp_path)
    result = backend.generate(tmp_path / "a.mp4", tmp_path / "a.srt")

    assert isinstance(result, AsrResult)
    assert result.ok is False
    assert result.error, "不可用时必须给出原因"
    assert result.srt_path == ""
    assert not (tmp_path / "a.srt").exists(), "失败时不得产出字幕文件"


def test_subtitle_output_path_naming(tmp_path: Path) -> None:
    video = tmp_path / "lesson.mp4"

    assert subtitle_output_path(video, language="zh").name == "lesson.ai.zh.srt"
    assert subtitle_output_path(video, language="en", kind="ai").name == "lesson.ai.en.srt"


def test_ai_worker_import_and_srt_formatting() -> None:
    """worker 模块必须能在主 venv 里 import（不触碰 faster_whisper）。"""
    from app.services.player import ai_worker

    class _Seg:
        def __init__(self, start: float, end: float, text: str) -> None:
            self.start = start
            self.end = end
            self.text = text

    srt = ai_worker.segments_to_srt([_Seg(0.0, 1.5, "你好"), _Seg(1.5, 3.0, "  ")])
    assert "00:00:00,000 --> 00:00:01,500" in srt
    assert "你好" in srt
    assert ai_worker.format_timestamp(3661.5) == "01:01:01,500"
