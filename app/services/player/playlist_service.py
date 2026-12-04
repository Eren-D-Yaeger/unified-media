"""播放列表服务（纯 Python，零 Qt 依赖）。

底层直接复用旧项目 ``services/history.py`` 的 ``Playlist``（已迁到
``app.adapters.localspeedplayer.playlist``）——它解决了三个易错点：
1. ``set_items`` 去重并保序；
2. ``remove(index)`` 删除当前项之前的项时索引同步前移，**当前播放项不跳变**；
3. ``neighbor_index(skip_missing=True)`` 自动跳过已失效文件。

本模块只补它没有的部分：
- 三种播放模式（顺序 / 单曲循环 / 随机）与"随机但不重复"的已播放集合；
- 目录导入（递归/非递归、按扩展名过滤）；
- 持久化（``<数据目录>\\history\\playlist.json``，原子写，**只恢复列表不自动播放**）。
"""

from __future__ import annotations

import json
import os
import random
import tempfile
from pathlib import Path
from typing import Any, Iterable

from app.adapters.localspeedplayer.playlist import Playlist, is_media_file

MODE_SEQUENTIAL: str = "sequential"
MODE_REPEAT_ONE: str = "repeat_one"
MODE_SHUFFLE: str = "shuffle"
MODES: tuple[str, ...] = (MODE_SEQUENTIAL, MODE_REPEAT_ONE, MODE_SHUFFLE)

MODE_LABELS: dict[str, str] = {
    MODE_SEQUENTIAL: "顺序播放",
    MODE_REPEAT_ONE: "单曲循环",
    MODE_SHUFFLE: "随机播放",
}


