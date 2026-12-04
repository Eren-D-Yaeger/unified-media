"""主页批量下载的「批次」层（纯 Python，零 Qt）。

职责：
- 把 :class:`~app.services.downloader.profile_scanner.MediaEntry` 清单转成 N 个
  下载任务，提交给现有 :class:`~app.services.downloader.download_service.DownloaderService`
  （**不重写下载逻辑**：并发、重试、最终路径三重保险全部复用）；
- 维护批次概念：批次 id / 总条数 / 成功 / 失败 / 取消计数 / 整批取消；
- 批次状态落 ``%LOCALAPPDATA%\\UnifiedMedia\\history\\batches.json``（原子写）。

与旧项目 ``profile_batch.py`` 的差异（有意为之）：

============  =========================================  ============================
旧项目          本实现                                       理由
============  =========================================  ============================
一个批次一个 JSON  一个 ``batches.json`` 存全部批次          交接要求就是单文件；也便于
                                                           UI 一次读完显示"最近批次"
自己管 worker    复用 ``DownloaderService`` 的队列/线程       不重复实现并发、取消、重试
状态由 worker 推  状态从 ``DownloaderService.task()`` 回读     取消态没有回调，回读才准
============  =========================================  ============================

批次断点恢复（1.5.3 移植，对齐上游 ``BatchRecovery`` / ``find_unfinished`` /
``looks_abandoned`` / 心跳 / ``prune``）：

- 每个条目状态在任务结束时**立即落盘**，所以进程被硬杀后 ``batches.json`` 里
  留下的 ``status=running`` 本身就是断点记录；
- ``last_heartbeat`` 在运行期定期刷新（:class:`ProfileBatchManager` 的后台心跳
  线程），据此把「真的死了」和「同一个应用里还在跑」分开——
  :func:`looks_abandoned` 只判后者，不做任何 IO；
- 恢复时用 :func:`resume_plan` 算出**只剩哪些条目要跑**，已 ``completed`` 的
  一律不进新批次（不重复下载），新批次用 ``parent_batch_id`` 指回原批次，
  原批次写 ``recovered_to`` 后不再出现在恢复列表里。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from app.bootstrap.paths import resolve_paths
from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadKind, DownloadOptions, DownloadTask, TaskState
from app.services.downloader.profile_scanner import MediaEntry, profile_slug

__all__ = [
    "ABANDON_AFTER_SECONDS",
    "BATCHES_FILE_NAME",
    "Batch",
    "BatchItem",
    "BatchStatus",
    "BatchStore",
    "HEARTBEAT_INTERVAL_SECONDS",
    "PRUNE_MAX_AGE_DAYS",
    "ProfileBatchManager",
    "RECOVERY_ABANDONED",
    "RECOVERY_FINISHED",
    "RECOVERY_INTERRUPTED",
    "RECOVERY_RUNNING",
    "ResumePlan",
    "UnfinishedBatch",
    "classify_error",
    "default_batches_path",
    "find_unfinished",
    "heartbeat_age_seconds",
    "looks_abandoned",
    "resume_plan",
]


#: 批次状态文件名（落在 ``%LOCALAPPDATA%\UnifiedMedia\history\`` 下）
BATCHES_FILE_NAME: str = "batches.json"

#: 保留的批次数（超出按更新时间淘汰最旧的）
MAX_KEPT_BATCHES: int = 50

#: 超过这个时长没有心跳 → 判定为「进程已死，批次可恢复」（秒，10 分钟）。
#:
#: 上游取 120s（它每个作品都刷心跳，最长的单作品下载很少超过 2 分钟）；
#: 本项目的下载任务可能是一条 2 小时的长视频，心跳线程每 15s 刷一次，
#: 所以真正能区分「死了」和「在跑」的余量不需要那么紧。取 10 分钟是
#: 「宁可晚一点提示恢复，也不要误报一个正在跑的批次」。
ABANDON_AFTER_SECONDS: float = 600.0

#: 心跳写盘间隔（秒）：心跳先把内存里的时间戳推进，超过这个间隔才落盘，
#: 避免每秒写一次 JSON（``batches.json`` 是整文件重写）。
HEARTBEAT_INTERVAL_SECONDS: float = 15.0

#: ``prune`` 的默认保留天数：超过这个天数且已终结的批次记录才会被清掉。
PRUNE_MAX_AGE_DAYS: float = 30.0

#: 恢复列表里区分四类候选（与上游 ``UnfinishedBatch.stale`` 同语义，但显式化）
RECOVERY_RUNNING = "running"          # 心跳仍新鲜：可能正在别处跑，不给点
RECOVERY_INTERRUPTED = "interrupted"  # 状态未终结但心跳过期：典型中断现场
RECOVERY_ABANDONED = "abandoned"      # 心跳长时间无更新：疑似异常终止
RECOVERY_FINISHED = "finished"        # 已收尾但没跑完（partial / failed / cancelled）

TIME_FORMAT: str = "%Y-%m-%d %H:%M:%S"

#: 失败原因写入 JSON 时的最大长度
REASON_LIMIT: int = 500

# 错误分类：只用于「这批失败大致是什么性质」的统计，原始错误完整保留
_ERROR_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("auth", ("401", "403", "unauthorized", "login required", "sign in to confirm",
              "confirm you're not a bot", "members-only", "cookie", "登录")),
    ("rate_limited", ("429", "too many requests", "rate limit", "rate-limit")),
    ("network", ("timed out", "timeout", "tls", "ssl", "connection reset", "connection refused",
                 "proxy", "empty reply", "unexpected eof", "getaddrinfo", "network is unreachable")),
    ("not_found", ("404", "not found", "does not exist", "unavailable", "已被删除")),
    ("no_video", ("no video formats found", "no formats found")),
    ("cancelled", ("已取消", "cancelled", "canceled")),
)


def classify_error(text: str) -> str:
    """把错误文本归类成短标签（``auth`` / ``network`` / ``cancelled`` …）。"""
    lowered = str(text or "").casefold()
    if not lowered.strip():
        return "unknown"
    for name, needles in _ERROR_CATEGORIES:
        if any(needle in lowered for needle in needles):
            return name
    return "unknown"


def _now_text() -> str:
    return time.strftime(TIME_FORMAT)


def _parse_text(text: str) -> float | None:
    """``TIME_FORMAT`` 文本 → epoch 秒；解析不了返回 ``None``。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return time.mktime(time.strptime(raw, TIME_FORMAT))
    except (ValueError, OverflowError):
        return None


