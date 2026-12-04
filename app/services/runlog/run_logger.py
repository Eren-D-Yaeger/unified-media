"""运行日志落盘（纯 Python，零 Qt 依赖）。

职责边界（对齐上游 ``run_logger.py``，但落地方式按本项目的现有机制重做）：

- 把下载 / 扫描**一次运行**的记录追加写入一个按时间命名的日志文件；
- 结构化记录三类事件：**批次开始 / 每条结果 / 批次结束结论**；
- 结束结论带成功、失败、取消、跳过计数，以及停止原因与失败明细；
- 旧日志按数量保留（只清理本模块产出的文件，绝不误删 ``unifiedmedia.log``）；
- 写盘失败绝不打断下载主流程（所有 ``OSError`` 都被吞掉）。

与上游的关键差异 —— **不另造一套脱敏**：

上游 ``run_logger.py`` 自带 ``sanitize_log_text`` + 一堆正则。本项目已经有
两套现成机制，这里全部复用：

1. ``app.bootstrap.logging_setup.RedactingFilter``：挂在**本模块创建的
   handler** 上（与主日志同一个 Filter 类，同一份正则），文本流一进 handler
   就被脱敏；
2. ``app.services.settings.settings_service.redact``：结构化附加信息（dict）
   按 ``SENSITIVE_KEYS`` 打码后再拼进正文。

因此本模块**没有**任何自己的敏感词表；``SENSITIVE_KEYS`` 或 ``RedactingFilter``
的规则一变，运行日志跟着变。

日志目录固定走 ``AppPaths.logs_dir``（``%LOCALAPPDATA%\\UnifiedMedia\\logs``），
不新造路径。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.bootstrap.logging_setup import RedactingFilter, redact_text
from app.services.settings.settings_service import redact

__all__ = [
    "MASK",
    "RUN_LOG_KEEP",
    "RUN_LOG_PREFIX",
    "RUN_LOG_PREFIXES",
    "RunFailure",
    "RunLogger",
    "default_log_dir",
    "new_run_log_path",
    "open_run_log",
    "prune_run_logs",
    "stop_reason_text",
]

#: 打码后替换成的占位文本（与 ``RedactingFilter`` 保持一致的写法）。
MASK: str = "***"

#: 运行日志文件名前缀：``run-YYYYmmdd-HHMMSS.log``。
RUN_LOG_PREFIX: str = "run"

#: 本模块产出的**全部**前缀：GUI 主页批量写 ``run-*.log``，命令行下载
#: （``app/main.py`` 的 ``begin_run_log(prefix="download")``）写 ``download-*.log``。
#: 清理必须同时覆盖两种，否则命令行那份日志永远不会被回收、只会一直堆积。
#: ★ 前缀只认这两个：``unifiedmedia``（主日志与 ``.1``~``.5`` 轮转备份）不在里面，
#:   而且 :func:`prune_run_logs` 里还有一道硬拦（见 ``_MAIN_LOG_STEM``）。
RUN_LOG_PREFIXES: tuple[str, ...] = (RUN_LOG_PREFIX, "download")

#: 主日志的文件名词干：任何清理都绝不允许把它纳进匹配范围。
_MAIN_LOG_STEM: str = "unifiedmedia"

#: 默认保留的运行日志文件数量（不含 ``unifiedmedia.log``）。
RUN_LOG_KEEP: int = 30

#: 本模块创建的 logger 命名空间（``propagate=False``，不进主日志）。
LOGGER_NAMESPACE: str = "unifiedmedia.runlog"

_LOG_FORMAT: str = "%(asctime)s | %(levelname)-7s | %(message)s"
_DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"

#: 任务终态（与 ``TaskState`` 取值同名，服务层无需再映射）。
STATE_OK: str = "completed"
STATE_FAILED: str = "failed"
STATE_CANCELLED: str = "cancelled"
STATE_SKIPPED: str = "skipped"

_STATE_TAGS: Mapping[str, str] = {
    STATE_OK: "OK",
    STATE_FAILED: "FAIL",
    STATE_CANCELLED: "CANCEL",
    STATE_SKIPPED: "SKIP",
}

#: 停止原因码 → 中文（写进「结论」块的第二行；未知码原样输出）。
_STOP_REASON_TEXT: Mapping[str, str] = {
    "completed": "全部任务已处理完毕",
    "cancelled": "用户取消",
    "cancel": "用户取消",
    "shutdown": "程序退出",
    "timeout": "等待超时",
    "error": "内部异常",
}


def stop_reason_text(reason: str) -> str:
    """把停止原因码翻译成人话；认不出来的码原样返回（不吞信息）。"""
    value = str(reason or "").strip()
    if not value:
        return "未记录"
    return _STOP_REASON_TEXT.get(value.casefold(), value)


def default_log_dir() -> Path:
    """本项目的日志目录（``%LOCALAPPDATA%\\UnifiedMedia\\logs``）。"""
    from app.bootstrap.paths import resolve_paths

    return resolve_paths().logs_dir


@dataclass(frozen=True)
class RunFailure:
    """一条失败明细（结论块里的「失败明细」小节）。"""

    label: str
    url: str = ""
    error: str = ""

    def line(self) -> str:
        parts = [f"- {self.label or '（未命名条目）'}"]
        if self.url:
            parts.append(f"url={self.url}")
        parts.append(f"错误：{self.error or '（无错误文本）'}")
        return " | ".join(parts)


def _scrub_detail(detail: Any) -> str:
    """结构化附加信息 → 一行脱敏文本（dict 走 ``SENSITIVE_KEYS``）。"""
    if detail is None:
        return ""
    if isinstance(detail, Mapping):
        cleaned = redact(dict(detail))
        return " ".join(f"{key}={value}" for key, value in cleaned.items())
    if isinstance(detail, (list, tuple)):
        cleaned = redact(list(detail))
        return " ".join(str(item) for item in cleaned)
    return redact_text(str(detail))


class RunLogger:
    """一次运行对应一个文件的日志写入器（线程安全）。

    Args:
        path: 目标日志文件（父目录不存在会自动创建）。
        title: 首行标题（通常写"批次开始"）。
        keep: 收尾时保留的历史文件数（``0`` 表示不清理）。
        prune_dir: 清理范围；默认取 ``path.parent``。

    设计约束：
        - 走 stdlib ``logging`` 的 ``FileHandler``，handler 上挂**同一个**
          :class:`~app.bootstrap.logging_setup.RedactingFilter`；
        - 关闭后所有写入变成空操作（不会抛异常给 worker 线程）；
        - 任何磁盘异常都被吞掉（日志写不进去不能影响下载）。
    """

    def __init__(
        self,
        path: Path,
        *,
        title: str = "",
        keep: int = RUN_LOG_KEEP,
        prune_dir: Path | None = None,
    ) -> None:
        self.path = Path(path)
        self.keep = max(0, int(keep))
        self._prune_dir = Path(prune_dir) if prune_dir is not None else self.path.parent
        self._lock = threading.RLock()
        self._closed = False
        self._counts: dict[str, int] = {
            STATE_OK: 0,
            STATE_FAILED: 0,
            STATE_CANCELLED: 0,
            STATE_SKIPPED: 0,
        }
        self._failures: list[RunFailure] = []
        self._logger = logging.getLogger(f"{LOGGER_NAMESPACE}.{id(self):x}")
        self._logger.setLevel(logging.INFO)
        # 独立 namespace：运行日志只进自己的文件，不重复进 unifiedmedia.log
        self._logger.propagate = False
        self._handler: logging.Handler | None = None
        self._install_handler()
        if title:
            self.info(title)

    # ---- 生命周期 -------------------------------------------------------
    def _install_handler(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handler: logging.Handler = logging.FileHandler(
                str(self.path), mode="a", encoding="utf-8", delay=False
            )
        except OSError:
            # 目录不可写：退化成"只记计数、不落盘"，主流程继续
            self._handler = None
            return
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
        # ★ 复用统一脱敏：同一个 Filter 类，挂在新 handler 上
        handler.addFilter(RedactingFilter())
        # 让 logging_setup.install_redaction() 也认领它（幂等，不会重复挂）
        setattr(handler, "_unifiedmedia_handler", True)
        self._handler = handler
        self._logger.addHandler(handler)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def counts(self) -> dict[str, int]:
        """已记录的各类终态计数（副本）。"""
        with self._lock:
            return dict(self._counts)

    @property
    def failures(self) -> tuple[RunFailure, ...]:
        with self._lock:
            return tuple(self._failures)

    def close(self) -> None:
        """摘掉 handler 并关闭文件（重复调用安全）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            handler = self._handler
            self._handler = None
        if handler is not None:
            try:
                self._logger.removeHandler(handler)
                handler.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
                pass

    def __enter__(self) -> "RunLogger":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---- 写入 -----------------------------------------------------------
    def info(self, message: str) -> None:
        """写一行（多行文本按行写，保持每行都有时间前缀）。"""
        if self.closed:
            return
        text = str(message or "").rstrip()
        if not text:
            return
        with self._lock:
            if self._closed:
                return
            try:
                for line in text.splitlines():
                    self._logger.info(line)
            except Exception:  # noqa: BLE001 - 写日志绝不抛给调用方
                return

    # ---- 三类结构化事件 -------------------------------------------------
    def record_batch_start(
        self,
        *,
        total: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """批次开始（总条数 / 并发 / 输出目录等附加信息）。"""
        head = "【批次开始】"
        if total is not None:
            head += f"共 {int(total)} 条"
        detail = _scrub_detail(extra)
        self.info(f"{head} {detail}".rstrip())

    def record_result(
        self,
        label: str,
        *,
        state: str = STATE_OK,
        url: str = "",
        error: str = "",
        detail: Any = None,
        final_path: str = "",
    ) -> None:
        """每条结果。``state`` 取 ``completed/failed/cancelled/skipped``。"""
        normalized = str(state or STATE_OK).strip().casefold()
        tag = _STATE_TAGS.get(normalized, normalized.upper() or "?")
        with self._lock:
            if normalized in self._counts:
                self._counts[normalized] += 1
            if normalized == STATE_FAILED:
                self._failures.append(RunFailure(label=label, url=url, error=error))
        parts = [f"【结果】{tag}", label or "（未命名条目）"]
        if url:
            parts.append(f"url={url}")
        if final_path:
            parts.append(f"文件={final_path}")
        detail_text = _scrub_detail(detail)
        if detail_text:
            parts.append(detail_text)
        if error:
            parts.append(f"错误：{error}")
        self.info(" | ".join(parts))

    def finish(
        self,
        *,
        reason: str = "completed",
        stopped_reason: str = "",
    ) -> None:
        """批次结束结论：计数 + 停止原因 + 失败明细，然后关闭。"""
        if self.closed:
            return
        counts = self.counts
        failures = self.failures
        total = sum(counts.values())
        ok = counts[STATE_OK]
        failed = counts[STATE_FAILED]
        verdict = "成功" if failed == 0 and ok else ("部分失败" if ok else "全部失败")
        if total == 0:
            verdict = "无任务"
        lines = [
            "【批次结束结论】",
            f"- 结果：{verdict}（共 {total} 条）",
            (
                f"- 计数：成功 {ok} / 失败 {failed} / "
                f"取消 {counts[STATE_CANCELLED]} / 跳过 {counts[STATE_SKIPPED]}"
            ),
            f"- 停止原因：{stop_reason_text(stopped_reason or reason)}",
        ]
        if failures:
            lines.append(f"- 失败明细（{len(failures)} 条）：")
            lines.extend(f"  {item.line()}" for item in failures)
        else:
            lines.append("- 失败明细：无")
        lines.append(f"- 结束时间：{datetime.now().strftime(_DATE_FORMAT)}")
        self.info("\n".join(lines))
        self.close()


# ---------------------------------------------------------------------------
# 路径与清理
# ---------------------------------------------------------------------------
def new_run_log_path(log_dir: Path, *, prefix: str = RUN_LOG_PREFIX) -> Path:
    """生成不会覆盖既有文件的日志路径（同一秒内重复调用加 ``-2``、``-3``）。"""
    directory = Path(log_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = directory / f"{prefix}-{stamp}.log"
    index = 1
    while candidate.exists():
        index += 1
        candidate = directory / f"{prefix}-{stamp}-{index}.log"
    return candidate


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _prefix_names(
    *,
    prefix: str | None = None,
    prefixes: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """决定本次清理匹配哪些前缀。

    优先级：``prefixes``（显式集合） > ``prefix``（单个，兼容旧调用） > 默认全部。

    ``unifiedmedia`` 开头的名字**一律剔除**：主日志与它的轮转备份是排障唯一
    证据，就算调用方手滑传进来也不许清理。
    """
    if prefixes is not None:
        raw = tuple(str(item or "").strip() for item in prefixes)
    elif prefix:
        raw = (str(prefix).strip(),)
    else:
        raw = RUN_LOG_PREFIXES
    return tuple(
        name for name in raw if name and not name.casefold().startswith(_MAIN_LOG_STEM)
    )


def prune_run_logs(
    log_dir: Path,
    *,
    keep: int = RUN_LOG_KEEP,
    prefix: str | None = None,
    prefixes: Iterable[str] | None = None,
) -> int:
    """只保留最近 ``keep`` 个**本模块产出**的日志，返回删除数量。

    ★ 默认同时匹配 ``run-*.log``（GUI 主页批量）与 ``download-*.log``
    （命令行下载），两张前缀共用同一个 ``keep`` 配额——两种日志都算"运行日志"，
    各自留一份配额会让实际磁盘占用翻倍。

    ★ 绝不匹配 ``unifiedmedia.log`` 与 ``.1``~``.5`` 备份：那是排障唯一证据。
    两个保险：前缀白名单里没有 ``unifiedmedia``；:func:`_prefix_names` 还会
    把任何 ``unifiedmedia*`` 前缀剔掉。

    Args:
        prefix: 只清理这一个前缀（兼容旧调用；测试用它锁定单前缀行为）。
        prefixes: 只清理这几个前缀；``None`` 时用 :data:`RUN_LOG_PREFIXES`。
    """
    directory = Path(log_dir)
    if keep < 1 or not directory.is_dir():
        return 0
    candidates: list[Path] = []
    for name in _prefix_names(prefix=prefix, prefixes=prefixes):
        try:
            candidates.extend(
                path for path in directory.glob(f"{name}-*.log") if path.is_file()
            )
        except OSError:
            continue
    candidates.sort(key=_safe_mtime, reverse=True)
    removed = 0
    for path in candidates[keep:]:
        try:
            path.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def open_run_log(
    log_dir: Path | None = None,
    *,
    prefix: str = RUN_LOG_PREFIX,
    title: str = "",
    keep: int = RUN_LOG_KEEP,
    batch_size: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> RunLogger:
    """开一个新的运行日志：建文件 → 清理旧文件 → 写「批次开始」。

    ``log_dir`` 省略时用 :func:`default_log_dir`。任何磁盘问题都不抛异常。

    ``prefix`` 只决定**新文件名**（命令行传 ``"download"``）；清理始终覆盖
    :data:`RUN_LOG_PREFIXES` 里的全部前缀，这样命令行那批 ``download-*.log``
    不会因为"这次开的是 run 日志"就永远没人回收。
    """
    directory = Path(log_dir) if log_dir is not None else default_log_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    path = new_run_log_path(directory, prefix=prefix)
    logger = RunLogger(path, keep=keep, prune_dir=directory)
    if title:
        logger.info(title)
    try:
        prune_run_logs(directory, keep=keep)
    except Exception:  # noqa: BLE001 - 清理失败不影响本次运行
        pass
    logger.record_batch_start(total=batch_size, extra=extra)
    return logger


def summarize_states(states: Iterable[str]) -> dict[str, int]:
    """把一串终态统计成分档计数（测试与调用方共用）。"""
    counts = {STATE_OK: 0, STATE_FAILED: 0, STATE_CANCELLED: 0, STATE_SKIPPED: 0}
    for state in states:
        key = str(state or "").strip().casefold()
        if key in counts:
            counts[key] += 1
    return counts
