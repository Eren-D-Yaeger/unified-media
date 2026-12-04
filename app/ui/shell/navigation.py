"""左侧导航栏。

用 ``QListWidget`` 而不是自绘导航：列表项原生支持键盘上下切换与无障碍信息，
V6 打磨时再考虑加图标与选中指示条。

注意递归：``select_key`` 会触发 ``currentRowChanged``，
因此用 ``_syncing`` 标志避免"导航 -> 路由 -> 导航"的回环。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QWidget

ROUTE_ROLE: int = int(Qt.ItemDataRole.UserRole) + 1


class SideNav(QListWidget):
    """五项导航（工作台 / 播放中心 / 下载中心 / 媒体库 / 设置）。"""

    route_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SideNav")
        self.setFixedWidth(180)
        self.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.setUniformItemSizes(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._syncing = False
        self.currentRowChanged.connect(self._on_row_changed)

    # ---- 构建 -----------------------------------------------------------
    def set_routes(self, entries: "list[tuple[str, str, str]]") -> None:
        """``entries``：``(key, title, glyph)`` 三元组列表。"""
        self._syncing = True
        try:
            self.clear()
            for key, title, glyph in entries:
                text = f"{glyph}  {title}" if glyph else title
                item = QListWidgetItem(text, self)
                item.setData(ROUTE_ROLE, key)
        finally:
            self._syncing = False

    def keys(self) -> list[str]:
        result: list[str] = []
        for row in range(self.count()):
            item = self.item(row)
            key = item.data(ROUTE_ROLE) if item is not None else None
            if key:
                result.append(str(key))
        return result

    def select_key(self, key: str) -> bool:
        """按路由键选中（不发 ``route_selected``，避免回环）。"""
        for row in range(self.count()):
            item = self.item(row)
            if item is not None and str(item.data(ROUTE_ROLE)) == key:
                self._syncing = True
                try:
                    self.setCurrentRow(row)
                finally:
                    self._syncing = False
                return True
        return False

    def current_key(self) -> str:
        item = self.currentItem()
        if item is None:
            return ""
        return str(item.data(ROUTE_ROLE) or "")

    # ---- 交互 -----------------------------------------------------------
    def _on_row_changed(self, row: int) -> None:
        if self._syncing or row < 0:
            return
        item = self.item(row)
        if item is None:
            return
        key = str(item.data(ROUTE_ROLE) or "")
        if key:
            self.route_selected.emit(key)