def heartbeat_age_seconds(batch: "Batch", now: float | None = None) -> float:
    """距最后一次心跳的秒数；没有心跳时回落到 ``updated_at`` / ``created_at``。

    解析不了任何时间戳时返回 ``inf``（**当作已废弃**：宁可让用户看到一条
    可恢复记录，也不要因为时间格式坏掉而让中断的批次永远消失）。
    """
    stamp = getattr(batch, "last_heartbeat", "") or batch.updated_at or batch.created_at
    moment = _parse_text(stamp)
    if moment is None:
        return float("inf")
    current = time.time() if now is None else float(now)
    return max(0.0, current - moment)


def looks_abandoned(
    batch: "Batch",
    now: float | None = None,
    threshold: float = ABANDON_AFTER_SECONDS,
) -> bool:
    """批次自称还在进行、但心跳已经过期 → 判定为异常中断的现场。

    与上游 ``ProfileBatch.looks_abandoned`` 的差异：上游还带一个
    ``worker_alive`` 参数（它自己管 worker 线程，能直接问到）；本项目的
    worker 在 ``DownloaderService`` 里，服务层不该反向依赖下载服务的内部
    线程状态，所以只看心跳——心跳由 :class:`ProfileBatchManager` 的运行期
    线程负责刷新，进程一死就自然停止，这已经足够区分「死了」与「在跑」。

    已终结（completed / partial / failed / cancelled）的批次**永远**不算
    abandoned：它们不需要恢复。
    """
    if not BatchStatus.is_active(batch.status):
        return False
    return heartbeat_age_seconds(batch, now) > max(0.0, float(threshold))


def default_batches_path() -> Path:
    """``%LOCALAPPDATA%\\UnifiedMedia\\history\\batches.json``（可被 ``UNIFIEDMEDIA_HOME`` 覆盖）。"""
    return resolve_paths().history_dir / BATCHES_FILE_NAME


