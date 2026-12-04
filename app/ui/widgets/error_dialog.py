"""统一错误对话框。

规则（与交接包"统一错误提示"要求对齐）：
- 用户看到的永远是**中文可操作摘要**，技术细节折叠在"详情"里；
- 详情区可一键复制，方便用户反馈；
- 提供"打开日志文件夹"，让用户能自己找到完整堆栈；
- 绝不用裸异常文本当标题。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.models.errors import LEVEL_ERROR, ErrorReport


class ErrorDialog(QDialog):
    """错误详情对话框。

    Args:
        report: 由服务层/异常钩子构造的错误报告。
        parent: 父窗口。
    """

    def __init__(self, report: ErrorReport, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.report = report
        self.setObjectName("ErrorDialog")
        self.setWindowTitle("出错了" if report.level == LEVEL_ERROR else "提示")
        self.setModal(True)
        self.resize(620, 260)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        summary = QLabel(report.summary, self)
        summary.setObjectName("DialogSummary")
        summary.setWordWrap(True)
        layout.addWidget(summary)

        meta_parts = [f"时间：{report.happened_at}"]
        if report.source:
            meta_parts.append(f"来源：{report.source}")
        meta = QLabel(" · ".join(meta_parts), self)
        meta.setObjectName("EmptyHint")
        layout.addWidget(meta)

        # --- 详情折叠区 ---
        self.toggle_button = QPushButton("展开详情", self)
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(False)
        self.toggle_button.toggled.connect(self._on_toggle_details)
        layout.addWidget(self.toggle_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.details_edit = QPlainTextEdit(self)
        self.details_edit.setReadOnly(True)
        self.details_edit.setPlainText(report.details or "（无额外技术细节）")
        self.details_edit.setVisible(False)
        self.details_edit.setMinimumHeight(120)
        layout.addWidget(self.details_edit, 1)

        # --- 底部按钮 ---
        buttons = QHBoxLayout()
        buttons.setSpacing(8)

        self.copy_button = QPushButton("复制详情", self)
        self.copy_button.clicked.connect(self.copy_details)
        buttons.addWidget(self.copy_button)

        self.open_log_button = QPushButton("打开日志文件夹", self)
        self.open_log_button.setEnabled(bool(report.log_path))
        self.open_log_button.clicked.connect(self.open_log_folder)
        buttons.addWidget(self.open_log_button)

        buttons.addStretch(1)

        self.close_button = QPushButton("关闭", self)
        self.close_button.setObjectName("PrimaryButton")
        self.close_button.clicked.connect(self.accept)
        buttons.addWidget(self.close_button)

        layout.addLayout(buttons)

    # ---- 交互 -----------------------------------------------------------
    def _on_toggle_details(self, expanded: bool) -> None:
        self.details_edit.setVisible(expanded)
        self.toggle_button.setText("收起详情" if expanded else "展开详情")
        if expanded:
            self.resize(self.width(), max(self.height(), 460))

    def details_text(self) -> str:
        """复制/测试用的完整文本。"""
        return "\n".join(
            part for part in (
                self.report.summary,
                f"来源：{self.report.source}" if self.report.source else "",
                f"时间：{self.report.happened_at}",
                self.report.details,
            ) if part
        )

    def copy_details(self) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.details_text())

    def open_log_folder(self) -> None:
        """打开日志所在目录（找不到时退回数据目录）。"""
        if not self.report.log_path:
            return
        target = Path(self.report.log_path)
        folder = target if target.is_dir() else target.parent
        if not folder.exists():
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ---- 便捷构造 -------------------------------------------------------
    @classmethod
    def from_message(
        cls,
        parent: QWidget | None,
        summary: str,
        details: str = "",
        *,
        source: str = "",
        log_path: str = "",
    ) -> "ErrorDialog":
        report = ErrorReport(summary=summary, details=details, source=source, log_path=log_path)
        return cls(report, parent)


__all__ = ["ErrorDialog"]
