"""进程内事件总线（纯 Python，零 Qt 依赖）。

职责：让服务层在不认识 Qt 的前提下发出"进度 / 完成 / 出错"事件，
由 UI 层的桥接对象转成 Qt 信号。

设计约束：
- **禁止 import PySide6**（本模块属于服务层）；
- 回调在锁外调用，避免回调里再订阅/退订导致死锁；
- 单个回调抛异常不影响其它回调（记录日志后继续分发）；
- 支持通配主题 ``"*"`` 订阅全部事件（调试与全局日志用）。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable

WILDCARD: str = "*"

# ---- 事件主题常量（跨版本稳定，UI 层按主题订阅） -------------------------
TOPIC_ERROR_RAISED: str = "error.raised"
TOPIC_TOAST: str = "ui.toast"
TOPIC_STATUS_TEXT: str = "ui.status"
TOPIC_PROGRESS: str = "ui.progress"
TOPIC_THEME_CHANGED: str = "ui.theme_changed"
TOPIC_NAVIGATION: str = "ui.navigation"

EventHandler = Callable[[str, Any], None]


@dataclass(frozen=True)
class Subscription:
    """一次订阅的句柄（回调用其退订）。"""

    topic: str
    callback: EventHandler
    token: int


class EventBus:
    """线程安全的最小事件总线。"""

    def __init__(self, name: str = "unifiedmedia") -> None:
        self._lock = threading.RLock()
        self._subscriptions: dict[str, list[Subscription]] = {}
        self._next_token = 1
        self._name = name
        self._logger = logging.getLogger(f"unifiedmedia.events.{name}")

    # ---- 订阅管理 -------------------------------------------------------
    def subscribe(self, topic: str, callback: EventHandler) -> Subscription:
        """订阅主题；``topic`` 为 ``"*"`` 时接收全部事件。"""
        if not callable(callback):
            raise TypeError("callback 必须可调用")
        with self._lock:
            token = self._next_token
            self._next_token += 1
            subscription = Subscription(topic=topic, callback=callback, token=token)
            self._subscriptions.setdefault(topic, []).append(subscription)
            return subscription

    def unsubscribe(self, subscription: Subscription) -> bool:
        """退订；返回是否真的移除了。"""
        with self._lock:
            bucket = self._subscriptions.get(subscription.topic)
            if not bucket:
                return False
            for index, existing in enumerate(bucket):
                if existing.token == subscription.token:
                    del bucket[index]
                    if not bucket:
                        self._subscriptions.pop(subscription.topic, None)
                    return True
            return False

    def clear(self) -> None:
        with self._lock:
            self._subscriptions.clear()

    def topics(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._subscriptions.keys()))

    def subscriber_count(self, topic: str | None = None) -> int:
        with self._lock:
            if topic is None:
                return sum(len(bucket) for bucket in self._subscriptions.values())
            return len(self._subscriptions.get(topic, ()))

    # ---- 发布 -----------------------------------------------------------
    def publish(self, topic: str, payload: Any = None) -> int:
        """发布事件，返回被调用的回调数量。

        回调异常被吞掉并记日志——一个坏订阅者不能阻断其它订阅者。
        """
        with self._lock:
            targets: list[EventHandler] = [
                sub.callback for sub in self._subscriptions.get(topic, ())
            ]
            targets.extend(
                sub.callback for sub in self._subscriptions.get(WILDCARD, ())
            )

        delivered = 0
        for callback in targets:
            try:
                callback(topic, payload)
            except Exception:  # pragma: no cover - 防御性分支
                self._logger.exception("事件回调失败：topic=%s callback=%r", topic, callback)
                continue
            delivered += 1
        return delivered

    def publish_many(self, events: Iterable[tuple[str, Any]]) -> int:
        return sum(self.publish(topic, payload) for topic, payload in events)
