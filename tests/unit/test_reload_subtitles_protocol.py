"""``reload_subtitles`` 契约单测（字幕重载接口，供 UI 边译边挂）。

只做 **inspect / 假 adapter** 级别的验证：**不加载 libmpv DLL**、不开窗口、
不真正播放。验证三件事：

1. ``PlayerEngine`` 协议里有 ``reload_subtitles() -> bool``；
2. ``MpvPlaybackEngine`` 实现了它，并**转调**底层 ``LibMpvAdapter.reload_subtitles``；
3. 底层没有该方法 / 抛异常时返回 ``False``（刷新失败绝不能打断播放）。
"""

from __future__ import annotations

import inspect

import pytest

from app.services.player.playback_engine import MpvPlaybackEngine, PlayerEngine

pytestmark = pytest.mark.unit


class _FakeAdapter:
    """假 adapter：只提供 ``reload_subtitles``，并记录被调了几次。"""

    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls = 0

    def reload_subtitles(self) -> bool:
        self.calls += 1
        return self.result


def _engine(adapter: object) -> MpvPlaybackEngine:
    """绕过 ``__init__`` 造一个引擎（``__init__`` 会 import 真 adapter 和 DLL）。"""
    engine = MpvPlaybackEngine.__new__(MpvPlaybackEngine)
    engine._adapter = adapter  # type: ignore[attr-defined]
    engine._initialized = True  # type: ignore[attr-defined]
    return engine


# ---------------------------------------------------------------------------
# 1. 协议
# ---------------------------------------------------------------------------
def test_protocol_declares_reload_subtitles() -> None:
    assert "reload_subtitles" in PlayerEngine.__dict__
    member = PlayerEngine.__dict__["reload_subtitles"]
    assert callable(member)
    assert list(inspect.signature(member).parameters) == ["self"]


def test_protocol_still_has_subtitle_surface() -> None:
    """加方法不能把既有的字幕能力搞丢（协议是服务层的唯一依赖面）。"""
    for name in (
        "add_subtitle",
        "get_subtitle_tracks",
        "set_subtitle_track",
        "set_subtitle_delay",
        "set_subtitle_scale",
        "reload_subtitles",
    ):
        assert name in PlayerEngine.__dict__, name


# ---------------------------------------------------------------------------
# 2. MpvPlaybackEngine 实现
# ---------------------------------------------------------------------------
def test_mpv_engine_has_reload_subtitles() -> None:
    method = getattr(MpvPlaybackEngine, "reload_subtitles", None)
    assert callable(method)
    assert list(inspect.signature(method).parameters) == ["self"]


def test_mpv_engine_delegates_to_adapter() -> None:
    adapter = _FakeAdapter(result=True)
    engine = _engine(adapter)

    assert engine.reload_subtitles() is True
    assert adapter.calls == 1


def test_mpv_engine_passes_through_false() -> None:
    adapter = _FakeAdapter(result=False)
    engine = _engine(adapter)

    assert engine.reload_subtitles() is False
    assert adapter.calls == 1


# ---------------------------------------------------------------------------
# 3. 失败一律返回 False，绝不抛异常
# ---------------------------------------------------------------------------
def test_missing_adapter_method_returns_false() -> None:
    engine = _engine(object())
    assert engine.reload_subtitles() is False


def test_adapter_exception_returns_false() -> None:
    class Exploding:
        def reload_subtitles(self) -> bool:
            raise RuntimeError("mpv 已经退出了")

    assert _engine(Exploding()).reload_subtitles() is False


# ---------------------------------------------------------------------------
# 4. 真 adapter 确实有这个方法（不加载 DLL，只看类属性）
# ---------------------------------------------------------------------------
def test_real_libmpv_adapter_implements_reload() -> None:
    from app.adapters.localspeedplayer.libmpv_adapter import LibMpvAdapter

    method = getattr(LibMpvAdapter, "reload_subtitles", None)
    assert callable(method)
    assert list(inspect.signature(method).parameters) == ["self"]
