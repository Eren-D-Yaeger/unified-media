"""GUI 测试：统一主窗口外壳（offscreen）。

覆盖 V1 验收点：
1. 窗口能起、五项导航齐全；
2. 五项导航都能到达，且页面**不重建**、播放器/下载器对象唯一；
3. 工作台 QSplitter 存在且两侧非空，可拖动（尺寸可改）；
4. 主题切换不崩且立即生效；
5. 事件总线 -> UI 桥接可用（状态栏/Toast/错误对话框）。
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app.models.errors import ErrorReport
from app.services.events.event_bus import TOPIC_ERROR_RAISED, TOPIC_STATUS_TEXT
from app.ui.pages.downloader.downloader_page import DownloaderPage
from app.ui.pages.player.player_page import PlayerPage
from app.ui.pages.workbench.workbench_page import (
    MODE_BOTH,
    MODE_DOWNLOADER,
    MODE_PLAYER,
    WorkbenchPage,
)
from app.ui.shell.main_window import NAV_ENTRIES, MainWindow
from app.ui.widgets.error_dialog import ErrorDialog
from app.ui.widgets.toast import Toast

pytestmark = pytest.mark.gui

#: 让 Qt 跑完一次布局（offscreen 下布局是延迟执行的）
LAYOUT_SETTLE_MS_TEST: int = 50


# ---- 1. 启动与导航结构 -----------------------------------------------------
def test_window_starts_with_five_nav_items(window: MainWindow) -> None:
    assert window.isVisible()
    assert window.side_nav.count() == 5, f"导航项应为 5 个，实际 {window.side_nav.count()}"
    assert window.side_nav.keys() == [key for key, _title, _glyph in NAV_ENTRIES]
    assert window.router.current_key == "workbench", "默认首页必须是工作台"


def test_single_qapplication_is_reused(qtbot, context) -> None:
    """真正验证"只有唯一一个 QApplication"（QA S6）。

    ① `create_application()` 两次返回**同一对象**（`is`）；
    ② `QApplication.instance()` 与它同一；
    ③ 连续构造两个 MainWindow 之后依然是同一个实例（没有偷偷 new 第二个）。
    """
    from app.main import create_application

    first_app = create_application()
    second_app = create_application()

    assert first_app is second_app, "create_application() 必须复用同一个 QApplication"
    assert QApplication.instance() is first_app

    first = MainWindow(context=context)
    second = MainWindow(context=context)
    qtbot.addWidget(first)
    qtbot.addWidget(second)

    assert QApplication.instance() is first_app, "构造窗口不得产生新的 QApplication"
    assert first.windowTitle().startswith("UnifiedMedia")
    assert second.windowTitle().startswith("UnifiedMedia")

    first.close()
    second.close()


# ---- 2. 五项导航可达 + 页面不重建 ------------------------------------------
@pytest.mark.parametrize(
    ("key", "expected_mode"),
    [
        ("workbench", MODE_BOTH),
        ("player", MODE_PLAYER),
        ("downloader", MODE_DOWNLOADER),
        ("library", None),
        ("settings", None),
    ],
)
def test_every_nav_route_is_reachable(window: MainWindow, key: str, expected_mode: str | None) -> None:
    window.navigate(key)

    assert window.router.current_key == key
    assert window.side_nav.current_key() == key
    assert window.router.current_page() is not None

    workbench = window.workbench_page
    assert workbench is not None
    if expected_mode is not None:
        assert workbench.mode == expected_mode
    if key == "workbench":
        assert workbench.visible_panel_names() == ["player", "downloader"]
    elif key == "player":
        assert workbench.visible_panel_names() == ["player"]
    elif key == "downloader":
        assert workbench.visible_panel_names() == ["downloader"]


def test_navigation_never_rebuilds_pages(window: MainWindow) -> None:
    """遍历全部导航项后，真实页面只被创建一次（3 个：workbench/library/settings）。"""
    player = window.player_page
    downloader = window.downloader_page

    for key in ("workbench", "player", "downloader", "library", "settings", "workbench"):
        window.navigate(key)

    assert window.router.created_keys() == ["workbench", "library", "settings"]
    assert window.router.page("workbench") is not None
    assert window.player_page is player, "播放器页面对象必须唯一且不重建"
    assert window.downloader_page is downloader, "下载器页面对象必须唯一且不重建"
    assert window.router.page("player") is window.router.page("workbench"), "播放中心是工作台的独占视图"

    # 页面对象仍是同一批：工作台分栏里挂的就是它们
    workbench = window.workbench_page
    assert workbench is not None
    assert workbench.splitter.widget(0) is player
    assert workbench.splitter.widget(1) is downloader


# ---- 3. 工作台并列布局 -----------------------------------------------------
def test_workbench_splitter_has_two_non_empty_panes(window: MainWindow) -> None:
    workbench = window.workbench_page
    assert isinstance(workbench, WorkbenchPage)

    splitter = workbench.splitter
    assert splitter.count() == 2, f"工作台必须是左右两栏，实际 {splitter.count()}"
    assert splitter.orientation() == Qt.Orientation.Horizontal
    assert splitter.widget(0) is window.player_page
    assert splitter.widget(1) is window.downloader_page
    assert isinstance(splitter.widget(0), PlayerPage)
    assert isinstance(splitter.widget(1), DownloaderPage)
    assert splitter.childrenCollapsible() is False

    sizes = splitter.sizes()
    assert sizes[0] > 0 and sizes[1] > 0, f"两侧都必须有实际宽度，实际 {sizes}"


def test_workbench_splitter_is_draggable(window: MainWindow, qtbot) -> None:
    """分隔条可拖动：两栏都有实际宽度，且改比例后两栏宽度**反向变化**。

    口径说明（QA S1）：不校验固定像素差。窗口宽度与各控件最小宽度一叠加，
    "右侧比左侧宽 30px" 这类断言每加一个控件就可能翻车（QA 复现过 9 连败）。
    这里只要求：① 两栏都 > 0；② 左重/右重两种布局下宽度方向正确；
    ③ 左栏宽度确实随拖动变化（证明 splitter 没被锁死）。
    """
    window.resize(1600, 900)
    qtbot.wait(LAYOUT_SETTLE_MS_TEST)
    workbench = window.workbench_page
    assert workbench is not None
    splitter = workbench.splitter

    base = splitter.sizes()
    assert base[0] > 0 and base[1] > 0, f"两栏都必须有实际宽度，实际 {base}"

    splitter.setSizes([1000, 300])
    qtbot.wait(LAYOUT_SETTLE_MS_TEST)
    left_heavy = splitter.sizes()
    assert left_heavy[0] > left_heavy[1], f"左重布局应左侧更宽，实际 {left_heavy}"

    splitter.setSizes([300, 1000])
    qtbot.wait(LAYOUT_SETTLE_MS_TEST)
    right_heavy = splitter.sizes()
    assert right_heavy[1] > right_heavy[0], f"右重布局应右侧更宽，实际 {right_heavy}"
    assert right_heavy[0] < left_heavy[0], f"左栏宽度应随拖动变化：{left_heavy} -> {right_heavy}"


def test_pages_have_real_layout_skeletons(window: MainWindow) -> None:
    """四个页面不是"一行文字"，而是有标题区 + 内容区 + 空状态。"""
    from app.ui.pages.library.library_page import LibraryPage
    from app.ui.pages.settings.settings_page import SettingsPage
    from app.ui.widgets.empty_state import EmptyState
    from app.ui.widgets.section_header import SectionHeader

    # 懒创建：先导航到位，页面才会存在（这本身就是 V1 的验收点）
    window.navigate("library")
    window.navigate("settings")

    pages = [
        window.player_page,
        window.downloader_page,
        window.router.page("library"),
        window.router.page("settings"),
    ]
    for page in pages:
        assert page is not None
        headers = page.findChildren(SectionHeader)
        assert headers, f"{type(page).__name__} 缺少标题区"
        assert headers[0].title_label.text().strip(), "标题不能为空"

    assert window.player_page.findChildren(EmptyState), "播放器需要空状态说明"
    assert window.downloader_page.findChildren(EmptyState), "下载器需要空状态说明"
    library = window.router.page("library")
    assert isinstance(library, LibraryPage)
    assert library.main_splitter.count() == 2
    settings = window.router.page("settings")
    assert isinstance(settings, SettingsPage)
    assert settings.scroll_area.widget() is not None


# ---- 4. 主题切换 -----------------------------------------------------------
def test_theme_toggle_switches_stylesheet(window: MainWindow) -> None:
    app = QApplication.instance()
    assert app is not None

    window.theme_manager.apply("dark")
    dark_qss = app.styleSheet()
    assert "QListWidget#SideNav" in dark_qss
    assert window.theme_manager.current == "dark"

    window.theme_button.click()
    light_qss = app.styleSheet()
    assert window.theme_manager.current == "light"
    assert light_qss != dark_qss
    assert window.theme_button.text().startswith("🌙")

    window.theme_button.click()
    assert window.theme_manager.current == "dark"


def test_theme_stylesheets_exist_on_disk() -> None:
    from app.ui.shell.theme import ThemeManager

    for theme in ("dark", "light"):
        path = ThemeManager.stylesheet_path(theme)
        assert path.is_file(), f"缺少样式表 {path}"
        assert len(path.read_text(encoding="utf-8")) > 500


# ---- 5. 事件总线桥接与错误提示 ---------------------------------------------
def test_event_bus_bridges_to_status_bar(window: MainWindow, context) -> None:
    context.event_bus.publish(TOPIC_STATUS_TEXT, "正在下载 · 42%")

    assert window.status_label.text() == "正在下载 · 42%"


def test_progress_event_updates_progress_bar(window: MainWindow, context) -> None:
    from app.services.events.event_bus import TOPIC_PROGRESS

    context.event_bus.publish(TOPIC_PROGRESS, {"percent": 37, "text": "任务进行中"})

    assert window.progress_bar.isVisible()
    assert window.progress_bar.value() == 37
    assert window.status_label.text() == "任务进行中"


def test_error_report_shows_toast_and_dialog(window: MainWindow, context) -> None:
    report = ErrorReport(
        summary="未检测到 ffmpeg，请将它加入 PATH",
        details="FileNotFoundError: ffmpeg",
        source="unit-test",
        log_path=str(context.paths.log_file),
    )

    context.event_bus.publish(TOPIC_ERROR_RAISED, report)

    toasts = window.findChildren(Toast)
    assert toasts, "错误应至少弹出一个 Toast"
    assert "ffmpeg" in toasts[-1].text

    dialogs = window.findChildren(ErrorDialog)
    assert dialogs, "error 级别应弹出错误对话框"
    dialog = dialogs[-1]
    assert dialog.report.summary == report.summary
    assert "FileNotFoundError" in dialog.details_edit.toPlainText()
    assert dialog.open_log_button.isEnabled()

    dialog.close()


def test_show_toast_helper(window: MainWindow) -> None:
    toast = window.show_toast("设置已保存", level="info")

    assert toast is not None
    assert toast.text == "设置已保存"
    assert toast.level == "info"
    assert toast.isVisible()


def test_unknown_route_does_not_crash(window: MainWindow) -> None:
    window.navigate("不存在的页面")

    assert "不存在的页面" not in window.side_nav.keys()
    assert window.router.current_key == "workbench", "非法导航不应改变当前页面"


def test_status_bar_has_version(window: MainWindow) -> None:
    from app import __version__

    assert window.version_label.text() == f"v{__version__}"
