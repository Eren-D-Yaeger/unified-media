"""播放历史与断点续播（纯 Python，零 Qt 依赖）。

职责：记录"看过什么、看到哪"，供播放中心与 V5 媒体库共用。

规则照抄旧项目（`services/settings.py:388-409` + `player_controller.py:758-822`）：
- **< 5 s 不记**（刚打开就关掉不该留断点）；
- 距结尾 **< 10 s 视为看完**，写入时清除断点；
- 读取时同样按上面两条过滤，避免历史遗留脏数据导致"一开就跳到结尾"；
- 条目上限 300，超出淘汰最旧的 100 条；
- 最近文件去重前置、最多 20 条。

落盘：``<数据目录>\\history\\play_history.json``，原子写（tempfile + os.replace）。
损坏 JSON / 文件缺失 / 权限错误一律回落默认值，不向上抛异常。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---- 策略常量（与旧项目一致，改动需同步 docs/FEATURE_PARITY.md） ----------
MIN_RESUME_SECONDS: float = 5.0
END_GUARD_SECONDS: float = 10.0
MAX_RECENT_FILES: int = 20
MAX_ENTRIES: int = 300
EVICT_DROP: int = 100


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _norm(path: str | Path) -> str:
    """统一比较用的路径键（Windows 大小写不敏感）。"""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path)


@dataclass
class HistoryEntry:
    """一条播放记录。"""

    path: str
    position: float = 0.0
    duration: float = 0.0
    last_played_at: str = field(default_factory=_now_iso)
    play_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "position": round(float(self.position), 3),
            "duration": round(float(self.duration), 3),
            "last_played_at": self.last_played_at,
            "play_count": int(self.play_count),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "HistoryEntry | None":
        if not isinstance(raw, dict):
            return None
        path = raw.get("path")
        if not isinstance(path, str) or not path:
            return None

        def _f(key: str) -> float:
            try:
                value = float(raw.get(key, 0) or 0)
            except (TypeError, ValueError):
                return 0.0
            return max(0.0, value)

        try:
            count = max(1, int(raw.get("play_count", 1) or 1))
        except (TypeError, ValueError):
            count = 1

        return cls(
            path=path,
            position=_f("position"),
            duration=_f("duration"),
            last_played_at=str(raw.get("last_played_at") or _now_iso()),
            play_count=count,
        )


def is_near_end(position: float, duration: float, guard: float = END_GUARD_SECONDS) -> bool:
    """是否已到"视为看完"的位置。duration<=0（未知）时恒为 False。"""
    if duration <= 0:
        return False
    return position >= max(0.0, duration - guard)


def should_store_resume(position: float, duration: float) -> bool:
    """该位置是否值得作为断点（≥5 s 且未接近结尾）。"""
    if position < MIN_RESUME_SECONDS:
        return False
    return not is_near_end(position, duration)


class HistoryService:
    """播放历史 / 断点续播存储。

    Args:
        history_file: JSON 路径。
        remember_position: 断点续播总开关（对应设置项 ``remember_position``）。
        max_entries: 条目上限。
    """

    def __init__(
        self,
        history_file: Path | str,
        *,
        remember_position: bool = True,
        max_entries: int = MAX_ENTRIES,
    ) -> None:
        self.history_file = Path(history_file)
        self.remember_position = bool(remember_position)
        self.max_entries = max_entries
        self._entries: dict[str, HistoryEntry] = {}
        self._recent: list[str] = []

    # ---- 读写 -----------------------------------------------------------
    def load(self) -> "HistoryService":
        """从磁盘载入（任何错误都回落为空，不抛异常）。"""
        raw: dict[str, Any] = {}
        if self.history_file.exists():
            try:
                text = self.history_file.read_text(encoding="utf-8")
                data = json.loads(text) if text.strip() else {}
                if isinstance(data, dict):
                    raw = data
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                raw = {}

        entries: dict[str, HistoryEntry] = {}
        for item in raw.get("entries", []) if isinstance(raw.get("entries"), list) else []:
            entry = HistoryEntry.from_dict(item)
            if entry is not None:
                entries[_norm(entry.path)] = entry
        self._entries = entries

        recent = raw.get("recent_files")
        if isinstance(recent, list):
            self._recent = [str(p) for p in recent if isinstance(p, str)][:MAX_RECENT_FILES]
        else:
            self._recent = []
        return self

    def save(self) -> Path:
        """原子写入。"""
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "entries": [entry.to_dict() for entry in self._sorted_entries()],
            "recent_files": self._recent[:MAX_RECENT_FILES],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(self.history_file.parent),
            prefix=".history-", suffix=".tmp", delete=False,
        )
        try:
            with handle as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(handle.name, self.history_file)
        except BaseException:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise
        return self.history_file

    # ---- 查询 -----------------------------------------------------------
    def _sorted_entries(self) -> list[HistoryEntry]:
        return sorted(self._entries.values(), key=lambda e: e.last_played_at, reverse=True)

    def entries(self) -> list[HistoryEntry]:
        return self._sorted_entries()

    def count(self) -> int:
        return len(self._entries)

    def entry(self, path: str | Path) -> HistoryEntry | None:
        return self._entries.get(_norm(path))

    def recent_files(self) -> list[str]:
        return list(self._recent)

    def get_resume(self, path: str | Path) -> float | None:
        """返回该文件的续播秒数；不值得续播时返回 ``None``。"""
        if not self.remember_position:
            return None
        entry = self._entries.get(_norm(path))
        if entry is None:
            return None
        if not should_store_resume(entry.position, entry.duration):
            return None
        return entry.position

    # ---- 写入 -----------------------------------------------------------
    def record_played(self, path: str | Path, position: float = 0.0, duration: float = 0.0) -> HistoryEntry:
        """记录一次播放/进度更新（内存态；如需落盘请再调 :meth:`save`）。"""
        key = _norm(path)
        text_path = str(path)
        entry = self._entries.get(key)
        if entry is None:
            entry = HistoryEntry(path=text_path)
            self._entries[key] = entry
        else:
            entry.play_count += 1
            entry.path = text_path

        entry.last_played_at = _now_iso()
        if duration > 0:
            entry.duration = float(duration)

        if self.remember_position:
            if should_store_resume(float(position), entry.duration):
                entry.position = float(position)
            elif is_near_end(float(position), entry.duration):
                entry.position = 0.0  # 看完：清断点
        else:
            entry.position = 0.0

        self._push_recent(text_path)
        self._evict()
        return entry

    def update_position(self, path: str | Path, position: float, duration: float = 0.0) -> None:
        """只更新位置（不增加 play_count），供节流保存使用。"""
        key = _norm(path)
        entry = self._entries.get(key)
        if entry is None:
            self.record_played(path, position, duration)
            return
        if duration > 0:
            entry.duration = float(duration)
        if not self.remember_position:
            entry.position = 0.0
        elif should_store_resume(float(position), entry.duration):
            entry.position = float(position)
        elif is_near_end(float(position), entry.duration):
            entry.position = 0.0
        entry.last_played_at = _now_iso()

    def clear_resume(self, path: str | Path) -> None:
        entry = self._entries.get(_norm(path))
        if entry is not None:
            entry.position = 0.0

    def clear_all(self) -> None:
        """清空历史与断点（"清空播放记录"菜单用）。"""
        self._entries.clear()
        self._recent.clear()

    def prune_missing(self) -> int:
        """剔除文件已不存在的条目，返回删除数量。"""
        missing = [key for key, entry in self._entries.items() if not Path(entry.path).exists()]
        for key in missing:
            self._entries.pop(key, None)
        if missing:
            existing = {_norm(p) for p in self._recent if Path(p).exists()}
            self._recent = [p for p in self._recent if _norm(p) in existing]
        return len(missing)

    # ---- 内部 -----------------------------------------------------------
    def _push_recent(self, path: str) -> None:
        """去重前置、限 20 条（旧 ``push_recent`` 语义）。"""
        key = _norm(path)
        self._recent = [p for p in self._recent if _norm(p) != key]
        self._recent.insert(0, path)
        del self._recent[MAX_RECENT_FILES:]

    def _evict(self) -> None:
        if len(self._entries) <= self.max_entries:
            return
        ordered = self._sorted_entries()
        keep = ordered[: max(0, self.max_entries - EVICT_DROP)]
        self._entries = {_norm(entry.path): entry for entry in keep}
