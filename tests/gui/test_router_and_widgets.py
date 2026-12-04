"""GUI 测试：路由与通用控件（offscreen）。"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLabel, QStackedWidget, QWidget

from app.models.errors import ErrorReport
from app.ui.shell.router import PageRouter, Route
from app.ui.widgets.empty_state import EmptyState
from app.ui.widgets.error_dialog import ErrorDialog
from app.ui.widgets.section_header import SectionHeader
from app.ui.widgets.toast import Toast

pytestmark = pytest.mark.gui


# ---- 路由 ------------------------------------------------------------------
def _make_stack_page(name: str) -> QWidget:
    page = QWidget()
    page.setObjectName(name)
    return page


def test_router_lazy_creation(qtbot) -> None:
    stack = QStackedWidget()
    qtbot.addWidget(stack)
    created: list[str] = []

    def factory(key: str):
        def _make() -> QWidget:
            created.append(key)
            return _make_stack_page(f"{key}Page")

        return _make

    router = PageRouter(stack)
    router.register_all(
        [
            Route(key="a", title="A", factory=factory("a")),
            Route(key="b", title="B", factory=factory("b")),
        ]
    )

    assert created == [], "注册路由不应创建页面"
    router.navigate("a")
    assert created == ["a"]
    router.navigate("a")
    assert created == ["a"], "重复导航不得重建页面"
    router.navigate("b")
    assert created == ["a", "b"]
    assert stack.count() == 2


def test_router_alias_shares_one_page(qtbot) -> None:
    stack = QStackedWidget()
    qtbot.addWidget(stack)
    holder: dict[str, QWidget] = {}

    def make_workbench() -> QWidget:
        page = _make_stack_page("workbenchPage")
        holder["page"] = page
        return page

    router = PageRouter(stack)
    router.register(Route(key="workbench", title="工作台", factory=make_workbench))
    router.register(Route(key="player", title="播放中心", target="workbench", mode="player"))
    router.register(Route(key="downloader", title="下载中心", target="workbench", mode="downloader"))

    router.navigate("player")
    router.navigate("downloader")
    router.navigate("workbench")

    assert stack.count() == 1, f"别名不应产生新页面，实际 {stack.count()}"
    assert router.created_keys() == ["workbench"]
    assert router.page("player") is holder["page"]
    assert router.current_key == "workbench"


def test_router_rejects_duplicate_key(qtbot) -> None:
    stack = QStackedWidget()
    qtbot.addWidget(stack)
    router = PageRouter(stack)
    router.register(Route(key="a", title="A", factory=lambda: _make_stack_page("a")))

    with pytest.raises(ValueError):
        router.register(Route(key="a", title="A2", factory=lambda: _make_stack_page("a2")))


def test_router_unknown_key_raises(qtbot) -> None:
    stack = QStackedWidget()
    qtbot.addWidget(stack)
    router = PageRouter(stack)

    with pytest.raises(KeyError):
        router.navigate("nope")


def test_router_focus_mode_hook(qtbot) -> None:
    """路由到达后应调用页面的 set_focus_mode。"""
    stack = QStackedWidget()
    qtbot.addWidget(stack)
    modes: list[str] = []

    class _Page(QWidget):
        def set_focus_mode(self, mode: str) -> None:
            modes.append(mode)

    page = _Page()
    router = PageRouter(stack)
    router.register(Route(key="wb", title="WB", factory=lambda: page))
    router.register(Route(key="p", title="P", target="wb", mode="player"))

    router.navigate("p")
    router.navigate("wb")

    assert modes == ["player"], "只有显式带 mode 的别名路由才触发 focus 切换"


# ---- 控件 ------------------------------------------------------------------
def test_section_header_updates(qtbot) -> None:
    header = SectionHeader("标题", "说明")
    qtbot.addWidget(header)

    assert header.title_label.text() == "标题"
    assert not header.subtitle_label.isHidden(), "有副标题时应显示"

    header.set_title("新标题")
    header.set_subtitle("")
    assert header.title_label.text() == "新标题"
    assert header.subtitle_label.isHidden(), "副标题置空后应隐藏"

    extra = QLabel("右侧")
    header.add_trailing(extra)
    assert extra.parent() is not None


def test_empty_state_action(qtbot) -> None:
    state = EmptyState("空", "描述", "待 V2 实现")
    qtbot.addWidget(state)
    clicked: list[bool] = []
    state.set_action("立即打开", lambda: clicked.append(True))

    assert state.hint_label.text() == "待 V2 实现"
    assert state.action_button.isHidden() is False, "配置了 action 后按钮应显示（未被 hide）"
    state.action_button.click()
    assert clicked == [True]


def test_error_dialog_construction_and_details(qtbot) -> None:
    report = ErrorReport(
        summary="下载失败：网络不可用",
        details="URLError: connection reset",
        source="downloader",
        log_path="D:/data/logs/unifiedmedia.log",
    )
    dialog = ErrorDialog(report)
    qtbot.addWidget(dialog)

    assert dialog.report is report
    assert dialog.details_edit.isHidden(), "详情默认折叠"
    dialog.toggle_button.click()
    assert not dialog.details_edit.isHidden(), "点击后详情应展开"
    assert dialog.toggle_button.text() == "收起详情"

    text = dialog.details_text()
    assert "下载失败" in text
    assert "URLError" in text
    assert dialog.open_log_button.isEnabled()


def test_error_dialog_without_log_path_disables_button(qtbot) -> None:
    dialog = ErrorDialog(ErrorReport(summary="无日志"))
    qtbot.addWidget(dialog)

    assert not dialog.open_log_button.isEnabled()


def test_toast_stacks_and_dismisses(qtbot) -> None:
    host = QWidget()
    host.resize(800, 600)
    qtbot.addWidget(host)
    host.show()

    first = Toast(host, "第一条")
    second = Toast(host, "第二条")

    assert len(Toast._active) == 2
    assert second.y() > first.y(), "多条 Toast 必须垂直堆叠"

    first.dismiss()
    assert len(Toast._active) == 1
    Toast.clear_all()
    assert len(Toast._active) == 0


def test_toast_show_message_handles_none_parent() -> None:
    assert Toast.show_message(None, "不该崩") is None
