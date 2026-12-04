"""事件总线（纯 Python 回调实现，零 Qt 依赖）。"""

from __future__ import annotations

from app.services.events.event_bus import EventBus, Subscription

__all__ = ["EventBus", "Subscription"]
