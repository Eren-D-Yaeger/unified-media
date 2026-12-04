"""通用控件：区块标题、空状态、Toast、统一错误对话框。"""

from __future__ import annotations

from app.ui.widgets.empty_state import EmptyState
from app.ui.widgets.error_dialog import ErrorDialog
from app.ui.widgets.section_header import SectionHeader
from app.ui.widgets.toast import Toast

__all__ = ["EmptyState", "ErrorDialog", "SectionHeader", "Toast"]
