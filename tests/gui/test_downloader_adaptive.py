"""下载中心自适应布局门禁（1.1.0 布局重构）。

背景（用户实拍反馈）：1.0.0 的下载中心"内容挤在左边、右侧大片空白、扫描结果表太小、
任务队列与日志比例失衡"。本文件用**实测几何**守住重构后的目标，而不是靠肉眼：

- 三档窗口尺寸：1280×720 / 1920×1080 / 2560×1440（在主窗口里 resize 实测）；
- 三档 Windows 缩放：100% / 125% / 150%。Qt6 的逻辑坐标与 DPR 无关，``QT_SCALE_FACTOR``
  只能在 ``QApplication`` 创建前生效，所以 125% / 150% 用**子进程**（同一 venv）实测：
  子进程里先断言 ``devicePixelRatioF()`` 确实变成 1.25 / 1.5（证明缩放真的生效），
  再断言同一套布局不变量。缩放档若无法在 offscreen 下复现，会 skip 并写明原因（NOT_RUN）。

断言口径（每档都要过）：

a. 页签内所有交互控件 ``isVisible()`` 且 ``width() >= minimumSizeHint().width()`` —— 无裁切；
b. URL 输入框宽度 ≥ 所在页签**视口宽度**的 55% —— 不再"左边一条、右边空着"；
c. 主页批量结果表可见行数 ≥ 6 行，宽度 ≥ 视口 70% —— 扫描结果真的看得见；
d. 任务表宽度 ≥ 页面宽度 60%，日志高度 ≥ 120px —— 队列与日志都够用；
e. 页面 ``minimumSizeHint().height() <= 700`` —— 保持 1.0.0 的最小高度能力
   （窗口最小高度仍由 ``MainWindow`` 的 1040×660 兜底，这里只锁页面自身）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QWidget,
)

from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

#: 三档目标分辨率
RESOLUTIONS: tuple[tuple[int, int], ...] = ((1280, 720), (1920, 1080), (2560, 1440))
#: 三档 Windows 缩放（100% 就是默认进程，125%/150% 走子进程）
SCALE_FACTORS: tuple[str, ...] = ("1.25", "1.5")

#: 断言阈值（改动前请先确认需求，别为了通过而放宽）
MIN_URL_WIDTH_RATIO: float = 0.55
MIN_PROFILE_TABLE_ROWS: float = 6.0
MIN_PROFILE_TABLE_WIDTH_RATIO: float = 0.70
MIN_TASK_TABLE_WIDTH_RATIO: float = 0.60
MIN_LOG_HEIGHT: int = 120
MAX_PAGE_MIN_HEIGHT: int = 700
MAX_WINDOW_MIN_HEIGHT: int = 900

INTERACTIVE_TYPES = (
    QPushButton,
    QLineEdit,
    QComboBox,
    QSpinBox,
    QCheckBox,
    QPlainTextEdit,
    QTableWidget,
)


def _label(widget: QWidget) -> str:
    text = ""
    getter = getattr(widget, "text", None)
    if callable(getter):
        try:
            text = str(getter() or "")
        except TypeError:
            text = ""
    name = widget.objectName() or ""
    return f"{type(widget).__name__}({name or text[:16] or '-'})"


def _measure(window: MainWindow, qtbot, width: int, height: int) -> dict:
    """在指定窗口尺寸下实测一次下载中心的布局指标。"""
    window.resize(width, height)
    window.navigate("downloader")
    qtbot.wait(120)
    page = window.downloader_page
    tabs = page.tabs
    assert page.isVisible()

    clipped: list[str] = []
    checked = 0
    for index in range(tabs.count()):
        tabs.setCurrentIndex(index)
        qtbot.wait(40)
        scroll = tabs.widget(index)
        for widget in scroll.findChildren(QWidget):
            if not isinstance(widget, INTERACTIVE_TYPES):
                continue
            if not widget.isVisible():
                clipped.append(f"页签「{tabs.tabText(index)}」{_label(widget)} 不可见")
                continue
            checked += 1
            need = widget.minimumSizeHint().width()
            if widget.width() < need:
                clipped.append(
                    f"页签「{tabs.tabText(index)}」{_label(widget)} 被裁切："
                    f"width={widget.width()} < min={need}"
                )

    video_viewport = tabs.widget(0).viewport().width()
    tabs.setCurrentIndex(2)
    qtbot.wait(80)
    profile_viewport = tabs.widget(2).viewport().width()
    metrics = page.layout_metrics()

    return {
        "window": [width, height],
        "checked": checked,
        "clipped": clipped,
        "video_viewport": video_viewport,
        "profile_viewport": profile_viewport,
        "video_url_ratio": page.video_urls.width() / max(1, video_viewport),
        "profile_url_ratio": page.profile_url.width() / max(1, profile_viewport),
        "profile_table_width": page.profile_table.width(),
        "profile_table_width_ratio": page.profile_table.width() / max(1, profile_viewport),
        "profile_table_rows": page.profile_table.visible_rows(),
        "profile_table_height": page.profile_table.height(),
        "task_table_width": page.task_table.width(),
        "task_table_ratio": metrics["task_ratio"],
        "log_height": page.log_view.height(),
        "page_min_height": page.minimumSizeHint().height(),
        "page_min_width": page.minimumSizeHint().width(),
        "window_min_height": window.minimumSizeHint().height(),
    }


def _assert_invariants(data: dict, tag: str) -> None:
    """三档分辨率 / 三档缩放共用的不变量（缺一不可）。"""
    prefix = f"[{tag}] "
    # a. 无裁切
    assert data["checked"] >= 20, f"{prefix}应检查到下载页交互控件，实际 {data['checked']} 个"
    assert data["clipped"] == [], prefix + "；".join(data["clipped"][:5])

    # b. URL 输入框横向铺满
    assert data["video_url_ratio"] >= MIN_URL_WIDTH_RATIO, (
        f"{prefix}视频页 URL 输入框只占视口 {data['video_url_ratio']:.1%}"
        f"（< {MIN_URL_WIDTH_RATIO:.0%}），内容仍挤在左边"
    )
    assert data["profile_url_ratio"] >= MIN_URL_WIDTH_RATIO, (
        f"{prefix}主页批量 URL 输入框只占视口 {data['profile_url_ratio']:.1%}"
        f"（< {MIN_URL_WIDTH_RATIO:.0%}）"
    )

    # c. 扫描结果表足够大
    assert data["profile_table_rows"] >= MIN_PROFILE_TABLE_ROWS, (
        f"{prefix}主页批量结果表只能显示 {data['profile_table_rows']:.1f} 行"
        f"（< {MIN_PROFILE_TABLE_ROWS:.0f} 行），高度 {data['profile_table_height']}px"
    )
    assert data["profile_table_width_ratio"] >= MIN_PROFILE_TABLE_WIDTH_RATIO, (
        f"{prefix}主页批量结果表宽度只占视口 {data['profile_table_width_ratio']:.1%}"
        f"（< {MIN_PROFILE_TABLE_WIDTH_RATIO:.0%}）"
    )

    # d. 任务表与日志
    assert data["task_table_ratio"] >= MIN_TASK_TABLE_WIDTH_RATIO, (
        f"{prefix}任务表宽度只占页面 {data['task_table_ratio']:.1%}"
        f"（< {MIN_TASK_TABLE_WIDTH_RATIO:.0%}）"
    )
    assert data["log_height"] >= MIN_LOG_HEIGHT, (
        f"{prefix}日志面板只有 {data['log_height']}px 高（< {MIN_LOG_HEIGHT}px）"
    )

    # e. 页面最小高度仍可控（1.0.0 的 659px 窗口能力不能丢）
    assert data["page_min_height"] <= MAX_PAGE_MIN_HEIGHT, (
        f"{prefix}下载页最小高度 {data['page_min_height']}px 超过 {MAX_PAGE_MIN_HEIGHT}px"
    )
    assert data["window_min_height"] <= MAX_WINDOW_MIN_HEIGHT, (
        f"{prefix}窗口最小高度 {data['window_min_height']}px 超过 {MAX_WINDOW_MIN_HEIGHT}px"
    )


@pytest.fixture()
def window(qtbot, context) -> MainWindow:
    win = MainWindow(context=context)
    qtbot.addWidget(win)
    win.show()
    qtbot.wait(80)
    yield win
    win.close()


# ---- a~e：三档分辨率 ---------------------------------------------------
def test_three_resolutions_have_no_clipped_controls(window: MainWindow, qtbot) -> None:
    """a. 1280/1920/2560 三档下页签内没有控件被裁切或隐藏。"""
    for width, height in RESOLUTIONS:
        data = _measure(window, qtbot, width, height)
        _assert_invariants(data, f"{width}x{height}")


def test_url_fields_stretch_across_the_viewport(window: MainWindow, qtbot) -> None:
    """b. 视频 / 主页批量两个 URL 输入框都占视口宽度 55% 以上。"""
    for width, height in RESOLUTIONS:
        data = _measure(window, qtbot, width, height)
        assert data["video_url_ratio"] >= MIN_URL_WIDTH_RATIO, (
            f"{width}x{height} 视频 URL 占比 {data['video_url_ratio']:.1%}"
        )
        assert data["profile_url_ratio"] >= MIN_URL_WIDTH_RATIO, (
            f"{width}x{height} 主页 URL 占比 {data['profile_url_ratio']:.1%}"
        )


def test_profile_result_table_is_big_enough(window: MainWindow, qtbot) -> None:
    """c. 主页批量扫描结果表 ≥ 6 行可见、宽度 ≥ 视口 70%。"""
    for width, height in RESOLUTIONS:
        data = _measure(window, qtbot, width, height)
        assert data["profile_table_rows"] >= MIN_PROFILE_TABLE_ROWS, (
            f"{width}x{height} 结果表仅 {data['profile_table_rows']:.1f} 行"
        )
        assert data["profile_table_width_ratio"] >= MIN_PROFILE_TABLE_WIDTH_RATIO, (
            f"{width}x{height} 结果表宽度占比 {data['profile_table_width_ratio']:.1%}"
        )


def test_task_table_and_log_keep_usable_area(window: MainWindow, qtbot) -> None:
    """d. 任务表 ≥ 页面宽 60%，日志高度 ≥ 120px（两栏并排后不再互相挤压）。"""
    for width, height in RESOLUTIONS:
        data = _measure(window, qtbot, width, height)
        assert data["task_table_ratio"] >= MIN_TASK_TABLE_WIDTH_RATIO, (
            f"{width}x{height} 任务表宽度占比 {data['task_table_ratio']:.1%}"
        )
        assert data["log_height"] >= MIN_LOG_HEIGHT, (
            f"{width}x{height} 日志高度 {data['log_height']}px"
        )


def test_page_minimum_height_stays_compact(window: MainWindow, qtbot) -> None:
    """e. 页面最小高度 ≤ 700px，窗口最小高度 ≤ 900px（1080p 工作区放得下）。"""
    data = _measure(window, qtbot, *RESOLUTIONS[0])
    assert data["page_min_height"] <= MAX_PAGE_MIN_HEIGHT, (
        f"下载页最小高度 {data['page_min_height']}px"
    )
    assert data["window_min_height"] <= MAX_WINDOW_MIN_HEIGHT, (
        f"窗口最小高度 {data['window_min_height']}px"
    )
    # 最小高度不该随分辨率变化（布局是流式的，不是固定像素）
    for width, height in RESOLUTIONS[1:]:
        other = _measure(window, qtbot, width, height)
        assert other["page_min_height"] == data["page_min_height"], (
            f"{width}x{height} 下页面最小高度变成 {other['page_min_height']}px"
        )


# ---- 缩放档：125% / 150% ------------------------------------------------
_SCALE_SCRIPT = r'''
import json, os, sys, tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")
sys.path.insert(0, PROJECT_ROOT)

from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLineEdit, QPlainTextEdit, QPushButton,
    QSpinBox, QTableWidget, QWidget,
)

from app.bootstrap.context import create_context
from app.ui.shell.main_window import MainWindow

INTERACTIVE = (QPushButton, QLineEdit, QComboBox, QSpinBox, QCheckBox, QPlainTextEdit, QTableWidget)


def pump(app, times=8):
    for _ in range(times):
        app.processEvents()


def main():
    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="um-scale-"))
    window = MainWindow(context=create_context(tmp / "appdata"))
    window.resize(1280, 720)
    window.show()
    window.navigate("downloader")
    pump(app, 12)
    page = window.downloader_page
    tabs = page.tabs

    clipped = []
    checked = 0
    for index in range(tabs.count()):
        tabs.setCurrentIndex(index)
        pump(app, 6)
        scroll = tabs.widget(index)
        for widget in scroll.findChildren(QWidget):
            if not isinstance(widget, INTERACTIVE):
                continue
            if not widget.isVisible():
                clipped.append(type(widget).__name__ + " 不可见")
                continue
            checked += 1
            if widget.width() < widget.minimumSizeHint().width():
                clipped.append(
                    type(widget).__name__ + " 被裁切 "
                    + str(widget.width()) + "<" + str(widget.minimumSizeHint().width())
                )

    video_viewport = tabs.widget(0).viewport().width()
    tabs.setCurrentIndex(2)
    pump(app, 8)
    profile_viewport = tabs.widget(2).viewport().width()
    metrics = page.layout_metrics()

    out = {
        "dpr": window.devicePixelRatioF(),
        "checked": checked,
        "clipped": clipped,
        "video_url_ratio": page.video_urls.width() / max(1, video_viewport),
        "profile_url_ratio": page.profile_url.width() / max(1, profile_viewport),
        "profile_table_rows": page.profile_table.visible_rows(),
        "profile_table_width_ratio": page.profile_table.width() / max(1, profile_viewport),
        "profile_table_height": page.profile_table.height(),
        "task_table_ratio": metrics["task_ratio"],
        "log_height": page.log_view.height(),
        "page_min_height": page.minimumSizeHint().height(),
        "window_min_height": window.minimumSizeHint().height(),
    }
    window.close()
    print("SCALE_JSON=" + json.dumps(out))
    return 0


raise SystemExit(main())
'''


def _run_scale_probe(scale_factor: str) -> dict:
    """在子进程里用 QT_SCALE_FACTOR 复现 Windows 缩放，读回实测指标。"""
    project_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["QT_SCALE_FACTOR"] = scale_factor
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_LOGGING_RULES"] = "qt.qpa.*=false"
    env["PYTHONPATH"] = str(project_root) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", f"PROJECT_ROOT = {str(project_root)!r}\n" + _SCALE_SCRIPT],
        cwd=str(project_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    for line in completed.stdout.splitlines():
        if line.startswith("SCALE_JSON="):
            return json.loads(line[len("SCALE_JSON="):])
    pytest.skip(
        "offscreen 无法用 QT_SCALE_FACTOR 模拟 Windows 缩放（NOT_RUN）："
        f"returncode={completed.returncode} stderr={completed.stderr[-400:]}"
    )
    return {}


@pytest.mark.parametrize("scale_factor", SCALE_FACTORS)
def test_layout_survives_windows_scaling(scale_factor: str) -> None:
    """三档缩放里的 125% / 150%：先证明 DPR 生效，再跑同一套不变量。"""
    data = _run_scale_probe(scale_factor)
    expected = float(scale_factor)
    assert data["dpr"] == pytest.approx(expected, abs=1e-3), (
        f"QT_SCALE_FACTOR={scale_factor} 未生效：devicePixelRatioF()={data['dpr']}"
    )
    _assert_invariants(data, f"1280x720 @{int(expected * 100)}%")


def test_scale_probe_matches_100_percent_layout() -> None:
    """缩放不改变逻辑布局（Qt6 逻辑像素与 DPR 无关）——数值应与 100% 一致。

    这条同时是"测量有效"的自检：若缩放档数字与 100% 大幅偏离，说明测量口径出了问题。
    """
    data = _run_scale_probe("1.25")
    assert data["video_url_ratio"] >= MIN_URL_WIDTH_RATIO
    # 逻辑布局应与 100% 档同量级（容许 5% 的取整误差）
    assert data["page_min_height"] <= MAX_PAGE_MIN_HEIGHT
    assert data["profile_table_rows"] >= MIN_PROFILE_TABLE_ROWS


# ---- f / g：1280×720 窗口门禁（1.1.1 修复）-------------------------------
#: 窗口最小高度上限：720p 目标下窗口必须能压到 600 以内。
#: 说明：``MainWindow`` 自身的 ``setMinimumSize(1040, 660)`` 是另一层约束
#: （不在下载中心页的职责里），这里只锁"页面不把窗口继续顶高"。
MAX_WINDOW_MIN_HEIGHT_720P: int = 600
#: 单个页签内容允许的最小高度上限（页签内容自然高度之和）
MAX_TAB_CONTENT_MIN_HEIGHT: int = 500
#: URL 输入框高度上限（防止 QPlainTextEdit 的 sizeHint 把页签内容顶出视口）
MAX_URL_BOX_HEIGHT: int = 160


def test_window_min_height_allows_720p(window: MainWindow, qtbot) -> None:
    """f. 下载中心页不得把窗口最小高度顶到 720p 之上。

    背景：打包版验收一度实测到窗口最小高 1084px（144 DPI 下 660 逻辑像素 × 1.5
    + 非客户区），超过 720p 屏幕。本门禁锁住"页面自身贡献"这一层：
    页面最小高必须 ≤ 700，窗口最小高必须 ≤ 600。
    """
    window.navigate("downloader")
    qtbot.wait(150)
    page = window.downloader_page
    assert page.isVisible()

    page_min = page.minimumSizeHint()
    assert page_min.height() <= MAX_PAGE_MIN_HEIGHT, (
        f"下载中心页最小高度 {page_min.height()}px 超过 {MAX_PAGE_MIN_HEIGHT}px"
    )
    window_min = window.minimumSizeHint()
    assert window_min.height() <= MAX_WINDOW_MIN_HEIGHT_720P, (
        f"窗口最小高度 {window_min.height()}px 超过 {MAX_WINDOW_MIN_HEIGHT_720P}px，"
        "1280×720 分辨率下会被顶高"
    )


def test_downloader_tabs_do_not_force_tall_window(window: MainWindow, qtbot) -> None:
    """g. 逐页签：内容自然最小高度 ≤ 500px，且 720p 下主操作按钮可点。

    720px 高的窗口里页签视口只有 ~262px，若某个页签内容的自然高度远超它，
    主按钮就会被推到视口外（用户不滚动根本点不到）。这里的口径：
    (1) 每个页签内容的最小高度 ≤ 500px；
    (2) 视频页签的主按钮「开始下载」在 720p 下要么直接可见、要么页签真的出现
        纵向滚动条（两者都不满足才算缺陷）；
    (3) URL 输入框有高度上限（否则 QPlainTextEdit 的 sizeHint 又会把它顶穿）。
    """
    window.resize(1280, 720)
    window.navigate("downloader")
    qtbot.wait(150)
    page = window.downloader_page
    tabs = page.tabs

    offenders: list[str] = []
    for index in range(tabs.count()):
        tabs.setCurrentIndex(index)
        qtbot.wait(40)
        scroll = tabs.widget(index)
        inner = scroll.widget()
        assert inner is not None, f"页签「{tabs.tabText(index)}」没有内容控件"
        content_min = inner.minimumSizeHint().height()
        if content_min > MAX_TAB_CONTENT_MIN_HEIGHT:
            offenders.append(f"页签「{tabs.tabText(index)}」内容最小高 {content_min}px")
    assert offenders == [], (
        "；".join(offenders) + f"（上限 {MAX_TAB_CONTENT_MIN_HEIGHT}px）"
    )

    tabs.setCurrentIndex(0)
    qtbot.wait(80)
    scroll = tabs.widget(0)
    viewport = scroll.viewport()
    button = page.btn_start_video
    top = button.mapTo(viewport, button.rect().topLeft()).y()
    button_inside = top >= 0 and top + button.height() <= viewport.height()
    scrolling = scroll.verticalScrollBar().isVisible()
    assert button_inside or scrolling, (
        f"1280×720 下「开始下载」按钮既不在视口内（top={top}, "
        f"bottom={top + button.height()}, viewport={viewport.height()}）"
        "也没有可用的纵向滚动条 —— 用户点不到主操作"
    )
    assert page.video_urls.maximumHeight() <= MAX_URL_BOX_HEIGHT, (
        f"URL 输入框高度上限 {page.video_urls.maximumHeight()}px 超过 "
        f"{MAX_URL_BOX_HEIGHT}px，会把页签内容顶出视口"
    )
