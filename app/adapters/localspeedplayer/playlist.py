# 迁移来源：LocalSpeedPlayer/src/local_speed_player/services/history.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""播放列表服务：维护当前播放队列与索引。

P1 功能。只在本机内存与设置文件中维护路径列表，
绝不移动、重命名或修改用户媒体文件。
"""
from __future__ import annotations

from pathlib import Path

from .player_config import MEDIA_EXTENSIONS
from .logging_util import get_logger

logger = get_logger("playlist")


def is_media_file(path: str | Path) -> bool:
    try:
        return Path(path).suffix.lower() in MEDIA_EXTENSIONS
    except (TypeError, ValueError):
        return False


def _default_exists(path: str) -> bool:
    try:
        return Path(path).is_file()
    except (TypeError, ValueError, OSError):
        return False


def reorder_items(items: list[str], rows: list, target: int) -> list[str]:
    """纯函数：把 ``rows`` 中的条目移动到 ``target`` 位置，返回新的顺序。

    参数语义与 GUI 拖拽一致：``target`` 是**原始索引空间**里的插入下标
    （0 表示插到最前，len(items) 表示插到最后）。
    """
    rows = sorted({int(r) for r in rows if 0 <= int(r) < len(items)})
    if not rows:
        return list(items)
    moving = [items[r] for r in rows]
    row_set = set(rows)
    rest = [p for i, p in enumerate(items) if i not in row_set]
    insert_at = int(target) - sum(1 for r in rows if r < int(target))
    insert_at = max(0, min(len(rest), insert_at))
    return rest[:insert_at] + moving + rest[insert_at:]


class Playlist:
    """简单的有序播放列表。"""

    def __init__(self, items: list[str] | None = None) -> None:
        self._items: list[str] = []
        self._index: int = -1
        if items:
            self.set_items(items)

    # --- 容器协议 ---
    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __contains__(self, item: str) -> bool:
        return item in self._items

    # --- 属性 ---
    @property
    def items(self) -> list[str]:
        return list(self._items)

    @property
    def index(self) -> int:
        return self._index

    @property
    def current(self) -> str | None:
        if 0 <= self._index < len(self._items):
            return self._items[self._index]
        return None

    # --- 操作 ---
    def set_items(self, items: list[str], start_index: int = -1) -> None:
        seen: set[str] = set()
        cleaned: list[str] = []
        for it in items:
            s = str(it)
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
        self._items = cleaned
        self._index = start_index if 0 <= start_index < len(cleaned) else (0 if cleaned else -1)

    def add(self, path: str, select: bool = True) -> int:
        path = str(path)
        if path in self._items:
            idx = self._items.index(path)
        else:
            self._items.append(path)
            idx = len(self._items) - 1
        if select or self._index < 0:
            self._index = idx
        return idx

    def extend(self, paths: list[str], select_first: bool = True) -> None:
        if not paths:
            return
        first_new = None
        for p in paths:
            s = str(p)
            if s not in self._items:
                self._items.append(s)
                if first_new is None:
                    first_new = len(self._items) - 1
        if first_new is not None and (select_first or self._index < 0):
            self._index = first_new

    def remove(self, index: int) -> None:
        """删除指定位置。若删除项在当前项之前，当前索引同步前移，
        保证 current 指向的视频不会因为删除而"跳变"。"""
        if not (0 <= index < len(self._items)):
            return
        self._items.pop(index)
        if index < self._index:
            self._index -= 1
        if self._index >= len(self._items):
            self._index = len(self._items) - 1

    def clear(self) -> None:
        self._items.clear()
        self._index = -1

    def select(self, index: int) -> str | None:
        if 0 <= index < len(self._items):
            self._index = index
            return self._items[index]
        return None

    def set_current(self, path: str) -> int:
        if path in self._items:
            self._index = self._items.index(path)
        else:
            self._items.append(path)
            self._index = len(self._items) - 1
        return self._index

    def next_index(self, wrap: bool = True) -> int | None:
        if not self._items:
            return None
        nxt = self._index + 1
        if nxt >= len(self._items):
            return 0 if wrap else None
        return nxt

    def prev_index(self, wrap: bool = True) -> int | None:
        if not self._items:
            return None
        prv = self._index - 1
        if prv < 0:
            return len(self._items) - 1 if wrap else None
        return prv

    def next(self, wrap: bool = True) -> str | None:
        idx = self.next_index(wrap)
        return self.select(idx) if idx is not None else None

    def prev(self, wrap: bool = True) -> str | None:
        idx = self.prev_index(wrap)
        return self.select(idx) if idx is not None else None

    # --- V1.1 增强：可跳过失效文件 + 不循环的邻居查找 + 重排 ---
    def neighbor_index(
        self,
        step: int,
        wrap: bool = False,
        skip_missing: bool = True,
        exists=None,  # noqa: ANN001 - 便于单元测试注入
    ) -> int | None:
        """从当前项出发按 ``step`` 方向找下一个可播放项。

        默认**不循环**（列表首尾即为止）；失效条目会被跳过；
        ``exists`` 可注入，方便测试不依赖真实文件系统。
        """
        exists = exists or _default_exists
        items = self._items
        n = len(items)
        if n == 0 or step == 0:
            return None
        i = self._index
        for _ in range(n):
            i += step
            if i < 0 or i >= n:
                if not wrap:
                    return None
                i = 0 if step > 0 else n - 1
                if i == self._index:
                    return None
            if not skip_missing or exists(items[i]):
                return i
            if wrap and i == self._index:
                return None
        return None

    def reorder(self, rows: list, target: int) -> list[str]:
        """按拖拽意图重排，并保持"当前播放项"的身份不变。"""
        current = self.current
        self._items = reorder_items(self._items, rows, target)
        if current is not None and current in self._items:
            self._index = self._items.index(current)
        elif self._index >= len(self._items):
            self._index = len(self._items) - 1
        return list(self._items)

    def as_list(self) -> list[str]:
        return list(self._items)