class BatchStatus:
    """批次状态（字符串常量，便于直接写 JSON）。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"          # 有成功也有失败
    FAILED = "failed"            # 全部失败
    CANCELLED = "cancelled"      # 用户取消

    ACTIVE = (PENDING, RUNNING)
    TERMINAL = (COMPLETED, PARTIAL, FAILED, CANCELLED)

    LABELS = {
        PENDING: "待开始",
        RUNNING: "进行中",
        COMPLETED: "全部成功",
        PARTIAL: "部分失败",
        FAILED: "全部失败",
        CANCELLED: "已取消",
    }

    @classmethod
    def label(cls, status: str) -> str:
        return cls.LABELS.get(status, str(status or "未知"))

    @classmethod
    def is_terminal(cls, status: str) -> bool:
        return status in cls.TERMINAL

    @classmethod
    def is_active(cls, status: str) -> bool:
        return status in cls.ACTIVE


#: 条目状态（与 ``TaskState`` 一一对应，另加"未提交"）
ITEM_PENDING = "pending"
ITEM_RUNNING = "running"
ITEM_COMPLETED = "completed"
ITEM_FAILED = "failed"
ITEM_CANCELLED = "cancelled"

_ITEM_STATE_BY_TASK: dict[TaskState, str] = {
    TaskState.PENDING: ITEM_PENDING,
    TaskState.RUNNING: ITEM_RUNNING,
    TaskState.POSTPROCESSING: ITEM_RUNNING,
    TaskState.COMPLETED: ITEM_COMPLETED,
    TaskState.FAILED: ITEM_FAILED,
    TaskState.CANCELLED: ITEM_CANCELLED,
}


@dataclass
class BatchItem:
    """批次里的一个下载条目。"""

    url: str
    title: str = ""
    task_id: str = ""
    state: str = ITEM_PENDING
    error: str = ""
    final_path: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.state in (ITEM_COMPLETED, ITEM_FAILED, ITEM_CANCELLED)

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "task_id": self.task_id,
            "state": self.state,
            "error": self.error,
            "final_path": self.final_path,
        }

    @classmethod
    def from_dict(cls, data: object) -> "BatchItem | None":
        if not isinstance(data, dict):
            return None
        url = str(data.get("url") or "").strip()
        if not url:
            return None
        return cls(
            url=url,
            title=str(data.get("title") or ""),
            task_id=str(data.get("task_id") or ""),
            state=str(data.get("state") or ITEM_PENDING),
            error=str(data.get("error") or ""),
            final_path=str(data.get("final_path") or ""),
        )


@dataclass
class Batch:
    """一个主页下载批次的完整状态。"""

    batch_id: str
    source_url: str = ""
    platform: str = ""
    created_at: str = field(default_factory=_now_text)
    updated_at: str = field(default_factory=_now_text)
    status: str = BatchStatus.PENDING
    items: list[BatchItem] = field(default_factory=list)
    #: 结束原因（人类可读的补充说明）
    finish_reason: str = ""
    #: 最后一次心跳（运行期由管理器的后台线程刷新；落盘频率见 HEARTBEAT_INTERVAL_SECONDS）
    last_heartbeat: str = ""
    #: 恢复批次指向被恢复的原批次（「A 没跑完 → B 接着跑」的完整追踪）
    parent_batch_id: str = ""
    #: 本批次被谁恢复过（原批次一侧的反向指针，写了之后不再出现在恢复列表）
    recovered_to: str = ""

    # ---- 计数 -----------------------------------------------------------
    @property
    def total(self) -> int:
        return len(self.items)

    def _count(self, state: str) -> int:
        return sum(1 for item in self.items if item.state == state)

    @property
    def success_count(self) -> int:
        return self._count(ITEM_COMPLETED)

    @property
    def failed_count(self) -> int:
        return self._count(ITEM_FAILED)

    @property
    def cancelled_count(self) -> int:
        return self._count(ITEM_CANCELLED)

    @property
    def pending_count(self) -> int:
        return sum(1 for item in self.items if not item.is_terminal)

    @property
    def done_count(self) -> int:
        return self.total - self.pending_count

    @property
    def progress_percent(self) -> float:
        if not self.items:
            return 0.0
        return round(self.done_count * 100.0 / self.total, 1)

    @property
    def failed_items(self) -> list[BatchItem]:
        return [item for item in self.items if item.state == ITEM_FAILED]

    def summary_text(self) -> str:
        """UI 单行摘要：``批次 xxx：总 12 / 成功 9 / 失败 2 / 取消 1（进行中）``。"""
        return (
            f"批次 {self.batch_id}：总 {self.total} / 成功 {self.success_count} / "
            f"失败 {self.failed_count} / 取消 {self.cancelled_count}"
            f"（{BatchStatus.label(self.status)}）"
        )

    # ---- 状态推进 -------------------------------------------------------
    def touch(self) -> None:
        self.updated_at = _now_text()

    def touch_heartbeat(self) -> None:
        """只更新心跳（不推 ``updated_at``，避免心跳把批次在列表里顶到最前）。"""
        self.last_heartbeat = _now_text()

    def heartbeat_age(self, now: float | None = None) -> float:
        """距最后一次心跳的秒数（见模块级 :func:`heartbeat_age_seconds`）。"""
        return heartbeat_age_seconds(self, now)

    def looks_abandoned(
        self, now: float | None = None, threshold: float = ABANDON_AFTER_SECONDS
    ) -> bool:
        """是否已废弃（见模块级 :func:`looks_abandoned`）。"""
        return looks_abandoned(self, now, threshold)

    def refresh_status(self) -> str:
        """根据条目状态推导批次状态（幂等，可在任意时刻调用）。"""
        if not self.items:
            self.status = BatchStatus.COMPLETED if self.status != BatchStatus.PENDING else BatchStatus.PENDING
            self.touch()
            return self.status
        if self.pending_count > 0:
            self.status = BatchStatus.RUNNING
            self.touch()
            return self.status
        success, failed, cancelled = self.success_count, self.failed_count, self.cancelled_count
        if failed == 0 and cancelled == 0:
            self.status = BatchStatus.COMPLETED
        elif success == 0 and failed == 0 and cancelled > 0:
            self.status = BatchStatus.CANCELLED
        elif success == 0 and failed > 0:
            self.status = BatchStatus.FAILED
        else:
            self.status = BatchStatus.PARTIAL
        self.touch()
        return self.status

    def apply_task_state(
        self,
        task_id: str,
        state: str,
        *,
        error: str = "",
        final_path: str = "",
    ) -> bool:
        """把某个任务的最新状态写回对应条目；返回是否命中条目。"""
        for item in self.items:
            if item.task_id and item.task_id == task_id:
                item.state = state
                if error:
                    item.error = str(error)[:REASON_LIMIT]
                if final_path:
                    item.final_path = str(final_path)
                self.touch()
                return True
        return False

    # ---- 序列化 ---------------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "source_url": self.source_url,
            "platform": self.platform,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "finish_reason": self.finish_reason,
            "last_heartbeat": self.last_heartbeat,
            "parent_batch_id": self.parent_batch_id,
            "recovered_to": self.recovered_to,
            "total": self.total,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "cancelled_count": self.cancelled_count,
            "items": [item.as_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: object) -> "Batch | None":
        if not isinstance(data, dict):
            return None
        batch_id = str(data.get("batch_id") or "").strip()
        if not batch_id:
            return None
        raw_items = data.get("items")
        items: list[BatchItem] = []
        if isinstance(raw_items, list):
            for raw in raw_items:
                item = BatchItem.from_dict(raw)
                if item is not None:
                    items.append(item)
        return cls(
            batch_id=batch_id,
            source_url=str(data.get("source_url") or ""),
            platform=str(data.get("platform") or ""),
            created_at=str(data.get("created_at") or _now_text()),
            updated_at=str(data.get("updated_at") or _now_text()),
            status=str(data.get("status") or BatchStatus.PENDING),
            items=items,
            finish_reason=str(data.get("finish_reason") or ""),
            last_heartbeat=str(data.get("last_heartbeat") or ""),
            parent_batch_id=str(data.get("parent_batch_id") or ""),
            recovered_to=str(data.get("recovered_to") or ""),
        )


class BatchStore:
    """``batches.json`` 的读写（**原子写**：先写临时文件再 ``os.replace``）。

    写盘失败绝不抛异常给 UI：批次状态是"锦上添花"，不能因为磁盘满/权限问题
    把正在跑的下载搞崩（旧项目同款取舍）。
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_batches_path()
        self._logger = logging.getLogger("unifiedmedia.downloader.batches")

    # ---- 读 -------------------------------------------------------------
    def load(self) -> list[Batch]:
        """读取全部批次；文件不存在/损坏时返回空列表（不抛）。"""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return []
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            self._logger.warning("批次文件损坏，按空处理：%s", self.path)
            return []
        entries = payload.get("batches") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            return []
        batches: list[Batch] = []
        for item in entries:
            batch = Batch.from_dict(item)
            if batch is not None:
                batches.append(batch)
        return batches

    def get(self, batch_id: str) -> Batch | None:
        for batch in self.load():
            if batch.batch_id == batch_id:
                return batch
        return None

    # ---- 写 -------------------------------------------------------------
    def save(self, batches: Sequence[Batch]) -> bool:
        """原子写全部批次（按 ``updated_at`` 倒序，超量淘汰最旧的**终结**批次）。

        淘汰时必须先保进行中的批次：一个跑了很久、条目大都没动过的批次
        ``updated_at`` 可能很旧，纯按时间截断会把它连同断点一起丢掉——
        而这正是恢复功能赖以生存的数据。（1.5.3 起一并修掉这个隐患。）
        """
        ordered = sorted(batches, key=lambda batch: batch.updated_at or batch.created_at, reverse=True)
        active = [b for b in ordered if BatchStatus.is_active(b.status)]
        finished = [b for b in ordered if not BatchStatus.is_active(b.status)]
        room = max(0, MAX_KEPT_BATCHES - len(active))
        kept = active + finished[:room]
        payload = {"version": 1, "updated_at": _now_text(), "batches": [b.as_dict() for b in kept]}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except (OSError, TypeError, ValueError):
            self._logger.warning("批次状态写盘失败：%s", self.path, exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def upsert(self, batch: Batch) -> bool:
        """插入或更新一个批次并落盘。"""
        batches = self.load()
        for index, existing in enumerate(batches):
            if existing.batch_id == batch.batch_id:
                batches[index] = batch
                break
        else:
            batches.append(batch)
        return self.save(batches)

    # ---- 清理 -----------------------------------------------------------
    def prune(
        self,
        *,
        keep: int = MAX_KEPT_BATCHES,
        max_age_days: float = PRUNE_MAX_AGE_DAYS,
        now: float | None = None,
    ) -> int:
        """清理过旧的批次记录，返回删除条数。

        两条规则**同时**生效，且都以「不删仍在进行中的批次」为硬前提：

        1. **进行中（pending / running）永远保留**——不管多旧。中断的批次正是
           恢复功能要用的数据，按时间清掉等于把断点扔了。
        2. 终结批次：超出 ``keep`` 个（按更新时间倒序）**或**超过
           ``max_age_days`` 天的才删。``keep`` 也把进行中的批次算进名额，
           所以剩余名额都给终结批次，不会因为「保留 50 个里 40 个是死批次」
           而把新的活批次挤掉。

        与上游 ``BatchStore.prune``（按文件 mtime 只留最近 ``keep`` 个 JSON）
        的差异：本项目是单文件 ``batches.json``，不存在「删文件」，只重写内容；
        另外上游那版会删掉未完成批次，这里明确不删。

        ``%LOCALAPPDATA%\\UnifiedMedia\\logs`` 下的 ``run-*.log`` 是运行日志，
        **不归本方法管**（清理由 ``runlog.prune_run_logs`` 负责，它只匹配
        ``run-*.log``，绝不动 ``unifiedmedia.log``）。这里只读批次，
        不碰任何日志文件——上一轮误删主日志的教训就是「清理函数不要跨目录伸手」。
        """
        try:
            batches = self.load()
        except Exception:  # noqa: BLE001 - 读不到就当没有可清理的
            return 0
        if not batches:
            return 0
        current = time.time() if now is None else float(now)
        cutoff = current - max(0.0, float(max_age_days)) * 86400.0
        cap = max(0, int(keep))

        ordered = sorted(
            batches, key=lambda b: b.updated_at or b.created_at, reverse=True
        )
        active = [b for b in ordered if BatchStatus.is_active(b.status)]
        finished = [b for b in ordered if not BatchStatus.is_active(b.status)]

        # 进行中的全留；终结批次先按名额，再按年龄
        room = max(0, cap - len(active))
        kept_finished = finished[:room]
        kept = active + [
            b
            for b in kept_finished
            if (_parse_text(b.updated_at or b.created_at) or current) >= cutoff
        ]
        removed = len(batches) - len(kept)
        if removed <= 0:
            return 0
        self.save(kept)
        return removed


def new_batch_id(source_url: str) -> str:
    """批次 id：``20261105_213000_<slug>_<4位随机>``（同秒多次提交也不撞）。"""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{profile_slug(source_url)}_{uuid.uuid4().hex[:4]}"


# ---------------------------------------------------------------------------
# 批次断点恢复
# ---------------------------------------------------------------------------
@dataclass
class UnfinishedBatch:
    """一个「未完成」批次的判定结果（供 UI 列表直接显示）。

    与上游 ``UnfinishedBatch`` 的差异：上游用 ``stale: bool`` 一个布尔表达
    「心跳过期」，这里显式给出 ``kind`` 三分类，因为本项目要区分
    「可能正在别处跑」（``running``）和「确定是中断现场」（``interrupted`` /
    ``abandoned``）——前者不该让用户点，后者该点。上游把它藏在
    ``is_recoverable`` 的字符串原因里，UI 侧不好用。
    """

    batch: Batch
    kind: str = RECOVERY_INTERRUPTED
    heartbeat_age: float = float("inf")
    #: 恢复后要重跑的条目数（已完成的不会进去）
    resumable_count: int = 0
    #: 一句话说明（为什么出现在列表里 / 为什么不能点）
    reason: str = ""

    @property
    def batch_id(self) -> str:
        return self.batch.batch_id

    @property
    def resumable(self) -> bool:
        """现在能不能真的恢复：有心跳仍新鲜的批次会返回 False。"""
        return self.kind != RECOVERY_RUNNING and self.resumable_count > 0

    @property
    def done_count(self) -> int:
        return self.batch.success_count

    @property
    def pending_count(self) -> int:
        return self.resumable_count

    @property
    def stale(self) -> bool:
        """兼容上游叫法：心跳已过期即 ``True``。"""
        return self.kind != RECOVERY_RUNNING

    def title(self) -> str:
        source = self.batch.source_url or self.batch.platform or "（未知来源）"
        return f"批次 {self.batch.batch_id} · {source}"

    def detail(self) -> str:
        batch = self.batch
        bits = [
            f"进度 成功 {batch.success_count}/{batch.total}",
            f"失败 {batch.failed_count}",
            f"待续跑 {self.resumable_count}",
        ]
        if self.heartbeat_age == float("inf"):
            bits.append("心跳：无记录")
        elif self.stale:
            bits.append(f"心跳：{self.heartbeat_age / 60:.0f} 分钟前")
        else:
            bits.append("心跳：刚刚")
        if self.reason:
            bits.append(self.reason)
        return " ｜ ".join(bits)

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "kind": self.kind,
            "stale": self.stale,
            "resumable": self.resumable,
            "resumable_count": self.resumable_count,
            "done_count": self.done_count,
            "total": self.batch.total,
            "failed_count": self.batch.failed_count,
            "heartbeat_age": self.heartbeat_age,
            "source_url": self.batch.source_url,
            "platform": self.batch.platform,
            "created_at": self.batch.created_at,
            "updated_at": self.batch.updated_at,
            "last_heartbeat": self.batch.last_heartbeat,
            "parent_batch_id": self.batch.parent_batch_id,
            "title": self.title(),
            "detail": self.detail(),
            "reason": self.reason,
        }


