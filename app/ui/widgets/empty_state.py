"""空状态控件：功能区还没有内容时的占位说明。

用途：让 V1–V5 期间的每个页面都有"看得见的真实布局"，
而不是一行干巴巴的文字；同时明确标注后续版本会在哪里补什么。
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget


class EmptyState(QWidget):
    """图标 + 标题 + 描述 + 版本提示（+ 可选操作按钮）。

    Args:
        title: 主提示，例如"播放列表为空"。
        description: 补充说明，例如"支持拖入文件或通过 V2 的打开按钮添加"。
        hint: 版本标注，例如"待 V2 实现"。
        parent: 父控件。
    """

    def __init__(
        self,
        title: str,
        description: str = "",
        hint: str = "",
        glyph: str = "🎬",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("EmptyState")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(120)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 20, 16, 20)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.glyph_label = QLabel(glyph, self)
        self.glyph_label.setObjectName("EmptyGlyph")
        self.glyph_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.glyph_label)

        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("EmptyTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        self.description_label = QLabel(description, self)
        self.description_label.setObjectName("EmptyDescription")
        self.description_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.description_label.setWordWrap(True)
        self.description_label.setVisible(bool(description))
        layout.addWidget(self.description_label)

        self.hint_label = QLabel(hint, self)
        self.hint_label.setObjectName("EmptyHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_label.setWordWrap(True)
        self.hint_label.setVisible(bool(hint))
        layout.addWidget(self.hint_label)

        self.action_button = QPushButton("", self)
        self.action_button.setVisible(False)
        layout.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignCenter)
        self._action: Callable[[], None] | None = None
        self.action_button.clicked.connect(self._on_action_clicked)

    # ---- 运行时更新 -----------------------------------------------------
    def set_text(self, title: str | None = None, description: str | None = None, hint: str | None = None) -> None:
        if title is not None:
            self.title_label.setText(title)
        if description is not None:
            self.description_label.setText(description)
            self.description_label.setVisible(bool(description))
        if hint is not None:
            self.hint_label.setText(hint)
            self.hint_label.setVisible(bool(hint))

    def set_action(self, text: str, callback: Callable[[], None]) -> None:
        """配置一个可点击的行动按钮（例如"打开文件"）。"""
        self._action = callback
        self.action_button.setText(text)
        self.action_button.setVisible(True)

    def _on_action_clicked(self) -> None:
        if self._action is not None:
            self._action()

    # ---- 可收缩模式（S2）------------------------------------------------
    def fit_wrapped_heights(self) -> int:
        """把换行标签的**最小高**钉到它按当前宽度需要的高度，返回三者之和。

        为什么需要：``QLabel(wordWrap=True)`` 的 ``minimumSizeHint().height()`` 只按
        "一行"报；而本控件的布局对齐是 ``AlignCenter`` —— 项按 ``sizeHint`` 高度摆放，
        **不吃** ``heightForWidth``。窄栏里说明文字换到 3 行时，标签只拿到 2 行高度，
        文字被截掉下半截（实测 1040×660 双栏：需要 43px，实得 28px，
        现象就是"说明行断在『进度、速』"）。

        由宿主在 resize 时调用（本控件不自己定时重算，避免和滚动/栈布局抢节奏）。
        """
        total = 0
        for label in (
            self.glyph_label,
            self.title_label,
            self.description_label,
            self.hint_label,
        ):
            if not label.isVisible():
                continue
            # ★ 先清掉上一次钉的最小高：``QLabel.heightForWidth()`` 的实现里带着
            # ``max(minimumHeight, …)``，不清就是"只升不降"——窗口从 1040 放大到
            # 1600 之后说明文字仍然按 3 行占位（实测 hfw(260) 从 26 变成 43 且不再回落）。
            if label.minimumHeight():
                label.setMinimumHeight(0)
            need = label.minimumSizeHint().height()
            if label.wordWrap() and label.width() > 0:
                need = max(need, label.heightForWidth(label.width()))
            if label.minimumHeight() != need:
                label.setMinimumHeight(need)
            total += need
        return total

    def minimum_height_for(self, width: int) -> int:
        """假如本控件有 ``width`` 宽，它**需要**多高（换行按该宽度算）。

        为什么不用 ``layout().minimumSize()`` / ``label.heightForWidth(label.width())``：
        那两条都读**当前**几何 —— 控件被隐藏或正处于布局的中间态时，
        ``label.width()`` 停在早期某个窄值（实测 900 档 148，真实布局宽 462），
        按它算出来"需要两行"，于是把它藏起来；藏起来后宽度更不会更新，
        判断就自己把自己证成了（自激，实测最小高 107 → 122 且再也回不去）。

        这里把"宽度"当参数传进来，只问标签"给你这么宽你要多高"，
        与控件当前是否可见、当前几何是多少无关 —— 幂等、可重复求值。
        """
        layout = self.layout()
        width = max(0, int(width))
        if layout is None or width <= 0:
            return self.minimumSizeHint().height()
        margins = layout.contentsMargins()
        inner = max(1, width - margins.left() - margins.right())
        total = margins.top() + margins.bottom()
        count = 0
        for label in (
            self.glyph_label,
            self.title_label,
            self.description_label,
            self.hint_label,
        ):
            if label.isHidden():
                # 用 ``isHidden()`` 而不是 ``isVisible()``：后者连"父控件被隐藏"
                # 也算进去 —— 空状态自己被收起时四个标签全报不可见，
                # 需求高就退化成只剩上下边距（实测 40），下一轮判断又把它翻出来。
                continue
            count += 1
            if label.wordWrap():
                # 布局是 AlignCenter：项按 sizeHint 宽摆放，放不下才按可用宽换行
                wrap = min(max(1, label.sizeHint().width()), inner)
                # ``QLabel.heightForWidth()`` 内部带 ``max(minimumHeight, …)``
                # （本控件以前把最小高钉成 28 之后，再问 234 宽它仍答 28）——
                # 量之前先把最小高清掉，量完还原，否则"上一轮的结果"会污染这一轮。
                previous = label.minimumHeight()
                if previous:
                    label.setMinimumHeight(0)
                try:
                    need = label.heightForWidth(wrap)
                finally:
                    if previous:
                        label.setMinimumHeight(previous)
            else:
                need = label.sizeHint().height()
            total += max(int(need), label.minimumSizeHint().height())
        if not self.action_button.isHidden():
            count += 1
            total += self.action_button.sizeHint().height()
        total += layout.spacing() * max(0, count - 1)
        return total

    def allow_shrink(self, *, max_description_lines: int = 2) -> None:
        """让空状态在窄宽度下可收缩，同时保证文案仍可读（换行 + 限行）。

        为什么需要：`QLabel` 默认按"最长行/最长词"报最小宽度，
        长文案会把宿主面板撑到 300px+，最终把整页最小宽度顶穿（K16/K18 复发）。
        这里把各标签的最小宽度放开、宽度策略设为 Ignored，并给说明文字限行，
        避免"缩得过小把文字压成一条竖线"。
        """
        from PySide6.QtWidgets import QSizePolicy

        self.setMinimumWidth(0)
        for label in (self.glyph_label, self.title_label, self.description_label, self.hint_label):
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        line_height = self.description_label.fontMetrics().lineSpacing() or 16
        self.description_label.setMaximumHeight(line_height * max(int(max_description_lines), 1) + 6)
        self.title_label.setMaximumHeight((self.title_label.fontMetrics().lineSpacing() or 16) * 2 + 6)
