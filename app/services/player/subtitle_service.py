"""字幕服务（纯 Python，零 Qt 依赖）。

三块能力：
1. **发现**：视频同目录下"同名或 ``视频名.*``"的字幕（规则来自旧
   ``services/subtitle.py``，不会误加载同目录其它课程的字幕）；
2. **编码**：非 UTF-8 字幕转写成 UTF-8 缓存后再交给 mpv（绝不改用户原文件）；
3. **轨道**：枚举 / 选择 / 循环切换 / 延迟 / 字号。

⚠ 旧项目踩过的坑（必须保留）：**不要用 mpv 的 ``sid`` 判断"当前是否已选字幕"**。
``sid`` 默认就是字符串 ``"auto"``，没选中任何轨时依然是 ``"auto"``；
必须读 ``track-list`` 里 ``selected=True`` 的那条轨。
:func:`selected_track` 是这条规则的唯一实现，其它地方禁止另写一套。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from app.adapters.localspeedplayer.subtitle import (
    SUBTITLE_PREFERRED_LANGS,
    find_matching_subtitles,
    guess_language,
    is_subtitle_file,
    prepare_for_mpv,
    read_subtitle_text,
)

SUBTITLE_DELAY_MIN: float = -30.0
SUBTITLE_DELAY_MAX: float = 30.0
SUBTITLE_DELAY_STEP: float = 0.1
SUBTITLE_SCALE_MIN: float = 0.5
SUBTITLE_SCALE_MAX: float = 2.5
SUBTITLE_SCALE_STEP: float = 0.1

EngineGetter = Callable[[], Any]


def _norm(path: str | Path) -> str:
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path)


@dataclass(frozen=True)
class SubtitleTrack:
    """一条字幕轨（来自 mpv ``track-list``）。"""

    id: str
    title: str = ""
    lang: str = ""
    external: bool = False
    filename: str = ""
    codec: str = ""
    selected: bool = False

    @property
    def display_name(self) -> str:
        label = self.title or self.filename or f"轨道 {self.id}"
        suffix = f" [{self.lang}]" if self.lang else ""
        mark = " ●" if self.selected else ""
        return f"{label}{suffix}{mark}"


def tracks_from_raw(raw_tracks: Iterable[dict[str, Any]] | None) -> list[SubtitleTrack]:
    """把引擎返回的原始 track-list 转成 :class:`SubtitleTrack`。"""
    result: list[SubtitleTrack] = []
    for raw in raw_tracks or []:
        if not isinstance(raw, dict):
            continue
        if raw.get("type") not in (None, "sub"):
            continue
        track_id = raw.get("id", raw.get("sid"))
        if track_id is None:
            continue
        result.append(
            SubtitleTrack(
                id=str(track_id),
                title=str(raw.get("title") or ""),
                lang=str(raw.get("lang") or ""),
                external=bool(raw.get("external", False)),
                filename=str(raw.get("filename") or raw.get("external-filename") or ""),
                codec=str(raw.get("codec") or ""),
                selected=bool(raw.get("selected", False)),
            )
        )
    return result


def selected_track(tracks: Sequence[SubtitleTrack]) -> SubtitleTrack | None:
    """当前真正选中的字幕轨；没有则 ``None``。

    只看 ``selected`` 标志——**不看 sid**（sid 在无字幕时仍是 ``"auto"``）。
    """
    for track in tracks:
        if track.selected:
            return track
    return None


def choose_preferred(tracks: Sequence[SubtitleTrack]) -> SubtitleTrack | None:
    """没选中任何轨时的兜底：中文优先，其次外挂，最后第一条。"""
    if not tracks:
        return None
    current = selected_track(tracks)
    if current is not None:
        return current
    preferred = {lang.lower() for lang in SUBTITLE_PREFERRED_LANGS}
    for track in tracks:
        if track.lang.lower() in preferred:
            return track
    for track in tracks:
        if track.external:
            return track
    return tracks[0]


class SubtitleService:
    """字幕编排：发现 → 编码转换 → 挂载 → 选轨 → 延迟/字号。"""

    def __init__(self, engine_getter: EngineGetter) -> None:
        self._get_engine = engine_getter
        self._logger = logging.getLogger("unifiedmedia.player.subtitles")
        self._video_path: str = ""
        self._attached: list[str] = []

    # ---- 发现 -----------------------------------------------------------
    def discover(self, video_path: str | Path) -> list[Path]:
        """返回同目录匹配到的字幕文件（已按"完全同名 > 中文后缀 > 其它"排序）。"""
        try:
            found = find_matching_subtitles(Path(video_path))
        except OSError:
            self._logger.debug("扫描字幕失败：%s", video_path, exc_info=True)
            return []
        return [Path(p) for p in found if is_subtitle_file(p)]

    def attach(self, video_path: str | Path) -> list[SubtitleTrack]:
        """加载该视频的全部同名字幕；**只有第一条 select=True**（不抢用户选择）。"""
        engine = self._get_engine()
        self._video_path = str(video_path)
        self._attached = []
        if engine is None:
            return []

        for index, subtitle_path in enumerate(self.discover(video_path)):
            try:
                prepared = prepare_for_mpv(subtitle_path)
            except OSError:
                self._logger.warning("字幕预处理失败：%s", subtitle_path, exc_info=True)
                continue
            key = _norm(prepared)
            if key in self._attached:
                continue
            try:
                engine.add_subtitle(
                    prepared,
                    select=(index == 0),
                    title=Path(prepared).stem,
                    lang=guess_language(Path(prepared).name),
                )
            except Exception:  # noqa: BLE001 - 单条字幕失败不影响其它
                self._logger.warning("挂载字幕失败：%s", prepared, exc_info=True)
                continue
            self._attached.append(key)

        tracks = self.tracks()
        if selected_track(tracks) is None:
            fallback = choose_preferred(tracks)
            if fallback is not None:
                self.select(fallback.id)
        return self.tracks()

    # ---- 轨道 -----------------------------------------------------------
    def tracks(self) -> list[SubtitleTrack]:
        engine = self._get_engine()
        if engine is None:
            return []
        try:
            raw = engine.get_subtitle_tracks()
        except Exception:  # noqa: BLE001
            return []
        return tracks_from_raw(raw)

    def current(self) -> SubtitleTrack | None:
        return selected_track(self.tracks())

    def select(self, track_id: str | int | None) -> None:
        """``None`` / ``"no"`` → 关闭字幕；否则选中指定轨。"""
        engine = self._get_engine()
        if engine is None:
            return
        try:
            engine.set_subtitle_track(track_id)
        except Exception:  # noqa: BLE001
            self._logger.warning("切换字幕轨失败：%r", track_id, exc_info=True)

    def disable(self) -> None:
        self.select(None)

    def cycle(self, step: int = 1) -> SubtitleTrack | None:
        """循环切换：无 → 轨1 → 轨2 … → 无（"字幕"按钮的行为）。"""
        tracks = self.tracks()
        if not tracks:
            return None
        current = selected_track(tracks)
        if current is None:
            target: SubtitleTrack | None = tracks[0] if step >= 0 else tracks[-1]
        else:
            ids = [t.id for t in tracks]
            index = ids.index(current.id)
            next_index = index + (1 if step >= 0 else -1)
            target = tracks[next_index] if 0 <= next_index < len(tracks) else None
        self.select(target.id if target is not None else None)
        return target

    # ---- 延迟 / 字号 ----------------------------------------------------
    def get_delay(self) -> float:
        engine = self._get_engine()
        if engine is None:
            return 0.0
        try:
            return float(engine.get_subtitle_delay())
        except Exception:  # noqa: BLE001
            return 0.0

    def adjust_delay(self, delta: float) -> float:
        """延迟 ±0.1s 步进，夹在 ±30s。"""
        value = max(SUBTITLE_DELAY_MIN, min(SUBTITLE_DELAY_MAX, self.get_delay() + float(delta)))
        engine = self._get_engine()
        if engine is not None:
            try:
                engine.set_subtitle_delay(value)
            except Exception:  # noqa: BLE001
                self._logger.warning("设置字幕延迟失败", exc_info=True)
        return value

    def get_scale(self) -> float:
        engine = self._get_engine()
        if engine is None:
            return 1.0
        try:
            return float(engine.get_subtitle_scale())
        except Exception:  # noqa: BLE001
            return 1.0

    def set_scale(self, scale: float) -> float:
        value = max(SUBTITLE_SCALE_MIN, min(SUBTITLE_SCALE_MAX, float(scale)))
        engine = self._get_engine()
        if engine is not None:
            try:
                engine.set_subtitle_scale(value)
            except Exception:  # noqa: BLE001
                self._logger.warning("设置字幕字号失败", exc_info=True)
        return value

    # ---- 摘要（状态栏/菜单用）-------------------------------------------
    def status_text(self) -> str:
        tracks = self.tracks()
        if not tracks:
            return "无字幕"
        current = selected_track(tracks)
        if current is None:
            return f"字幕已关闭（共 {len(tracks)} 轨）"
        return f"字幕：{current.title or current.filename or current.id}"

    def attached_paths(self) -> list[str]:
        return list(self._attached)

    def preview_text(self, limit: int = 400) -> str:
        """读取当前字幕文件的前若干字符（编辑/预览用，不经过 mpv）。"""
        current = self.current()
        if current is None or not current.filename:
            return ""
        try:
            text, _encoding = read_subtitle_text(current.filename)
        except OSError:
            return ""
        return text[:limit]