@dataclass
class ResumePlan:
    """续跑计划：**该跑哪些、该跳过哪些**。纯计算，不碰服务、不落盘。

    ``skip_completed`` 是「不重复下载已成功条目」这条硬要求的落点：
    它里面的 URL 一个都不会被提交。
    """

    batch_id: str
    #: 需要重跑的条目（pending / running / failed，按原顺序）
    resume_items: list[BatchItem] = field(default_factory=list)
    #: 已成功 → 跳过（不重新下载）
    skip_completed: list[BatchItem] = field(default_factory=list)
    #: 用户取消的条目（默认也不重跑；``retry_cancelled=True`` 时进 resume_items）
    skip_cancelled: list[BatchItem] = field(default_factory=list)

    @property
    def resume_count(self) -> int:
        return len(self.resume_items)

    @property
    def skipped_count(self) -> int:
        return len(self.skip_completed) + len(self.skip_cancelled)

    @property
    def resume_urls(self) -> list[str]:
        return [item.url for item in self.resume_items if item.url]

    @property
    def has_work(self) -> bool:
        return bool(self.resume_urls)

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "resume_count": self.resume_count,
            "skipped_count": self.skipped_count,
            "completed_skipped": len(self.skip_completed),
            "cancelled_skipped": len(self.skip_cancelled),
            "resume_urls": self.resume_urls,
        }


