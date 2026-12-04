"""全局异常钩子。

职责：把未捕获异常转成「日志 + 事件总线通知」，UI 层收到后弹 Toast / 错误对话框。

为什么需要：Qt 的槽函数里抛异常在 PySide6 默认会让进程退出或静默吞掉，
用户看不到任何提示。装上钩子后至少能在日志里留下堆栈，并在界面上给出可操作提示。

Qt 事件循环内部抛出的异常由 ``sys.excepthook`` 捕获（PySide6 会走这里），
工作线程里的异常由 ``threading.excepthook`` 捕获。
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from types import TracebackType
from typing import Any

from app.models.errors import LEVEL_ERROR, ErrorReport
from app.services.events.event_bus import TOPIC_ERROR_RAISED, EventBus

_LOGGER = logging.getLogger("unifiedmedia.exceptions")

#: 供 UI 层读取，避免窗口自己再找日志路径。
_installed_log_path: str = ""


def install_exception_hooks(
    *,
    event_bus: EventBus | None = None,
    log_path: str | Path | None = None,
) -> None:
    """安装 ``sys.excepthook`` 与 ``threading.excepthook``（幂等）。"""
    global _installed_log_path
    _installed_log_path = str(log_path) if log_path is not None else ""

    def _sys_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):  # 交给默认处理
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        report = ErrorReport.from_exception(
            exc_value,
            source="主线程",
            log_path=_installed_log_path or None,
        )
        _LOGGER.error("未捕获异常：%s", report.summary, exc_info=(exc_type, exc_value, exc_tb))
        if event_bus is not None:
            event_bus.publish(TOPIC_ERROR_RAISED, report)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        exc_value = args.exc_value or RuntimeError("线程异常")
        thread_name = args.thread.name if args.thread is not None else "未知线程"
        report = ErrorReport.from_exception(
            exc_value,
            source=f"线程 {thread_name}",
            log_path=_installed_log_path or None,
        )
        _LOGGER.error(
            "线程未捕获异常：%s",
            report.summary,
            exc_info=(type(exc_value), exc_value, exc_value.__traceback__),
        )
        if event_bus is not None:
            event_bus.publish(TOPIC_ERROR_RAISED, report)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook  # type: ignore[assignment]


def current_log_path() -> str:
    """返回安装钩子时记录的日志路径（未安装时为空串）。"""
    return _installed_log_path


def report_error(
    event_bus: EventBus | None,
    message: str,
    *,
    details: Any = "",
    level: str = LEVEL_ERROR,
    source: str = "",
) -> ErrorReport:
    """主动上报一条错误/提示（服务层与 UI 层都可用）。"""
    report = ErrorReport(
        summary=message,
        details=str(details) if details else "",
        level=level,
        source=source,
        log_path=_installed_log_path,
    )
    _LOGGER.log(
        logging.ERROR if level == LEVEL_ERROR else logging.INFO,
        "上报：%s（来源=%s）",
        message,
        source or "-",
    )
    if event_bus is not None:
        event_bus.publish(TOPIC_ERROR_RAISED, report)
    return report
