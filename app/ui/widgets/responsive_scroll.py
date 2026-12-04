"""可拉伸滚动容器：内容横向铺满视口，窄/矮窗口里改为滚动而不是压扁控件。

为什么需要它（1.1.0 下载中心布局重构）：

1.0.0 为了让 1040×660 的窗口放得下，把页签内容包进了 ``setWidgetResizable(False)``
的滚动区——内层 widget 停在**自身 sizeHint 宽度**（QFormLayout 的自然宽），于是表单
只有 250~300px 宽，右侧大片空白（实测：1280 窗口下 URL 输入框只占视口 28.8%，
1920 下只剩 17.7%）。

本控件把策略反过来，两条规则同时成立：

1. ``setWidgetResizable(True)``：内层 widget 跟着视口变宽，``Expanding`` 的
   ``QLineEdit`` / ``QPlainTextEdit`` 横向铺满 —— 空间利用率随窗口增长；
2. 内层 widget 的**最小宽**钉到布局最小宽：视口比内容还窄时出现横向滚动条，
   控件保持自然宽度，绝不被压到 ``minimumSizeHint()`` 以下（= 不裁切）。

纵向是"能给多少给多少、给不下就滚"：内层高度 = ``max(视口, 布局最小高)``，
滚动区自身的纵向 SizePolicy 是 ``Ignored`` + 最小高度，所以页面最小高度可控
（1.0.0 的 659px 最小高度能力不能丢）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QScrollArea, QSizePolicy, QWidget

#: 滚动区默认最小高度（可压缩；给不下时由纵向滚动条接管）
DEFAULT_MINIMUM_HEIGHT: int = 110


class ResponsiveScrollArea(QScrollArea):
    """内容自适应宽度的滚动区（页签内容的标准容器）。

    Args:
        parent: 父控件。
        minimum_height: 滚动区自身的最小高度（影响页面最小高度，别给太大）。
        object_name: Qt 对象名（便于 QSS / 测试定位）。
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        minimum_height: int = DEFAULT_MINIMUM_HEIGHT,
        object_name: str = "TabScroll",
    ) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        # ★ 关键：内容跟随视口铺满（1.0.0 用 False，导致"左边一条、右边空白"）
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setMinimumHeight(max(0, int(minimum_height)))
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self.setMinimumWidth(0)

    # ---- 内容最小宽同步 ------------------------------------------------
    def setWidget(self, widget: QWidget | None) -> None:  # noqa: N802 (Qt 命名)
        super().setWidget(widget)
        self.refresh_content_minimum_width()

    def refresh_content_minimum_width(self) -> int:
        """把内层 widget 的最小宽钉到"布局最小宽"（只升不降，幂等）。

        为什么不能只在构造时算一次：QSS 是在 MainWindow ``__init__`` 末尾才 apply 的，
        构造期的 minimumSizeHint 反映的是**没有样式**的尺寸；带 padding 的复选框在
        样式生效后最小宽会变大，若沿用旧值，布局会把控件压到 minimumSizeHint 以下
        （1.0.0 真机实测 94 < 109）。
        """
        inner = self.widget()
        if inner is None:
            return 0
        inner.ensurePolished()
        layout = inner.layout()
        needed = inner.minimumSizeHint().width()
        if layout is not None:
            layout.activate()
            needed = max(needed, layout.minimumSize().width())
        needed = int(needed)
        if needed > inner.minimumWidth():
            inner.setMinimumWidth(needed)
        return max(needed, inner.minimumWidth())

    # ---- Qt 事件 -------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().showEvent(event)
        self.refresh_content_minimum_width()
