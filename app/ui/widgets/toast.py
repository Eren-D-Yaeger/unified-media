"""右上角浮动提示（Toast）。

用于"操作成功/失败/提醒"这类不需要打断用户的通知。

实现要点：
- 浮动在父控件右上角，多个 Toast 垂直堆叠，不遮住顶部栏以外的关键内容；
- 淡入淡出用 ``QGraphicsOpacityEffect`` + ``QPropertyAnimation``；
- 到时自动关闭；``QTimer.singleShot`` 到点即 dismiss，**不依赖动画是否执行**
  （离屏/CI 环境下没有合成器动画，功能仍需可测）。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QWidget

DEFAULT_DURATION_MS: int = 3200
MARGIN_PX: int = 16
SPACING_PX: int = 8

LEVEL_INFO: str = "info"
LEVEL_WARNING: str = "warning"
LEVEL_ERROR: str = "error"

_GLYPHS: dict[str, str] = {LEVEL_INFO: "ℹ", LEVEL_WARNING: "⚠", LEVEL_ERROR: "✕"}


def _is_alive(widget: QWidget) -> bool:
    """C++ 对象是否仍存在（QTimer 回调可能在控件销毁后才触发）。"""
    try:
        from shiboken6 import isValid
    except ImportError:  # pragma: no cover - 理论上 PySide6 一定带 shiboken6
        return True
    try:
        return bool(isValid(widget))
    except Exception:  # pragma: no cover
        return False


class Toast(QFrame):
    """单条浮动提示。

    典型用法::

        Toast.show_message(self, "已保存设置", level="info")
    """

    #: 当前仍显示在屏幕上的 Toast（按创建顺序，用于垂直堆叠）。
    _active: "list[Toast]" = []

    def __init__(
        self,
        parent: QWidget,
        text: str,
        *,
        level: str = LEVEL_INFO,
        duration_ms: int = DEFAULT_DURATION_MS,
        closable: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setProperty("level", level)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setWindowFlags(Qt.WindowType.Widget)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        self.glyph_label = QLabel(_GLYPHS.get(level, "•"), self)
        self.glyph_label.setObjectName("ToastGlyph")
        layout.addWidget(self.glyph_label, 0, Qt.AlignmentFlag.AlignTop)

        self.text_label = QLabel(text, self)
        self.text_label.setObjectName("ToastText")
        self.text_label.setWordWrap(True)
        layout.addWidget(self.text_label, 1)

        if closable:
            from PySide6.QtWidgets import QPushButton

            close_button = QPushButton("✕", self)
            close_button.setObjectName("ToastClose")
            close_button.setFlat(True)
            close_button.setFixedSize(18, 18)
            close_button.setCursor(Qt.CursorShape.PointingHandCursor)
            close_button.clicked.connect(self.dismiss)
            layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignTop)

        self._duration_ms = duration_ms
        self._closing = False

        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)
        self._animation = None

        self.setMaximumWidth(max(280, min(460, parent.width() - 2 * MARGIN_PX)))
        self.adjustSize()

        Toast._active.append(self)
        self._reposition_all()
        self.show()
        self.raise_()
        self._fade_to(1.0)

        if duration_ms > 0:
            QTimer.singleShot(duration_ms, self.dismiss)

        # 父控件尺寸变化时保持贴右上角
        parent.installEventFilter(self)

    # ---- 生命周期 -------------------------------------------------------
    @classmethod
    def show_message(
        cls,
        parent: QWidget | None,
        text: str,
        *,
        level: str = LEVEL_INFO,
        duration_ms: int = DEFAULT_DURATION_MS,
    ) -> "Toast | None":
        """便捷入口：父控件为空时静默跳过（例如窗口尚未创建）。"""
        if parent is None:
            return None
        return cls(parent, text, level=level, duration_ms=duration_ms)

    @property
    def text(self) -> str:
        return self.text_label.text()

    @property
    def level(self) -> str:
        value = self.property("level")
        return str(value) if value is not None else LEVEL_INFO

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt 命名)
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
            self._reposition_all()
        return super().eventFilter(watched, event)

    def _fade_to(self, value: float, duration_ms: int = 140) -> None:
        from PySide6.QtCore import QEasingCurve, QPropertyAnimation

        animation = QPropertyAnimation(self._effect, b"opacity", self)
        animation.setDuration(duration_ms)
        animation.setStartValue(self._effect.opacity())
        animation.setEndValue(value)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.start()
        self._animation = animation

    def dismiss(self) -> None:
        """立刻关闭（幂等）。"""
        if self._closing:
            return
        self._closing = True
        if self in Toast._active:
            Toast._active.remove(self)
        if not _is_alive(self):
            return
        self.hide()
        self._reposition_all()
        self.deleteLater()

    # ---- 布局 -----------------------------------------------------------
    def _reposition_all(self) -> None:
        parent = self.parentWidget()
        if parent is None or not _is_alive(parent):
            return
        top = MARGIN_PX
        for toast in Toast._active:
            if toast.parentWidget() is not parent or not _is_alive(toast):
                continue
            width = min(toast.sizeHint().width(), max(240, parent.width() - 2 * MARGIN_PX))
            height = toast.sizeHint().height()
            x = max(MARGIN_PX, parent.width() - width - MARGIN_PX)
            toast.setGeometry(x, top, width, height)
            top += height + SPACING_PX

    @classmethod
    def clear_all(cls) -> None:
        """测试用：清空全部 Toast。"""
        for toast in list(cls._active):
            toast.dismiss()
        cls._active.clear()
