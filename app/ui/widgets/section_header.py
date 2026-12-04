"""区块标题控件：页面/面板顶部的一行标题 + 说明 + 右侧操作区。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget


class SectionHeader(QWidget):
    """标题区。

    Args:
        title: 主标题（中文）。
        subtitle: 副标题/说明，可为空。
        parent: 父控件。
    """

    def __init__(self, title: str, subtitle: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SectionHeader")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 8)
        outer.setSpacing(12)

        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(2)

        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("SectionTitle")
        text_column.addWidget(self.title_label)

        self.subtitle_label = QLabel(subtitle, self)
        self.subtitle_label.setObjectName("SectionSubtitle")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setVisible(bool(subtitle))
        text_column.addWidget(self.subtitle_label)

        outer.addLayout(text_column, 1)

        self._trailing = QWidget(self)
        self._trailing_layout = QHBoxLayout(self._trailing)
        self._trailing_layout.setContentsMargins(0, 0, 0, 0)
        self._trailing_layout.setSpacing(8)
        self._trailing_layout.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self._trailing, 0)

    # ---- 运行时更新 -----------------------------------------------------
    def set_title(self, title: str) -> None:
        self.title_label.setText(title)

    def set_subtitle(self, subtitle: str) -> None:
        self.subtitle_label.setText(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))

    def add_trailing(self, widget: QWidget) -> None:
        """在标题右侧追加操作控件（按钮/下拉框等）。"""
        self._trailing_layout.addWidget(widget)

    def trailing_widget(self) -> QWidget:
        return self._trailing