class PlaylistService:
    """播放列表 + 模式的领域服务。

    Args:
        state_file: 持久化路径；``None`` 表示纯内存（测试用）。
    """

    def __init__(self, state_file: Path | str | None = None) -> None:
        self.state_file = Path(state_file) if state_file is not None else None
        self._playlist = Playlist()
        self._mode: str = MODE_SEQUENTIAL
        self._shuffle_queue: list[int] = []

    # ---- 查询 -----------------------------------------------------------
    def __len__(self) -> int:
        return len(self._playlist)

    def items(self) -> list[str]:
        return self._playlist.as_list()

    @property
    def index(self) -> int:
        return self._playlist.index

    @property
    def current(self) -> str | None:
        return self._playlist.current

    @property
    def mode(self) -> str:
        return self._mode

    def mode_label(self) -> str:
        return MODE_LABELS.get(self._mode, self._mode)

    # ---- 编辑 -----------------------------------------------------------
    def set_items(self, items: Iterable[str], start_index: int = -1) -> None:
        self._playlist.set_items([str(p) for p in items], start_index)
        self._shuffle_queue.clear()

    def add(self, path: str, *, select: bool = True) -> int:
        index = self._playlist.add(str(path), select=select)
        self._shuffle_queue.clear()
        return index

    def add_paths(self, paths: Iterable[str | Path], *, select_first: bool = True) -> int:
        """批量加入，返回实际新增数量（已存在的路径自动跳过）。"""
        before = len(self._playlist)
        new_items = [str(p) for p in paths if is_media_file(p)]
        if new_items:
            self._playlist.extend(new_items, select_first=select_first)
        self._shuffle_queue.clear()
        return len(self._playlist) - before

    def add_folder(self, folder: str | Path, *, recursive: bool = True) -> int:
        """导入目录下的媒体文件（按路径排序，保证可复现）。"""
        root = Path(folder)
        if not root.is_dir():
            return 0
        pattern = "**/*" if recursive else "*"
        files = sorted(
            (str(p) for p in root.glob(pattern) if p.is_file() and is_media_file(p)),
            key=lambda s: s.lower(),
        )
        return self.add_paths(files)

    def remove(self, index: int) -> bool:
        if not (0 <= index < len(self._playlist)):
            return False
        self._playlist.remove(index)
        self._shuffle_queue.clear()
        return True

    def remove_current(self) -> bool:
        return self.remove(self._playlist.index)

    def clear(self) -> None:
        self._playlist.clear()
        self._shuffle_queue.clear()

    def move_up(self, index: int) -> int:
        return self._move(index, index - 1)

    def move_down(self, index: int) -> int:
        return self._move(index, index + 1)

    def reorder(self, rows: list[int], target: int) -> list[str]:
        """拖拽重排（旧 ``Playlist.reorder``：按路径找回当前项，保持播放身份）。"""
        return self._playlist.reorder(rows, target)

    def _move(self, source: int, target: int) -> int:
        count = len(self._playlist)
        if not (0 <= source < count) or not (0 <= target < count) or source == target:
            return source
        self._playlist.reorder([source], target)
        self._shuffle_queue.clear()
        return target

    def select(self, index: int) -> str | None:
        return self._playlist.select(index)

    def set_current(self, path: str) -> int:
        return self._playlist.set_current(str(path))

    # ---- 模式 -----------------------------------------------------------
    def set_mode(self, mode: str) -> str:
        if mode not in MODES:
            raise ValueError(f"未知播放模式：{mode}")
        self._mode = mode
        self._shuffle_queue.clear()
        return self._mode

    def cycle_mode(self) -> str:
        order = list(MODES)
        return self.set_mode(order[(order.index(self._mode) + 1) % len(order)])

    # ---- 导航 -----------------------------------------------------------
    def next_path(self, *, skip_missing: bool = True) -> str | None:
        """下一首（按当前模式）。返回路径但不改变索引之外的状态。"""
        count = len(self._playlist)
        if count == 0:
            return None
        if self._mode == MODE_REPEAT_ONE:
            return self._playlist.current

        if self._mode == MODE_SHUFFLE:
            index = self._pick_shuffle_index()
            if index is None:
                return None
            return self._playlist.select(index)

        target = self._playlist.neighbor_index(1, wrap=True, skip_missing=skip_missing)
        return self._playlist.select(target) if target is not None else None

    def previous_path(self, *, skip_missing: bool = True) -> str | None:
        if len(self._playlist) == 0:
            return None
        if self._mode == MODE_REPEAT_ONE:
            return self._playlist.current
        target = self._playlist.neighbor_index(-1, wrap=True, skip_missing=skip_missing)
        return self._playlist.select(target) if target is not None else None

    def _pick_shuffle_index(self) -> int | None:
        """随机且本轮不重复；抽完一轮后重置。"""
        count = len(self._playlist)
        if count == 0:
            return None
        if count == 1:
            return 0
        if not self._shuffle_queue:
            self._shuffle_queue = [i for i in range(count) if i != self._playlist.index]
            random.shuffle(self._shuffle_queue)
        if not self._shuffle_queue:
            self._shuffle_queue = list(range(count))
        return self._shuffle_queue.pop(0)

    # ---- 持久化 ---------------------------------------------------------
    def save(self) -> Path | None:
        """原子写入列表 / 当前索引 / 模式。"""
        if self.state_file is None:
            return None
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "items": self._playlist.as_list(),
            "index": self._playlist.index,
            "mode": self._mode,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(self.state_file.parent),
            prefix=".playlist-", suffix=".tmp", delete=False,
        )
        try:
            with handle as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(handle.name, self.state_file)
        except BaseException:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise
        return self.state_file

    def load(self) -> "PlaylistService":
        """恢复列表；**不自动播放**（旧 ``_restore_playlist_state`` 的注释要求）。

        失效文件在载入时就被剔除（``prune_missing``），避免"列表里全是灰项"。
        """
        if self.state_file is None or not self.state_file.exists():
            return self
        try:
            data: Any = json.loads(self.state_file.read_text(encoding="utf-8") or "{}")
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return self
        if not isinstance(data, dict):
            return self

        raw_items = data.get("items")
        items = [str(p) for p in raw_items if isinstance(p, str)] if isinstance(raw_items, list) else []
        items = [p for p in items if Path(p).exists()]

        index = data.get("index")
        try:
            index_int = int(index)
        except (TypeError, ValueError):
            index_int = -1
        index_int = max(-1, min(index_int, len(items) - 1)) if items else -1

        self._playlist.set_items(items, index_int)
        mode = data.get("mode")
        if isinstance(mode, str) and mode in MODES:
            self._mode = mode
        return self

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": self._playlist.as_list(),
            "index": self._playlist.index,
            "mode": self._mode,
        }