def resume_plan(batch: Batch, *, retry_cancelled: bool = False) -> ResumePlan:
    """算出续跑计划：已 ``completed`` 的条目**永不**进 ``resume_items``。

    判定只看条目自己的终态，不看批次状态——批次在中断现场可能是
    ``running``，也可能是被看门狗改成终结态，两种都要能算。
    条目 ``completed`` 是「文件已经落盘」的事实记录（由
    ``DownloaderService`` 的完成回调写入 ``final_path``），重跑它等于
    让用户白白再下一次。
    """
    plan = ResumePlan(batch_id=batch.batch_id)
    for item in batch.items:
        if item.state == ITEM_COMPLETED:
            plan.skip_completed.append(item)
        elif item.state == ITEM_CANCELLED and not retry_cancelled:
            plan.skip_cancelled.append(item)
        else:
            plan.resume_items.append(item)
    return plan


def _batches_of(source: Any) -> list[Batch]:
    """把 ``BatchStore`` / ``ProfileBatchManager`` / 批次序列统一成批次列表。"""
    if source is None:
        return []
    if isinstance(source, BatchStore):
        try:
            return source.load()
        except Exception:  # noqa: BLE001 - 读不到就当没有
            return []
    # 管理器：内存 + 磁盘合并（它自己的 batches() 已做合并与排序）
    batches_getter = getattr(source, "batches", None)
    if callable(batches_getter):
        try:
            return list(batches_getter(limit=200) or [])
        except TypeError:
            try:
                return list(batches_getter() or [])
            except Exception:  # noqa: BLE001
                return []
        except Exception:  # noqa: BLE001
            return []
    try:
        return [item for item in source if isinstance(item, Batch)]
    except TypeError:
        return []


def find_unfinished(
    source: Any,
    *,
    now: float | None = None,
    threshold: float = ABANDON_AFTER_SECONDS,
    include_abandoned: bool = True,
    include_running: bool = True,
    active_batch_id: str = "",
) -> list[UnfinishedBatch]:
    """列出可恢复的批次，最新的在前。

    三类候选（对齐上游 ``BatchRecovery.find`` 的语义，只是显式化）：

    - ``interrupted``：状态仍是 ``pending`` / ``running``，但心跳已过期 ——
      进程被硬杀 / 断电的典型现场，``batches.json`` 里就停在 ``running``；
    - ``abandoned``：已被判定废弃的批次（``include_abandoned=True`` 时列出。
      上游同样把这类列出来——它靠日志里的「异常终止」结论识别，
      本项目没有按批次的日志文件，改用「未终结 + 心跳过期超过
      ``threshold`` 的 3 倍」来近似同一语义），``resumable=True``；
    - ``running``：心跳仍新鲜，**可能正在别处跑**。默认也列出（``include_running``），
      但标记成不可点，因为恢复它等于重复下载。

    已 ``recovered_to`` 的批次（已经续跑过）不再出现。
    已 ``completed`` 的批次不出现：全成功了，没有可续跑的。
    ``partial`` / ``failed`` / ``cancelled`` 只在心跳早已过期（``> threshold``）
    时出现——刚落地的终态可能只是回调还没写回，不打扰用户。
    """
    current = time.time() if now is None else float(now)
    limit = max(0.0, float(threshold))
    found: list[UnfinishedBatch] = []
    for batch in _batches_of(source):
        if batch.batch_id == active_batch_id:
            continue
        if str(batch.recovered_to or "").strip():
            continue  # 已经续跑过，别让用户点第二次
        age = heartbeat_age_seconds(batch, current)
        plan = resume_plan(batch)
        active = BatchStatus.is_active(batch.status)
        if active:
            if age > limit * 3:
                kind = RECOVERY_ABANDONED
                reason = "心跳长时间未更新，疑似异常终止"
            elif age > limit:
                kind = RECOVERY_INTERRUPTED
                reason = "心跳已过期，进程应已退出"
            else:
                if not include_running:
                    continue
                kind = RECOVERY_RUNNING
                reason = "心跳仍新鲜，可能正在别处运行"
        else:
            # 终结态：全部成功没有续跑价值；其余（部分失败 / 全部失败 / 取消）
            # 只有在「心跳早已过期」时才算历史遗留，才给用户一个续跑入口。
            if not include_abandoned:
                continue
            if batch.status == BatchStatus.COMPLETED:
                continue
            if age <= limit:
                continue  # 刚结束，可能只是回调还没写完，不打扰用户
            kind = RECOVERY_FINISHED
            reason = f"上次以「{BatchStatus.label(batch.status)}」结束，未跑完"
        found.append(
            UnfinishedBatch(
                batch=batch,
                kind=kind,
                heartbeat_age=age,
                resumable_count=plan.resume_count,
                reason=reason,
            )
        )
    found.sort(key=lambda item: item.batch.updated_at or item.batch.created_at, reverse=True)
    return found


