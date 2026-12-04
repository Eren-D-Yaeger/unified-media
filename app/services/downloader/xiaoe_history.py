"""小鹅通课程下载历史（JSON，原子写，纯 Python 零 Qt）。

落地位置：``%LOCALAPPDATA%\\UnifiedMedia\\history\\xiaoe_history.json``
（经 :func:`app.bootstrap.paths.resolve_paths` 解析，尊重 ``UNIFIEDMEDIA_HOME`` 覆盖）。

存储格式（version 1）::

    {
      "version": 1,
      "entries": {
        "v_1": {
          "file": "03.第3讲.mp4",
          "folder": "D:/课程/测试课程/第一章",
          "path": "D:/课程/测试课程/第一章/03.第3讲.mp4",
          "size": 12345678,
          "at": "2026-11-06 10:00:00"
        }
      }
    }

为什么按 ``resource_id`` 而不是 URL：小鹅通的播放地址带时效签名、每次都变，
URL 不能当主键；``resource_id`` 是小节在平台上的稳定标识（旧实现同口径）。

为什么与媒体库并存：媒体库按 path/URL 记账，没有"这一小节下过没有"的语义；
历史文件是**小节粒度**的快速判据。两者都写（见 XIAOE_MIGRATION.md §11.3）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

HISTORY_FILE_NAME: str = "xiaoe_history.json"
HISTORY_VERSION: int = 1


def default_history_path() -> Path:
    """默认历史文件路径（%LOCALAPPDATA%\\UnifiedMedia\\history\\xiaoe_history.json）。"""
    from app.bootstrap.paths import resolve_paths

    return resolve_paths().history_dir / HISTORY_FILE_NAME


def _now_text(timestamp: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp if timestamp else time.time()))


class XiaoeHistory:
    """课程小节下载历史（线程安全 + 原子写）。

    Args:
        path: 历史文件路径；``None`` 走 :func:`default_history_path`。
        autosave: 每次 ``record()`` 后立即落盘（批量收尾时统一 ``save()`` 更省 IO）。
    """

    def __init__(self, path: str | Path | None = None, *, autosave: bool = True) -> None:
        self._path = Path(path) if path is not None else default_history_path()
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._autosave = autosave
        self._dirty = False
        self._load()

    # ---- 只读属性 -------------------------------------------------------
    @property
    def path(self) -> Path:
        return self._path

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def entries(self) -> list[dict[str, Any]]:
        """全部记录（按写入顺序），供 UI/统计使用。"""
        with self._lock:
            return [{"resource_id": key, **record} for key, record in self._entries.items()]

    # ---- 查询（三态）----------------------------------------------------
    def lookup(self, resource_id: str) -> Path | None:
        """返回已下载的本地路径；**记录在但文件被删**时自愈清除并返回 ``None``。"""
        key = str(resource_id or "")
        if not key:
            return None
        with self._lock:
            record = self._entries.get(key)
            if not isinstance(record, dict):
                return None
            raw = str(record.get("path") or "")
            if not raw:
                folder = str(record.get("folder") or "")
                name = str(record.get("file") or "")
                raw = str(Path(folder) / name) if folder and name else ""
        if not raw:
            return None
        path = Path(raw)
        if path.is_file():
            return path
        # 自愈：用户手工删了文件 → 记录失效，下次重新下载
        with self._lock:
            self._entries.pop(key, None)
            self._dirty = True
        return None

    def has(self, resource_id: str) -> bool:
        """该小节是否已下载过（且本地文件仍在）。"""
        return self.lookup(resource_id) is not None

    # ---- 写入 -----------------------------------------------------------
    def record(
        self,
        resource_id: str,
        path: str | Path,
        *,
        size: int = 0,
        timestamp: float | None = None,
    ) -> None:
        """登记一次成功下载（同一 ``resource_id`` 覆盖旧记录）。"""
        key = str(resource_id or "")
        if not key:
            return
        target = Path(path)
        if size <= 0:
            try:
                size = target.stat().st_size
            except OSError:
                size = 0
        entry = {
            "file": target.name,
            "folder": str(target.parent),
            "path": str(target),
            "size": int(size),
            "at": _now_text(timestamp),
            "time": float(timestamp if timestamp is not None else time.time()),
        }
        with self._lock:
            self._entries[key] = entry
            self._dirty = True
            should_save = self._autosave
        if should_save:
            self.save()

    def save(self) -> bool:
        """原子落盘（同目录临时文件 + ``os.replace``）。返回是否成功。"""
        with self._lock:
            payload = {"version": HISTORY_VERSION, "entries": dict(self._entries)}
            target = self._path
            self._dirty = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".tmp")
            text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            return True
        except OSError:
            # 写历史失败绝不能让下载失败（与旧实现一致：静默吞掉 IO 错误）
            return False

    def clear(self) -> None:
        """清空内存记录（不自动落盘；测试用）。"""
        with self._lock:
            self._entries.clear()
            self._dirty = True

    # ---- 加载 -----------------------------------------------------------
    def _load(self) -> None:
        """读盘；损坏/缺失一律当作空历史。"""
        try:
            raw = self._path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        entries = data.get("entries")
        with self._lock:
            if isinstance(entries, dict):
                self._entries = {
                    str(key): record for key, record in entries.items() if isinstance(record, dict)
                }
            self._dirty = False
