"""自适应表格控件：一列拉伸、其余列按内容自适应、最后一列不塌陷。

下载中心（1.1.0）有两张必须同时满足"宽度用满 + 高度看得见"的表：

* 任务队列：``# / 链接或标题 / 进度 / 速度 / 状态``
* 主页批量扫描结果：``勾选 / 标题 / 时长 / 上传者``（可选 ID / URL 列）

1.0.0 的做法是 ``setStretchLastSection(True)``：最后一列（状态/上传者）被拉成最宽，
真正有内容的"链接/标题"反而挤在左边，而且表格没有最小可见行数的概念，高度一被
压缩就只剩两行。本控件把这两点都固定下来：

1. ``stretch_column`` 承担全部多余宽度（其余列 ``ResizeToContents``）——
   表头按内容自适应，最后一列拿到自己需要的最小宽度，**不会塌陷成 0**；
2. ``min_visible_rows`` 给表格一个"至少看得见 N 行"的最小高度（在 QSS 生效后
   按真实行高重算），窗口够高时再由布局拉伸给更多行；
3. 只读、整行选中、交替底色、无竖表头 —— 两张表行为一致。
"""

from __future__ import annotations

from typing import Iterable, Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QSizePolicy,
    QTableWidget,
    QWidget,
)

#: 行高下限（px）：QSS 里表格单元格的 padding 让默认行高偏矮
MIN_ROW_HEIGHT: int = 28
#: 列宽下限（px，用户可拖动的下限）
MIN_SECTION_WIDTH: int = 44


class AdaptiveTable(QTableWidget):
    """按内容分配列宽的只读表格。

    Args:
        columns: 表头文字。
        parent: 父控件。
        stretch_column: 吃掉全部多余宽度的列（通常是"标题/链接"），越界时退回最后一列。
        min_visible_rows: 至少保证可见的行数（0 = 不管理最小高度）。
        fixed_widths: ``{列索引: 初始像素宽}`` —— 这些列改为可拖动 + 固定初始宽度
            （长 URL 这类列不能按内容撑开）。
        object_name: Qt 对象名（QSS / 测试定位用）。
    """

    def __init__(
        self,
        columns: Iterable[str],
        parent: QWidget | None = None,
        *,
        stretch_column: int = 1,
        min_visible_rows: int = 0,
        fixed_widths: Mapping[int, int] | None = None,
        object_name: str = "",
    ) -> None:
        titles = list(columns)
        super().__init__(0, len(titles), parent)
        if object_name:
            self.setObjectName(object_name)
        self.setHorizontalHeaderLabels(titles)

        self.verticalHeader().setVisible(False)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setShowGrid(True)
        self.verticalHeader().setDefaultSectionSize(MIN_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._stretch_column = stretch_column
        self._min_visible_rows = max(0, int(min_visible_rows))
        self._fixed_widths: dict[int, int] = dict(fixed_widths or {})
        self.apply_header_modes()

    # ---- 列宽策略 ------------------------------------------------------
    def set_stretch_column(self, column: int) -> None:
        self._stretch_column = int(column)
        self.apply_header_modes()

    def set_fixed_width(self, column: int, width: int) -> None:
        """把某列改成"可拖动 + 初始宽度固定"（长 URL / ID 这类列）。"""
        self._fixed_widths[int(column)] = max(MIN_SECTION_WIDTH, int(width))
        self.apply_header_modes()

    def clear_fixed_widths(self) -> None:
        self._fixed_widths.clear()
        self.apply_header_modes()

    def apply_header_modes(self) -> None:
        """按内容自适应；只有 ``stretch_column`` 拉伸，最后一列保持自身宽度。"""
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(MIN_SECTION_WIDTH)
        header.setSectionsMovable(False)
        count = self.columnCount()
        stretch = self._stretch_column if 0 <= self._stretch_column < count else count - 1
        for column in range(count):
            if column in self._fixed_widths:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
                self.setColumnWidth(column, self._fixed_widths[column])
            elif column == stretch:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
            else:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)

    # ---- 最小可见行数 --------------------------------------------------
    def set_min_visible_rows(self, rows: int) -> None:
        self._min_visible_rows = max(0, int(rows))

    def minimum_rows_height(self, rows: int | None = None) -> int:
        """``rows`` 行 + 表头 + 边框所需的高度（px）。"""
        wanted = self._min_visible_rows if rows is None else max(0, int(rows))
        row_height = max(self.verticalHeader().defaultSectionSize(), MIN_ROW_HEIGHT)
        header_height = self.horizontalHeader().sizeHint().height()
        return wanted * row_height + header_height + 2 * self.frameWidth() + 2

    def ensure_minimum_height(self) -> int:
        """把最小高度钉到 ``min_visible_rows``（QSS 生效后行高会变，需要重算）。"""
        if self._min_visible_rows <= 0:
            return self.minimumHeight()
        height = self.minimum_rows_height()
        if height > self.minimumHeight():
            self.setMinimumHeight(height)
        return self.minimumHeight()

    # ---- 度量（供测试与自检）-------------------------------------------
    def visible_rows(self) -> float:
        """当前高度大约能完整显示多少行（含表头占位，返回浮点便于断言）。"""
        row_height = max(self.verticalHeader().defaultSectionSize(), MIN_ROW_HEIGHT)
        available = self.height() - self.horizontalHeader().height() - 2 * self.frameWidth()
        return max(0.0, available) / float(row_height)

    def data_width(self) -> int:
        """除拉伸列以外，其余列占用宽度之和（判断"最后一列没塌陷"）。"""
        total = 0
        count = self.columnCount()
        stretch = self._stretch_column if 0 <= self._stretch_column < count else count - 1
        for column in range(count):
            if column != stretch:
                total += self.columnWidth(column)
        return total

    # ---- Qt 事件 -------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().showEvent(event)
        self.ensure_minimum_height()
