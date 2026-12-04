"""媒体库服务（SQLite，零 Qt 依赖，线程安全）。

设计要点：
- **SQLite + WAL**：下载 worker 线程写入、UI 线程读取，必须允许并发；
  每个线程各自持有连接（`threading.local`），并用 `busy_timeout` + 短事务避免长锁；
- **路径键**：`os.path.normcase(os.path.abspath(...))` 作为唯一键，避免同一文件重复入库；
- **重复下载同一 URL 合并**：按 `source_url` 查已有条目 → 更新而不是新增；
- **状态同步**：`refresh_status()` 扫描实体文件，缺失标 `missing`，支持 `relocate()`；
- **播放进度回写**：`record_playback()` 写 `play_position_ms` / `last_played_at`，
  断点续播从这里读（与播放器自己的 JSON 断点并行，互不依赖）。

表结构见 `SCHEMA_VERSION` / `_MIGRATIONS`；迁移按版本号顺序执行，失败即回滚。
"""

from __future__ import annotations

import logging
import os
import gc
import shutil
import sqlite3
import threading
import time as _time
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION: int = 1

ORIGIN_VIDEO: str = "video"
ORIGIN_IMAGE: str = "image"
ORIGIN_COURSE: str = "course"
ORIGIN_MANUAL: str = "manual"
ORIGINS: tuple[str, ...] = (ORIGIN_VIDEO, ORIGIN_IMAGE, ORIGIN_COURSE, ORIGIN_MANUAL)

STATUS_AVAILABLE: str = "available"
STATUS_MISSING: str = "missing"
STATUS_RELOCATED: str = "relocated"
STATUSES: tuple[str, ...] = (STATUS_AVAILABLE, STATUS_MISSING, STATUS_RELOCATED)

