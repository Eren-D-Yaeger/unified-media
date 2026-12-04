"""业务服务层。

硬约束：本包及其子包**禁止 import PySide6 / shiboken6**（含 ``QtCore``）。
需要通知 UI 时，使用回调、可调用对象或 :mod:`app.services.events` 的事件总线；
Qt 信号桥接只允许出现在 ``app.ui`` 与 ``app.adapters``。
"""

from __future__ import annotations

__all__: list[str] = []
