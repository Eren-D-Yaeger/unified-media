"""事件总线 -> Qt 信号的桥接。

架构分工：
- 服务层（``app.services``）只认 :class:`EventBus` 与回调，**零 Qt 依赖**；
- 本模块是唯一把总线事件翻译成 Qt 信号的地方，UI 只连这些信号。

线程安全：总线回调可能来自下载/播放工作线程。这里只做 ``emit``，
Qt 会在信号与接收者跨线程时自动排队到接收者所属线程，因此 UI 不会在
工作线程里被直接触碰。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from app.services.events.event_bus import (
    TOPIC_ERROR_RAISED,
    TOPIC_PROGRESS,
    TOPIC_STATUS_TEXT,
    TOPIC_TOAST,
    EventBus,
    Subscription,
)


class EventBridge(QObject):
    """把总线主题映射为 Qt 信号。"""

    error_raised = Signal(object)  # ErrorReport
    toast_requested = Signal(str, str)  # (text, level)
    status_changed = Signal(str)  # 状态栏文本
    progress_changed = Signal(int, str)  # (百分比 0-100，伴随文本)

    def __init__(self, bus: EventBus, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bus = bus
        self._subscriptions: list[Subscription] = []
        self._connected = False

    # ---- 连接/断开 ------------------------------------------------------
    def connect_bus(self) -> None:
        """订阅全部需要的主题（幂等）。"""
        if self._connected:
            return
        self._subscriptions = [
            self._bus.subscribe(TOPIC_ERROR_RAISED, self._on_error),
            self._bus.subscribe(TOPIC_TOAST, self._on_toast),
            self._bus.subscribe(TOPIC_STATUS_TEXT, self._on_status),
            self._bus.subscribe(TOPIC_PROGRESS, self._on_progress),
        ]
        self._connected = True

    def disconnect_bus(self) -> None:
        for subscription in self._subscriptions:
            self._bus.unsubscribe(subscription)
        self._subscriptions.clear()
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    # ---- 总线回调（可能在工作线程）--------------------------------------
    def _on_error(self, _topic: str, payload: object) -> None:
        self.error_raised.emit(payload)

    def _on_toast(self, _topic: str, payload: object) -> None:
        text = ""
        level = "info"
        if isinstance(payload, dict):
            text = str(payload.get("text", ""))
            level = str(payload.get("level", "info"))
        elif isinstance(payload, str):
            text = payload
        self.toast_requested.emit(text, level)

    def _on_status(self, _topic: str, payload: object) -> None:
        self.status_changed.emit(str(payload or ""))

    def _on_progress(self, _topic: str, payload: object) -> None:
        percent = 0
        text = ""
        if isinstance(payload, dict):
            try:
                percent = int(payload.get("percent", 0))
            except (TypeError, ValueError):
                percent = 0
            text = str(payload.get("text", ""))
        elif isinstance(payload, (int, float)):
            percent = int(payload)
        elif isinstance(payload, str):
            text = payload
        self.progress_changed.emit(max(0, min(100, percent)), text)