_MIGRATIONS: dict[int, list[str]] = {
    1: [
        """
        CREATE TABLE IF NOT EXISTS media_items (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            path            TEXT NOT NULL,
            path_key        TEXT NOT NULL UNIQUE,
            size            INTEGER NOT NULL DEFAULT 0,
            duration_ms     INTEGER NOT NULL DEFAULT 0,
            title           TEXT NOT NULL DEFAULT '',
            source_url      TEXT NOT NULL DEFAULT '',
            origin          TEXT NOT NULL DEFAULT 'video',
            download_task_id TEXT NOT NULL DEFAULT '',
            added_at        TEXT NOT NULL,
            last_played_at  TEXT NOT NULL DEFAULT '',
            play_position_ms INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL DEFAULT 'available'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_media_source ON media_items(source_url)",
        "CREATE INDEX IF NOT EXISTS idx_media_status ON media_items(status)",
        "CREATE INDEX IF NOT EXISTS idx_media_added ON media_items(added_at)",
    ],
}


def norm_path(path: str | Path) -> str:
    """统一路径键（Windows 大小写不敏感 + 绝对路径）。"""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


@dataclass
class MediaItem:
    """一条媒体条目。"""

    path: str
    title: str = ""
    size: int = 0
    duration_ms: int = 0
    source_url: str = ""
    origin: str = ORIGIN_VIDEO
    download_task_id: str = ""
    added_at: str = ""
    last_played_at: str = ""
    play_position_ms: int = 0
    status: str = STATUS_AVAILABLE
    item_id: int = 0

    @property
    def path_key(self) -> str:
        return norm_path(self.path)

    @property
    def duration_seconds(self) -> float:
        return self.duration_ms / 1000.0

    @property
    def play_position_seconds(self) -> float:
        return self.play_position_ms / 1000.0

    @property
    def size_mb(self) -> float:
        return self.size / (1024 * 1024)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.item_id,
            "path": self.path,
            "title": self.title,
            "size": self.size,
            "duration_ms": self.duration_ms,
            "source_url": self.source_url,
            "origin": self.origin,
            "download_task_id": self.download_task_id,
            "added_at": self.added_at,
            "last_played_at": self.last_played_at,
            "play_position_ms": self.play_position_ms,
            "status": self.status,
        }


class MediaLibraryService:
    """媒体库（SQLite）。

    Args:
        db_path: 数据库路径；``":memory:"`` 可用于测试（但线程间不共享，测试请用临时文件）。
    """

    def __init__(self, db_path: str | Path) -> None:
        self._logger = logging.getLogger("unifiedmedia.library")
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        #: 发生降级重建时的说明（UI 用它弹 toast；正常启动为 None）
        self.recovery_note: str | None = None
        try:
            self._init_db()
            self._check_integrity()
        except sqlite3.DatabaseError as exc:
            # QA S1：分发后必然遇到（断电/非法关机/WAL 损坏）。
            # 策略：备份坏库 → 新建空库 → 记 WARN → 让 UI 告知用户（不静默丢数据）。
            self._recover_corrupt_database(exc)
        # 启动时做一次 WAL checkpoint（把 -wal 收进主库，减少半写风险）
        try:
            self._connect().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            self._logger.debug("启动 WAL checkpoint 失败", exc_info=True)

    # ---- 连接与迁移 -----------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=8000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _init_db(self) -> None:
        with self._write_lock:
            conn = self._connect()
            conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL)")
            row = conn.execute("SELECT version FROM schema_meta").fetchone()
            current = int(row["version"]) if row else 0
            if not row:
                conn.execute("INSERT INTO schema_meta(version) VALUES (0)")
            for version in range(current + 1, SCHEMA_VERSION + 1):
                statements = _MIGRATIONS.get(version, [])
                try:
                    conn.execute("BEGIN")
                    for statement in statements:
                        conn.execute(statement)
                    conn.execute("UPDATE schema_meta SET version = ?", (version,))
                    conn.execute("COMMIT")
                    self._logger.info("媒体库迁移到 v%d", version)
                except sqlite3.Error:
                    conn.execute("ROLLBACK")
                    self._logger.exception("媒体库迁移失败：v%d", version)
                    raise

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._local.conn = None

    # ---- 写入 -----------------------------------------------------------
    def upsert(
        self,
        path: str | Path,
        *,
        title: str = "",
        size: int = 0,
        duration_ms: int = 0,
        source_url: str = "",
        origin: str = ORIGIN_VIDEO,
        download_task_id: str = "",
    ) -> MediaItem:
        """插入或更新一条媒体（按路径键去重；同 URL 合并到已有条目）。

        冲突策略：命中已有条目、但**传入的 ``source_url`` 与库里那条不同**时，
        认为"后到的这本账记错了"，保留原有的 title / source_url / origin /
        download_task_id，只刷新物理事实（path / size / duration / status），
        并落一条 WARNING。见 1.5.1 的 final_path 错配事故。
        """
        text_path = str(path)
        key = norm_path(path)
        if origin not in ORIGINS:
            origin = ORIGIN_VIDEO

        with self._write_lock:
            conn = self._connect()
            existing = conn.execute("SELECT * FROM media_items WHERE path_key = ?", (key,)).fetchone()
            if existing is None and source_url:
                existing = conn.execute(
                    "SELECT * FROM media_items WHERE source_url = ? ORDER BY id LIMIT 1", (source_url,)
                ).fetchone()

            if existing is None:
                conn.execute(
                    """INSERT INTO media_items
                       (path, path_key, size, duration_ms, title, source_url, origin,
                        download_task_id, added_at, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (text_path, key, int(size), int(duration_ms), title, source_url, origin,
                     download_task_id, _now_iso(), STATUS_AVAILABLE),
                )
                item_id = int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            else:
                item_id = int(existing["id"])
                # ★ 1.5.1 final_path 错配事故的收口：同一个 path_key 只可能是同一个
                #   物理文件，此时"又是另一个 source_url / 标题"说明**后到的这本账记错了**
                #   （下载任务把别人的文件认领成自己的）。以先入者为准，不让一条记录被
                #   另一个视频的标题/地址顶掉；物理事实（size/duration/status）照常刷新。
                existing_url = str(existing["source_url"] or "").strip()
                incoming_url = str(source_url or "").strip()
                keep_owner = bool(existing_url) and bool(incoming_url) and existing_url != incoming_url
                if keep_owner:
                    self._logger.warning(
                        "媒体库忽略来源冲突：path=%s 保留 title=%r source_url=%s，"
                        "拒绝覆盖为 title=%r source_url=%s",
                        text_path, existing["title"], existing_url, title, incoming_url,
                    )
                conn.execute(
                    """UPDATE media_items SET path = ?, path_key = ?, size = ?, title = ?,
                       source_url = ?, origin = ?, download_task_id = ?,
                       duration_ms = CASE WHEN ? > 0 THEN ? ELSE duration_ms END,
                       status = ?
                       WHERE id = ?""",
                    (text_path, key, int(size or existing["size"]),
                     existing["title"] if keep_owner else (title or existing["title"]),
                     existing["source_url"] if keep_owner else (source_url or existing["source_url"]),
                     existing["origin"] if keep_owner else origin,
                     existing["download_task_id"] if keep_owner else (
                         download_task_id or existing["download_task_id"]),
                     int(duration_ms), int(duration_ms), STATUS_AVAILABLE, item_id),
                )
        item = self.get(item_id)
        assert item is not None
        return item

    def record_playback(self, path: str | Path, position_seconds: float, duration_seconds: float = 0.0) -> None:
        """回写播放进度（节流由调用方负责）。"""
        key = norm_path(path)
        position_ms = max(0, int(position_seconds * 1000))
        duration_ms = max(0, int(duration_seconds * 1000))
        with self._write_lock:
            conn = self._connect()
            conn.execute(
                """UPDATE media_items
                   SET play_position_ms = ?, last_played_at = ?,
                       duration_ms = CASE WHEN ? > 0 THEN ? ELSE duration_ms END
                   WHERE path_key = ?""",
                (position_ms, _now_iso(), duration_ms, duration_ms, key),
            )

    def delete(self, item_id: int) -> bool:
        with self._write_lock:
            conn = self._connect()
            cursor = conn.execute("DELETE FROM media_items WHERE id = ?", (int(item_id),))
            return cursor.rowcount > 0

    # ---- 查询 -----------------------------------------------------------
    def get(self, item_id: int) -> MediaItem | None:
        conn = self._connect()
        row = conn.execute("SELECT * FROM media_items WHERE id = ?", (int(item_id),)).fetchone()
        return self._row_to_item(row) if row else None

    def find_by_path(self, path: str | Path) -> MediaItem | None:
        conn = self._connect()
        row = conn.execute("SELECT * FROM media_items WHERE path_key = ?", (norm_path(path),)).fetchone()
        return self._row_to_item(row) if row else None

    def find_by_url(self, source_url: str) -> MediaItem | None:
        if not source_url:
            return None
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM media_items WHERE source_url = ? ORDER BY id DESC LIMIT 1", (source_url,)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def list_items(
        self,
        *,
        search: str = "",
        origin: str = "",
        status: str = "",
        limit: int = 500,
    ) -> list[MediaItem]:
        """按标题/路径搜索 + 类型/状态筛选，最新入库在前。"""
        clauses: list[str] = []
        params: list[Any] = []
        if search:
            clauses.append("(title LIKE ? OR path LIKE ?)")
            params += [f"%{search}%", f"%{search}%"]
        if origin and origin in ORIGINS:
            clauses.append("origin = ?")
            params.append(origin)
        if status and status in STATUSES:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM media_items {where} ORDER BY added_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        conn = self._connect()
        return [self._row_to_item(row) for row in conn.execute(sql, params).fetchall()]

    def count(self) -> int:
        conn = self._connect()
        return int(conn.execute("SELECT COUNT(*) AS c FROM media_items").fetchone()["c"])

    def get_resume_seconds(self, path: str | Path) -> float | None:
        """从媒体库恢复断点（<5s 或距结尾 <10s 视为无断点）。"""
        item = self.find_by_path(path)
        if item is None or item.play_position_ms <= 0:
            return None
        position = item.play_position_ms / 1000.0
        duration = item.duration_ms / 1000.0
        if position < 5.0:
            return None
        if duration > 0 and position > duration - 10.0:
            return None
        return position

    # ---- 状态同步 -------------------------------------------------------
    def refresh_status(self) -> int:
        """扫描所有条目，文件不存在的标 ``missing``，恢复的标 ``available``；返回变化条数。"""
        changed = 0
        with self._write_lock:
            conn = self._connect()
            rows = conn.execute("SELECT id, path, size, status FROM media_items").fetchall()
            for row in rows:
                path = Path(str(row["path"]))
                exists = path.is_file()
                if not exists:
                    new_status = STATUS_MISSING
                    new_size = int(row["size"])
                else:
                    new_status = STATUS_AVAILABLE if row["status"] != STATUS_RELOCATED else STATUS_RELOCATED
                    try:
                        new_size = path.stat().st_size
                    except OSError:
                        new_size = int(row["size"])
                if new_status != row["status"] or new_size != int(row["size"]):
                    conn.execute(
                        "UPDATE media_items SET status = ?, size = ? WHERE id = ?",
                        (new_status, new_size, int(row["id"])),
                    )
                    changed += 1
        return changed

    def relocate(self, item_id: int, new_path: str | Path) -> MediaItem | None:
        """重新定位：文件被移动后更新路径并保留播放进度。"""
        target = Path(new_path)
        if not target.is_file():
            self._logger.warning("重新定位失败，目标不存在：%s", target)
            return None
        with self._write_lock:
            conn = self._connect()
            try:
                size = target.stat().st_size
            except OSError:
                size = 0
            conn.execute(
                "UPDATE media_items SET path = ?, path_key = ?, size = ?, status = ? WHERE id = ?",
                (str(target), norm_path(target), size, STATUS_RELOCATED, int(item_id)),
            )
        return self.get(item_id)

    # ---- 下载联动 -------------------------------------------------------
    def add_from_download(
        self,
        *,
        final_path: str | Path,
        source_url: str = "",
        origin: str = ORIGIN_VIDEO,
        title: str = "",
        task_id: str = "",
        duration_ms: int = 0,
    ) -> MediaItem | None:
        """下载完成入库。**只接受已存在文件**（防止把中间产物/半截文件写进库）。"""
        path = Path(final_path)
        if not path.is_file():
            self._logger.warning("拒绝入库：文件不存在 %s", path)
            return None
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return self.upsert(
            path,
            title=title or path.stem,
            size=size,
            duration_ms=duration_ms,
            source_url=source_url,
            origin=origin,
            download_task_id=task_id,
        )

    def on_download_completed(self, payload: dict[str, Any]) -> MediaItem | None:
        """供 EventBus 订阅：``download.completed`` 的负载 → 入库。

        ★ G1：``origin`` 必须**原样透传**（以前只认 image，其余一律写成 video，
        导致 ``ORIGIN_COURSE`` 永远落不了库）。
        """
        final_path = str(payload.get("final_path") or "")
        if not final_path:
            return None
        origin = str(payload.get("origin") or "")
        if origin not in ORIGINS:
            origin = ORIGIN_VIDEO
        return self.add_from_download(
            final_path=final_path,
            source_url=str(payload.get("url") or ""),
            origin=origin,
            title=str(payload.get("title") or ""),
            task_id=str(payload.get("task_id") or ""),
        )

    # ---- 内部 -----------------------------------------------------------
    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MediaItem:
        return MediaItem(
            item_id=int(row["id"]),
            path=str(row["path"]),
            title=str(row["title"]),
            size=int(row["size"]),
            duration_ms=int(row["duration_ms"]),
            source_url=str(row["source_url"]),
            origin=str(row["origin"]),
            download_task_id=str(row["download_task_id"]),
            added_at=str(row["added_at"]),
            last_played_at=str(row["last_played_at"]),
            play_position_ms=int(row["play_position_ms"]),
            status=str(row["status"]),
        )

    # ---- 损坏降级（QA S1）------------------------------------------------
    def _check_integrity(self) -> None:
        """轻量完整性检查；坏库抛 ``sqlite3.DatabaseError``。"""
        conn = self._connect()
        row = conn.execute("PRAGMA quick_check").fetchone()
        result = str(row[0]) if row is not None else "unknown"
        if result.lower() != "ok":
            raise sqlite3.DatabaseError(f"媒体库完整性检查失败：{result}")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()

    def _recover_corrupt_database(self, exc: BaseException) -> None:
        """把坏库改名备份，然后新建空库。"""
        stamp = _time.strftime("%Y%m%d-%H%M%S")
        backup = f"{self.db_path}.corrupt-{stamp}"
        self._logger.warning("媒体库损坏，准备降级重建：%s（原因：%s）", backup, exc)

        # 关掉本线程连接（并催一次 GC 释放语句缓存）后再动文件
        self.close()
        gc.collect()

        backup_failed: list[str] = []
        for suffix in ("", "-wal", "-shm"):
            source = Path(f"{self.db_path}{suffix}")
            if not source.exists():
                continue
            target = Path(f"{backup}{suffix}")
            if not self._move_with_retry(source, target):
                backup_failed.append(str(source))

        self._local = threading.local()
        rebuilt = False
        try:
            self._init_db()
            self._check_integrity()
            rebuilt = True
        except sqlite3.DatabaseError:
            rebuilt = False

        if not rebuilt:
            # 坏库文件删不掉（被占用）→ 换一个新库文件，保证程序可用
            alt = str(Path(self.db_path).with_name("library.recovered.db"))
            self._logger.warning("原库无法删除，改用新库文件：%s", alt)
            self.db_path = alt
            self._local = threading.local()
            try:
                self._init_db()
                self._check_integrity()
                self.recovery_note = (
                    f"媒体库文件损坏，已重建；原库已备份为 {Path(backup).name}，"
                    f"但因文件被占用未删除，当前使用新库 library.recovered.db"
                )
                self._logger.warning(self.recovery_note)
                return
            except sqlite3.DatabaseError:
                # 极端情况（目录不可写/磁盘满）：退化成内存库，不阻断启动
                self._logger.exception("重建媒体库仍失败，降级为内存库")
                self.db_path = ":memory:"
                self._local = threading.local()
                self._init_db()
                self.recovery_note = (
                    f"媒体库无法写入（{exc}），本次运行使用临时内存库，重启后数据不保留。"
                    f"原库路径：{self.db_path}"
                )
                return

        self.recovery_note = f"媒体库文件损坏，已重建；原库已备份为 {Path(backup).name}"
        self._logger.warning(self.recovery_note)

    def _move_with_retry(self, source: Path, target: Path, *, attempts: int = 3) -> bool:
        """把坏库挪走：先 rename（含 200ms×3 重试），失败退化为 copy2+unlink。

        Windows 上"文件被占用"极常见（杀软扫描、另一个句柄未释放），
        rename 需要独占，而 copy2 不需要——所以必须留这条退路（QA S1）。
        """
        for attempt in range(attempts):
            try:
                source.replace(target)
                return True
            except OSError:
                _time.sleep(0.2 * (attempt + 1))
        # 退化：复制再删原文件
        try:
            shutil.copy2(source, target)
            self._logger.warning("改名失败，已改用复制备份：%s -> %s", source, target)
        except OSError:
            self._logger.exception("复制备份也失败：%s", source)
            return False
        try:
            source.unlink()
        except OSError:
            self._logger.warning("原库暂时删不掉（稍后可手工删除）：%s", source)
        return True
