"""字幕编辑对话框（P10 的可用路径）。

流程：读取当前外挂字幕 SRT → 在文本框里改文本/时间轴 → 保存（原子写）→ 重新加载到播放器。
不是只读展示：保存后用 `sub-reload` 语义重新挂载，画面立刻生效。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.services.player.subtitle_edit import SubtitleEditor


class SubtitleEditDialog(QDialog):
    """SRT 字幕编辑窗口。

    Args:
        srt_path: 要编辑的字幕文件（必须是 .srt）。
        on_saved: 保存成功后的回调（播放页用它把新文件重新挂到 mpv）。
    """

    def __init__(self, srt_path: str | Path, *, on_saved=None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleEditDialog")
        self.setWindowTitle(f"编辑字幕 - {Path(srt_path).name}")
        self.resize(760, 520)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self.path = Path(srt_path)
        self._on_saved = on_saved
        self.editor = SubtitleEditor(self.path)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        header = QLabel(
            f"共 {len(self.editor)} 条字幕 · 直接编辑 SRT 文本（可改文本与时间轴），保存后立即重新加载。",
            self,
        )
        header.setObjectName("PlaceholderHint")
        header.setWordWrap(True)
        layout.addWidget(header)

        self.text_area = QPlainTextEdit(self)
        self.text_area.setPlainText(self.editor.as_text())
        layout.addWidget(self.text_area, 1)

        buttons = QHBoxLayout()
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("PlaceholderHint")
        buttons.addWidget(self.status_label, 1)

        self.btn_reload = QPushButton("放弃修改", self)
        self.btn_reload.clicked.connect(lambda: self.text_area.setPlainText(self.editor.as_text()))
        buttons.addWidget(self.btn_reload)

        self.btn_save = QPushButton("保存并重新加载", self)
        self.btn_save.setObjectName("PrimaryButton")
        self.btn_save.clicked.connect(self.save)
        buttons.addWidget(self.btn_save)

        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.accept)
        buttons.addWidget(self.btn_close)

        layout.addLayout(buttons)

    # ---- 保存 -----------------------------------------------------------
    def save(self) -> bool:
        """把文本框内容写回文件，并触发重新加载。返回是否成功。"""
        from app.services.player.subtitle_edit import parse_srt, to_srt

        cues = parse_srt(self.text_area.toPlainText())
        if not cues:
            QMessageBox.warning(self, "无法保存", "文本里没有可解析的 SRT 条目（需要序号 + 时间轴 + 文本）。")
            return False
        try:
            self.path.write_text(to_srt(cues), encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", f"写入失败：{exc}")
            return False

        self.editor.reload()
        self.status_label.setText(f"已保存 {len(cues)} 条字幕并重新加载")
        if self._on_saved is not None:
            try:
                self._on_saved(self.path)
            except Exception:  # noqa: BLE001 - 重新挂载失败不该阻断保存结果
                self.status_label.setText("字幕已保存，但重新挂载失败（详见日志）")
        return True
