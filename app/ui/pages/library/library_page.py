"""媒体库页面（V5）：列表 + 搜索/筛选 + 导入 + 播放/定位 + 重新定位 + 删除。

约束：本页不做业务逻辑——入库/查询/状态同步全在 `MediaLibraryService`；
本页只做展示与意图转换（通过 `on_play` 回调把文件交给播放中心）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.services.library.media_library import (
    ORIGINS,
    ORIGIN_COURSE,
    ORIGIN_IMAGE,
    ORIGIN_MANUAL,
    ORIGIN_VIDEO,
    STATUSES,
    STATUS_AVAILABLE,
    STATUS_MISSING,
    STATUS_RELOCATED,
    MediaItem,
    MediaLibraryService,
)
from app.ui.widgets.empty_state import EmptyState
from app.ui.widgets.section_header import SectionHeader

COLUMNS: tuple[str, ...] = ("标题", "时长", "大小", "来源", "添加时间", "状态")

ORIGIN_LABELS: dict[str, str] = {
    ORIGIN_VIDEO: "视频",
    ORIGIN_IMAGE: "图片",
    ORIGIN_COURSE: "课程",
    ORIGIN_MANUAL: "手动导入",
}
STATUS_LABELS: dict[str, str] = {
    STATUS_AVAILABLE: "可用",
    STATUS_MISSING: "文件缺失",
    STATUS_RELOCATED: "已重定位",
}


def format_duration(ms: int) -> str:
    if ms <= 0:
        return "-"
    total = int(ms // 1000)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def format_size(size: int) -> str:
    if size <= 0:
        return "-"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


class LibraryPage(QWidget):
    """媒体库页面。

    Args:
        library: 媒体库服务；``None`` 时只显示空状态（V1 行为）。
        on_play: 双击/回车/「播放」时把路径交给播放中心。
    """

    def __init__(
        self,
        library: MediaLibraryService | None = None,
        *,
        on_play: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("LibraryPage")
        self._logger = logging.getLogger("unifiedmedia.ui.library")
        self.library = library
        self._on_play = on_play
        self._items: list[MediaItem] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        self.header = SectionHeader("媒体库", "下载入库与手动导入的媒体 · 双击交给播放中心", self)
        self.refresh_button = QPushButton("刷新", self)
        self.refresh_button.clicked.connect(self.refresh)
        self.header.add_trailing(self.refresh_button)
        root.addWidget(self.header)

        root.addWidget(self._build_toolbar(), 0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        # 别名：既有 GUI 用例（V1）用 main_splitter 断言两栏结构，保持兼容
        self.main_splitter = self.splitter
        self.splitter.setObjectName("LibrarySplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_table_panel())
        self.splitter.addWidget(self._build_detail_panel())
        self.splitter.setStretchFactor(0, 4)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([760, 240])
        root.addWidget(self.splitter, 1)

        self.refresh()

    # ---- 工具条 ---------------------------------------------------------
    def _build_toolbar(self) -> QWidget:
        bar = QFrame(self)
        bar.setObjectName("ContentPanel")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(6)

        self.search_input = QLineEdit(bar)
        self.search_input.setPlaceholderText("搜索标题 / 路径")
        self.search_input.setMinimumWidth(110)
        self.search_input.textChanged.connect(self.refresh)
        layout.addWidget(self.search_input, 1)

        self.origin_filter = QComboBox(bar)
        self.origin_filter.addItem("全部类型", "")
        for origin in ORIGINS:
            self.origin_filter.addItem(ORIGIN_LABELS.get(origin, origin), origin)
        self.origin_filter.currentIndexChanged.connect(self.refresh)
        layout.addWidget(self.origin_filter)

        self.status_filter = QComboBox(bar)
        self.status_filter.addItem("全部状态", "")
        for status in STATUSES:
            self.status_filter.addItem(STATUS_LABELS.get(status, status), status)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        layout.addWidget(self.status_filter)

        for text, tip, slot in (
            ("导入文件…", "把已有媒体加入库", self.import_files),
            ("播放", "交给播放中心", self.play_selected),
            ("打开目录", "在资源管理器中显示", self.reveal_selected),
            ("重新定位…", "文件被移动后重新关联", self.relocate_selected),
            ("删除记录", "只删记录，不删文件", self.delete_selected),
        ):
            button = QPushButton(text, bar)
            button.setToolTip(tip)
            button.setMinimumWidth(64)
            button.setMaximumWidth(96)
            button.clicked.connect(slot)
            layout.addWidget(button)

        return bar

    # ---- 列表 / 详情 -----------------------------------------------------
    def _build_table_panel(self) -> QWidget:
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)

        self.count_label = QLabel("0 项", frame)
        self.count_label.setObjectName("PlaceholderHint")
        layout.addWidget(self.count_label)

        self.table = QTableWidget(0, len(COLUMNS), frame)
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemDoubleClicked.connect(lambda _item: self.play_selected())
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.table, 1)

        self.empty_state = EmptyState(
            "媒体库为空",
            "下载完成的文件会自动入库；也可以用「导入文件…」加入已有媒体。",
            "",
            glyph="▤",
            parent=frame,
        )
        self.empty_state.setMaximumHeight(90)
        layout.addWidget(self.empty_state, 0)
        return frame

    def _build_detail_panel(self) -> QWidget:
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        frame.setMinimumWidth(180)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(4)

        caption = QLabel("详情", frame)
        caption.setObjectName("SectionTitle")
        layout.addWidget(caption)

        self.detail_label = QLabel("未选择条目", frame)
        self.detail_label.setObjectName("PlaceholderHint")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail_label, 1)
        return frame

    # ---- 数据 -----------------------------------------------------------
    def refresh(self) -> None:
        if self.library is None:
            self._items = []
        else:
            self._items = self.library.list_items(
                search=self.search_input.text().strip(),
                origin=str(self.origin_filter.currentData() or ""),
                status=str(self.status_filter.currentData() or ""),
            )
        self._render()

    def _render(self) -> None:
        self.table.setRowCount(0)
        for item in self._items:
            row = self.table.rowCount()
            self.table.insertRow(row)
            values = (
                item.title or Path(item.path).name,
                format_duration(item.duration_ms),
                format_size(item.size),
                ORIGIN_LABELS.get(item.origin, item.origin),
                item.added_at.replace("T", " "),
                STATUS_LABELS.get(item.status, item.status),
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item.item_id)
                    cell.setToolTip(item.path)
                self.table.setItem(row, column, cell)

        self.empty_state.setVisible(not self._items)
        self.count_label.setText(f"{len(self._items)} 项")
        if self._items:
            self.table.selectRow(0)

    def _on_selection_changed(self) -> None:
        item = self.selected_item()
        if item is not None:
            self._show_detail(item)

    def _show_detail(self, item: MediaItem) -> None:
        self.detail_label.setText(
            "\n".join(
                [
                    f"标题：{item.title or Path(item.path).name}",
                    f"路径：{item.path}",
                    f"时长：{format_duration(item.duration_ms)} · 大小：{format_size(item.size)}",
                    f"来源：{ORIGIN_LABELS.get(item.origin, item.origin)}"
                    + (f" · {item.source_url}" if item.source_url else ""),
                    f"状态：{STATUS_LABELS.get(item.status, item.status)}",
                    f"播放进度：{item.play_position_seconds:.1f}s",
                ]
            )
        )

    def selected_item(self) -> MediaItem | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        cell = self.table.item(row, 0)
        if cell is None:
            return None
        item_id = cell.data(Qt.ItemDataRole.UserRole)
        for item in self._items:
            if item.item_id == item_id:
                return item
        return None

    # ---- 动作 -----------------------------------------------------------
    def import_files(self) -> None:
        if self.library is None:
            return
        paths, _filter = QFileDialog.getOpenFileNames(self, "导入媒体文件", "", "媒体文件 (*.*)")
        if not paths:
            return
        added = 0
        for path in paths:
            if self.library.add_from_download(final_path=path, origin=ORIGIN_MANUAL) is not None:
                added += 1
        self.refresh()
        self.header.set_subtitle(f"已导入 {added} 个文件")

    def play_selected(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        if not Path(item.path).is_file():
            self.header.set_subtitle("文件缺失：请用「重新定位…」指定新路径")
            self.library.refresh_status() if self.library else None
            self.refresh()
            return
        if self._on_play is not None:
            self._on_play(item.path)

    def reveal_selected(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        folder = Path(item.path).parent
        if folder.is_dir():
            try:
                os.startfile(str(folder))  # noqa: S606 - Windows 资源管理器
            except OSError:
                self._logger.exception("打开目录失败：%s", folder)

    def relocate_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.library is None:
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, "重新定位文件", str(Path(item.path).parent), "媒体文件 (*.*)"
        )
        if not path:
            return
        updated = self.library.relocate(item.item_id, path)
        self.refresh()
        if updated is None:
            QMessageBox.warning(self, "重新定位失败", "目标文件不存在或不可读。")

    def delete_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.library is None:
            return
        answer = QMessageBox.question(
            self, "删除记录", f"从媒体库移除「{item.title or Path(item.path).name}」？\n（不会删除磁盘文件）"
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.library.delete(item.item_id)
        self.refresh()

    def sync_status(self) -> int:
        """扫描文件系统并刷新（启动/手动刷新）。"""
        if self.library is None:
            return 0
        changed = self.library.refresh_status()
        self.refresh()
        return changed

    # ---- 测试辅助 -------------------------------------------------------
    def item_count(self) -> int:
        return self.table.rowCount()

    def titles(self) -> list[str]:
        return [self.table.item(row, 0).text() for row in range(self.table.rowCount())]