class ProfileBatchManager:
    """把扫描结果批量提交给 ``DownloaderService``，并维护批次状态。

    用法::

        manager = ProfileBatchManager(service)
        manager.attach()                       # 接管完成/失败回调（保留已有回调）
        batch = manager.submit(entries, options, source_url=url)
        manager.cancel(batch.batch_id)          # 取消整批
    """

    def __init__(
        self,
        service: DownloaderService,
        *,
        store: BatchStore | None = None,
        on_changed: Callable[[Batch], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.service = service
        self.store = store or BatchStore()
        self.on_changed = on_changed
        self._logger = logger or logging.getLogger("unifiedmedia.downloader.batches")
        self._lock = threading.RLock()
        self._batches: dict[str, Batch] = {}
        self._task_index: dict[str, str] = {}      # task_id → batch_id
        self._attached = False
        self._previous_completed: Callable[..., Any] | None = None
        self._previous_failed: Callable[..., Any] | None = None
        # 心跳：后台线程 + 停止事件（不用 daemon 线程做写盘，退出时明确 join）
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._last_heartbeat_save: dict[str, float] = {}   # batch_id → epoch

    # ---- 回调接管 -------------------------------------------------------
    def attach(self) -> None:
        """接管服务的完成/失败回调（保留调用方原有回调，两者都执行）。"""
        if self._attached:
            return
        self._previous_completed = self.service.on_completed
        self._previous_failed = self.service.on_failed

        def on_completed(task: DownloadTask, result: Any) -> None:
            previous = self._previous_completed
            if previous is not None:
                try:
                    previous(task, result)
                except Exception:  # noqa: BLE001 - 外部回调异常不能影响批次统计
                    self._logger.exception("上游完成回调失败")
            final_path = str(getattr(result, "final_path", "") or "")
            self._update_from_task(task.task_id, ITEM_COMPLETED, final_path=final_path)

        def on_failed(task: DownloadTask, error: str) -> None:
            previous = self._previous_failed
            if previous is not None:
                try:
                    previous(task, error)
                except Exception:  # noqa: BLE001
                    self._logger.exception("上游失败回调失败")
            self._update_from_task(task.task_id, ITEM_FAILED, error=str(error))

        self.service.on_completed = on_completed
        self.service.on_failed = on_failed
        self._attached = True

    def detach(self) -> None:
        if not self._attached:
            return
        self.service.on_completed = self._previous_completed
        self.service.on_failed = self._previous_failed
        self._attached = False

    # ---- 提交 -----------------------------------------------------------
    def submit(
        self,
        entries: Iterable[MediaEntry],
        options: DownloadOptions,
        *,
        source_url: str = "",
        kind: DownloadKind = DownloadKind.VIDEO,
        platform: str = "profile",
        router: Callable[[MediaEntry], tuple[DownloadKind, DownloadOptions]] | None = None,
    ) -> Batch:
        """把条目清单提交成 N 个下载任务，返回批次对象（已落盘）。

        默认 ``kind=VIDEO``：条目已经是**单集** URL，必须让 yt-dlp 用
        ``--no-playlist``，否则 B 站多 P 视频会被整条重新展开（一次任务下回 N 个文件）。
        ``platform`` 只用于展示与统计（本管理器的批次都来自主页扫描）。

        ``router``：**按条目**决定通路与参数（缺口：Instagram 一个批次里既有图片
        又有 Reels）。传 ``None`` 时行为与以前逐字相同——整批同一个 ``kind`` /
        ``options``；传了则逐条调用 ``router(entry) -> (kind, options)``。
        典型使用者：``instagram_media.plan_instagram_entry``。
        """
        source_entries = [entry for entry in entries if getattr(entry, "url", "")]
        items = [
            BatchItem(url=entry.url, title=entry.title) for entry in source_entries
        ]
        batch = Batch(
            batch_id=new_batch_id(source_url or (items[0].url if items else "")),
            source_url=str(source_url or ""),
            platform=str(platform or kind.value),
            items=items,
        )
        with self._lock:
            for item, entry in zip(batch.items, source_entries):
                entry_kind, entry_options = (
                    router(entry) if router is not None else (kind, options)
                )
                task = self.service.submit(
                    item.url, entry_options, kind=entry_kind, title=item.title
                )
                item.task_id = task.task_id
                self._task_index[task.task_id] = batch.batch_id
            batch.touch_heartbeat()
            batch.refresh_status()
            self._batches[batch.batch_id] = batch
            self._last_heartbeat_save[batch.batch_id] = time.time()
            self._persist(batch)
        self._notify(batch)
        self.start_heartbeat()
        self._logger.info("批次 %s 已提交 %d 条", batch.batch_id, batch.total)
        return batch

    # ---- 取消 -----------------------------------------------------------
    def cancel(self, batch_id: str) -> int:
        """取消整批：逐个任务取消（排队中的立即标记，运行中的终止进程树）。"""
        batch = self.batch(batch_id)
        if batch is None:
            return 0
        cancelled = 0
        with self._lock:
            for item in batch.items:
                if item.is_terminal or not item.task_id:
                    continue
                try:
                    if self.service.cancel(item.task_id):
                        cancelled += 1
                except Exception:  # noqa: BLE001 - 单个取消失败不应中断整批
                    self._logger.exception("取消任务失败：%s", item.task_id)
            self._sync_from_service(batch)
            batch.refresh_status()
            if batch.status in BatchStatus.ACTIVE:
                batch.status = BatchStatus.CANCELLED
            batch.finish_reason = "用户取消整批"
            self._persist(batch)
        self._notify(batch)
        return cancelled

    # ---- 查询 -----------------------------------------------------------
    def batch(self, batch_id: str) -> Batch | None:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is not None:
                return batch
        return self.store.get(batch_id)

    def batches(self, *, limit: int = 20) -> list[Batch]:
        """内存里的批次 + 磁盘上的历史（按更新时间倒序）。"""
        with self._lock:
            merged: dict[str, Batch] = {b.batch_id: b for b in self.store.load()}
            merged.update(self._batches)
        ordered = sorted(merged.values(), key=lambda b: b.updated_at or b.created_at, reverse=True)
        return ordered[: max(0, int(limit))]

    def refresh(self, batch_id: str) -> Batch | None:
        """从服务回读任务状态并重新落盘（UI 轮询用；取消态只有回读才准）。"""
        batch = self.batch(batch_id)
        if batch is None:
            return None
        with self._lock:
            self._sync_from_service(batch)
            batch.refresh_status()
            self._persist(batch)
        self._notify(batch)
        return batch

    # ---- 心跳（批次运行期间的时间戳）-------------------------------------
    def heartbeat(self, batch_id: str, *, force: bool = False) -> bool:
        """刷新一个批次的心跳；按 ``HEARTBEAT_INTERVAL_SECONDS`` 节流落盘。

        返回**是否真的写了盘**（节流跳过时返回 ``False``）。落盘失败也返回
        ``False`` 但不抛异常——心跳是辅助信息，不能挡住下载。
        已终结的批次不再刷心跳（否则会让已完成的批次看起来"刚动过"）。
        """
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                return False
            if not BatchStatus.is_active(batch.status):
                return False
            batch.touch_heartbeat()
            now = time.time()
            last = self._last_heartbeat_save.get(batch_id, 0.0)
            if not force and (now - last) < HEARTBEAT_INTERVAL_SECONDS:
                return False
            self._last_heartbeat_save[batch_id] = now
            return self._persist(batch)

    def start_heartbeat(
        self, *, interval: float = HEARTBEAT_INTERVAL_SECONDS
    ) -> None:
        """启动后台心跳线程（幂等）。每 ``interval`` 秒给所有进行中的批次刷一次。

        线程在没有进行中批次时会自行退出（下一次 ``submit`` / ``resume``
        会再拉起来），所以它不会在空闲进程里常驻，也不会在测试里越积越多。
        """
        with self._lock:
            existing = self._heartbeat_thread
            if existing is not None and existing.is_alive():
                return
            self._heartbeat_stop.clear()
            stop = self._heartbeat_stop
            wait_seconds = max(0.05, float(interval))

            def loop() -> None:
                while not stop.is_set():
                    if stop.wait(wait_seconds):
                        return
                    try:
                        active = self.active_batch_ids()
                    except Exception:  # noqa: BLE001
                        active = []
                    if not active:
                        return          # 没活干了，线程自己退出
                    for batch_id in active:
                        try:
                            self.heartbeat(batch_id)
                        except Exception:  # noqa: BLE001 - 单个批次失败不影响其它
                            self._logger.warning("批次心跳刷新失败（已忽略）", exc_info=True)

            thread = threading.Thread(target=loop, name="profile-batch-heartbeat", daemon=True)
            self._heartbeat_thread = thread
            thread.start()

    def stop_heartbeat(self, *, join_timeout: float = 2.0) -> None:
        """停止心跳线程并等它退出（幂等）。"""
        with self._lock:
            thread = self._heartbeat_thread
            self._heartbeat_thread = None
            self._heartbeat_stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(join_timeout)))

    def active_batch_ids(self) -> list[str]:
        """当前仍在进行中的批次 id（心跳线程只刷这些）。"""
        with self._lock:
            return [
                batch_id
                for batch_id, batch in self._batches.items()
                if BatchStatus.is_active(batch.status)
            ]

    # ---- 恢复 -----------------------------------------------------------
    def find_unfinished(
        self,
        *,
        now: float | None = None,
        threshold: float = ABANDON_AFTER_SECONDS,
        include_abandoned: bool = True,
        include_running: bool = True,
    ) -> list[UnfinishedBatch]:
        """列出可恢复批次（模块级 :func:`find_unfinished` 的便捷包装）。

        与模块级函数的唯一差异：**本进程内存里还活着的批次**即使磁盘心跳
        已过期，也只能是 ``running``（或直接排除），因为磁盘上的心跳有
        15 秒节流，只信磁盘会把它误判成中断现场 → 用户点恢复就重复下载。
        """
        running = set(self.active_batch_ids())
        items = find_unfinished(
            self,
            now=now,
            threshold=threshold,
            include_abandoned=include_abandoned,
            include_running=include_running,
        )
        # 内存里还活着的批次一律降级成 running（或直接排除）：磁盘上的心跳
        # 可能还没落盘（节流 15 秒），只信磁盘会把它误判成中断现场，
        # 于是用户点「恢复」就把同一批条目下第二遍。
        out: list[UnfinishedBatch] = []
        for item in items:
            if item.batch_id in running:
                if not include_running:
                    continue
                item.kind = RECOVERY_RUNNING
                item.reason = "本进程内仍在运行，不应重复提交"
            out.append(item)
        return out

    def plan(self, batch_id: str, *, retry_cancelled: bool = False) -> ResumePlan | None:
        """取回一个批次的「已完成 / 待重跑 / 取消」三分账（不提交任何任务）。

        这是恢复功能的查询入口：UI 想先告诉用户「将续跑 N 条、跳过 M 条」，
        或测试想断言「已成功的条目不会被重跑」，都读这里。
        """
        with self._lock:
            batch = self._batches.get(batch_id) or self.store.get(batch_id)
        if batch is None:
            return None
        return resume_plan(batch, retry_cancelled=retry_cancelled)

    def resume(
        self,
        batch_id: str,
        options: DownloadOptions,
        *,
        kind: DownloadKind = DownloadKind.VIDEO,
        retry_cancelled: bool = False,
        threshold: float = ABANDON_AFTER_SECONDS,
        now: float | None = None,
    ) -> Batch | None:
        """恢复一个中断批次：**只提交剩余条目**，已成功的一律跳过。

        返回新批次（``parent_batch_id`` 指回原批次）；原批次写
        ``recovered_to``，于是它不再出现在 :meth:`find_unfinished` 里，
        避免用户连点两次把同一批条目下两遍。

        无法恢复的情形（返回 ``None``，并记一条 warning）：
        批次不存在、已终结且无剩余、没有可提交条目、心跳仍新鲜（别处正在跑）。
        """
        with self._lock:
            original = self._batches.get(batch_id) or self.store.get(batch_id)
            if original is None:
                self._logger.warning("恢复失败：批次不存在 %s", batch_id)
                return None
            plan = resume_plan(original, retry_cancelled=retry_cancelled)
            if not plan.has_work:
                self._logger.warning(
                    "恢复失败：批次 %s 没有剩余条目（已完成 %d）",
                    batch_id,
                    len(plan.skip_completed),
                )
                return None
            blocked = looks_abandoned(original, now, threshold)
            if BatchStatus.is_active(original.status) and not blocked:
                self._logger.warning("恢复失败：批次 %s 心跳仍新鲜，可能正在运行", batch_id)
                return None

            new_items: list[BatchItem] = []
            for item in plan.resume_items:
                new_items.append(BatchItem(url=item.url, title=item.title))
            batch = Batch(
                batch_id=new_batch_id(original.source_url or (new_items[0].url if new_items else "")),
                source_url=original.source_url,
                platform=original.platform or "profile",
                items=new_items,
                parent_batch_id=original.batch_id,
            )
            for item in batch.items:
                task = self.service.submit(item.url, options, kind=kind, title=item.title)
                item.task_id = task.task_id
                self._task_index[task.task_id] = batch.batch_id
            batch.touch_heartbeat()
            batch.refresh_status()
            self._batches[batch.batch_id] = batch

            original.recovered_to = batch.batch_id
            original.finish_reason = (
                f"已由批次 {batch.batch_id} 恢复（跳过已完成 {len(plan.skip_completed)} 条，"
                f"续跑 {plan.resume_count} 条）"
            )
            if BatchStatus.is_active(original.status):
                original.status = BatchStatus.CANCELLED
            original.touch()
            self._persist(original)
            self._persist(batch)
        self._notify(batch)
        self.start_heartbeat()
        self._logger.info(
            "批次 %s 已恢复为 %s：续跑 %d 条，跳过已完成 %d 条",
            batch_id,
            batch.batch_id,
            plan.resume_count,
            len(plan.skip_completed),
        )
        return batch

    def prune(
        self,
        *,
        keep: int = MAX_KEPT_BATCHES,
        max_age_days: float = PRUNE_MAX_AGE_DAYS,
        now: float | None = None,
    ) -> int:
        """清理过旧批次（委托 ``BatchStore.prune``；进行中的批次绝不删）。"""
        with self._lock:
            removed = self.store.prune(keep=keep, max_age_days=max_age_days, now=now)
            if removed:
                # 内存里也丢掉已被清掉的批次，避免「列表里看不到但内存还活着」
                kept = {batch.batch_id for batch in self.store.load()}
                for batch_id in list(self._batches):
                    if batch_id not in kept:
                        self._batches.pop(batch_id, None)
            return removed

    def prune_run_logs(self, log_dir: Path | str | None = None, *, keep: int = 10) -> int:
        """清理旧的批次/命令行运行日志（``run-*.log`` + ``download-*.log``）。

        ★ 只删运行日志：``logs`` 目录里还有滚动日志 ``unifiedmedia.log``
        与 ``.1``~``.5`` 备份，那是排障唯一证据，**绝不能**被清理顺手带走。
        具体匹配规则由 ``runlog.prune_run_logs`` 保证（默认前缀集合是
        ``RUN_LOG_PREFIXES``：``run`` 与 ``download`` 共用一份保留配额），
        这里只负责定位目录与吞掉磁盘异常。

        ``log_dir`` 省略时用 ``AppPaths.logs_dir``
        （``%LOCALAPPDATA%\\UnifiedMedia\\logs``）。
        """
        try:
            from app.services.runlog.run_logger import prune_run_logs as _prune

            if log_dir is None:
                log_dir = resolve_paths().logs_dir
            return int(_prune(Path(log_dir), keep=keep))
        except Exception:  # noqa: BLE001 - 清理失败不影响任何主流程
            self._logger.warning("运行日志清理失败（已忽略）", exc_info=True)
            return 0

    # ---- 内部 -----------------------------------------------------------
    def _update_from_task(
        self, task_id: str, state: str, *, error: str = "", final_path: str = ""
    ) -> None:
        with self._lock:
            batch_id = self._task_index.get(task_id)
            batch = self._batches.get(batch_id) if batch_id else None
            if batch is None:
                return
            if not batch.apply_task_state(task_id, state, error=error, final_path=final_path):
                return
            batch.refresh_status()
            self._persist(batch)
        self._notify(batch)

    def _sync_from_service(self, batch: Batch) -> None:
        """用 ``DownloaderService.task()`` 的真实状态覆盖条目状态（权威来源）。"""
        for item in batch.items:
            if not item.task_id:
                continue
            task = self.service.task(item.task_id)
            if task is None:
                continue
            mapped = _ITEM_STATE_BY_TASK.get(task.state)
            if mapped is None:
                continue
            item.state = mapped
            if task.error and not item.error:
                item.error = str(task.error)[:REASON_LIMIT]
            if task.final_path and not item.final_path:
                item.final_path = str(task.final_path)

    def _persist(self, batch: Batch) -> bool:
        """落盘批次状态；返回是否成功（失败只记 warning，不影响下载主流程）。"""
        batch.touch()
        try:
            return bool(self.store.upsert(batch))
        except Exception:  # noqa: BLE001 - 落盘失败不影响下载主流程
            self._logger.exception("批次状态落盘失败：%s", batch.batch_id)
            return False

    def _notify(self, batch: Batch) -> None:
        if self.on_changed is None:
            return
        try:
            self.on_changed(batch)
        except Exception:  # noqa: BLE001 - UI 回调异常不能中断下载
            self._logger.exception("批次变更回调失败")
