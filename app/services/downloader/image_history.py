"""图片下载历史（JSON，原子写，纯 Python 零 Qt）。

落地位置：``%LOCALAPPDATA%\\UnifiedMedia\\history\\images.json``
（经 :func:`app.bootstrap.paths.resolve_paths` 解析，尊重 ``UNIFIEDMEDIA_HOME`` 覆盖）。

存储格式（version 1）::

    {
      "version": 1,
      "entries": {
        "https://example.com/a.jpg": {
          "path": "D:/downloads/作品A/01.jpg",
          "bytes": 123456,
          "sha256": "…64位…",
          "time": 1762300000.0
        }
      },
      "hashes": {"…sha256…": "https://example.com/a.jpg"}
    }

用途：
1. **URL 去重**——同一个链接不重复下载；
2. **内容去重**——同一张图换了 URL（CDN 多域名 / 不同尺寸参数）也认得出；
3. 服务重启后仍生效（这就是"图片下载历史"）。

设计来源：旧项目 `image_downloader.ImageHistory`（`works`/`urls`/`hashes` 三索引）。
这里简化为 ``entries`` + ``hashes`` 两索引：本次迁移只做单链接级去重，
"作品文件夹归属"这类多级索引留待后续（见报告"未实现项"）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

HISTORY_FILE_NAME: str = "images.json"
HISTORY_VERSION: int = 1


def default_history_path() -> Path:
    """默认历史文件路径（%LOCALAPPDATA%\\UnifiedMedia\\history\\images.json）。"""
    from app.bootstrap.paths import resolve_paths

    return resolve_paths().history_dir / HISTORY_FILE_NAME


class ImageHistory:
    """图片下载历史（线程安全 + 原子写）。

    Args:
        path: 历史文件路径；``None`` 走 :func:`default_history_path`。
        autosave: 每次 ``record()`` 后立即落盘（默认关；``run_batch`` 收尾统一保存）。
    """

    def __init__(self, path: str | Path | None = None, *, autosave: bool = False) -> None:
        self._path = Path(path) if path is not None else default_history_path()
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._hashes: dict[str, str] = {}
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

    # ---- 查询 -----------------------------------------------------------
    def has_url(self, url: str) -> bool:
        """该 URL 是否已下载过（且本地文件仍在）。"""
        return self.path_for(url) is not None

    def has_hash(self, digest: str) -> bool:
        """该内容 hash 是否已存在（且本地文件仍在）。"""
        if not digest:
            return False
        with self._lock:
            url = self._hashes.get(digest)
        if url is None:
            return False
        return self.path_for(url) is not None

    def path_for(self, url: str) -> Path | None:
        """返回该 URL 的本地路径；记录存在但文件已被删则自愈清除并返回 None。"""
        with self._lock:
            record = self._entries.get(url)
            if not isinstance(record, dict):
                return None
            raw = str(record.get("path") or "")
        if not raw:
            return None
        path = Path(raw)
        if path.is_file():
            return path
        # 自愈：用户手动删了文件 → 记录失效，下次重新下载
        with self._lock:
            self._entries.pop(url, None)
            digest = str(record.get("sha256") or "")
            if digest and self._hashes.get(digest) == url:
                self._hashes.pop(digest, None)
            self._dirty = True
        return None

    def path_for_hash(self, digest: str) -> Path | None:
        """按内容 hash 反查本地路径（同内容不同 URL 时用）。"""
        if not digest:
            return None
        with self._lock:
            url = self._hashes.get(str(digest))
        if url is None:
            return None
        return self.path_for(url)

    def entries(self) -> list[dict[str, Any]]:
        """全部记录（按写入顺序），供 UI/统计使用。"""
        with self._lock:
            return [
                {"url": url, **record}
                for url, record in self._entries.items()
                if isinstance(record, dict)
            ]

    # ---- 写入 -----------------------------------------------------------
    def record(
        self,
        url: str,
        path: str | Path,
        size: int = 0,
        sha256: str = "",
        *,
        timestamp: float | None = None,
    ) -> None:
        """登记一次成功下载（同 URL 覆盖旧记录）。"""
        if not url:
            return
        entry = {
            "path": str(Path(path)),
            "bytes": int(size),
            "sha256": str(sha256 or ""),
            "time": float(timestamp if timestamp is not None else time.time()),
        }
        with self._lock:
            self._entries[url] = entry
            if sha256:
                self._hashes[str(sha256)] = url
            self._dirty = True
            should_save = self._autosave
        if should_save:
            self.save()

    def save(self) -> bool:
        """原子落盘（同目录临时文件 + ``os.replace``）。返回是否成功。"""
        with self._lock:
            payload = {
                "version": HISTORY_VERSION,
                "entries": dict(self._entries),
                "hashes": dict(self._hashes),
            }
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
            return False

    def clear(self) -> None:
        """清空内存记录（不自动落盘；测试用）。"""
        with self._lock:
            self._entries.clear()
            self._hashes.clear()
            self._dirty = True

    # ---- 加载 -----------------------------------------------------------
    def _load(self) -> None:
        """读盘；损坏/缺失一律当作空历史（绝不因为历史坏了就下载不了）。"""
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
        hashes = data.get("hashes")
        with self._lock:
            if isinstance(entries, dict):
                self._entries = {
                    str(url): record
                    for url, record in entries.items()
                    if isinstance(record, dict)
                }
            if isinstance(hashes, dict):
                self._hashes = {
                    str(digest): str(url) for digest, url in hashes.items()
                }
            self._dirty = False
