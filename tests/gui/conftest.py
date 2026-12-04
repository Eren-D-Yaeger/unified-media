"""GUI 测试夹具（全部 offscreen）。

约定：
- 一律使用 ``qtbot``（pytest-qt 提供的唯一 QApplication），**不要自己 new**；
- 数据目录指向 ``tmp_path``，测试绝不写用户真实 ``%LOCALAPPDATA%``；
- ``wait`` 让 Qt 跑完一次布局：offscreen 下布局是延迟执行的，
  不等它 ``QSplitter.setSizes()`` 之类的调用看不出效果。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.bootstrap.context import AppContext, create_context
from app.ui.shell.main_window import MainWindow
from app.ui.widgets.toast import Toast

LAYOUT_SETTLE_MS: int = 50

# ---------------------------------------------------------------------------
# 运行日志隔离：GUI 会真的提交下载任务，而"一次运行一份 run-*.log"走的是
# ``AppPaths.logs_dir``（``%LOCALAPPDATA%\UnifiedMedia\logs``）。把数据根指到
# 临时目录，测试绝不写用户真实日志目录（同样的约定见 tests/conftest.py）。
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def _isolate_run_logs(tmp_path_factory: pytest.TempPathFactory):
    """会话级 ``UNIFIEDMEDIA_HOME``：让 GUI 运行日志落在临时目录里。"""
    home = tmp_path_factory.mktemp("gui_runlog_home")
    previous = os.environ.get("UNIFIEDMEDIA_HOME")
    os.environ["UNIFIEDMEDIA_HOME"] = str(home)
    try:
        yield home
    finally:
        if previous is None:
            os.environ.pop("UNIFIEDMEDIA_HOME", None)
        else:
            os.environ["UNIFIEDMEDIA_HOME"] = previous

# ---------------------------------------------------------------------------
# libmpv 引导：应用启动时会调 prepare_libmpv()（见 app/main.py），
# GUI 测试要跑真实播放，也必须先注入 DLL 搜索路径，否则 import mpv 直接 OSError。
# ---------------------------------------------------------------------------
from app.bootstrap.libmpv_env import prepare_libmpv  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _prepare_libmpv_once() -> None:
    """整个 GUI 测试会话只注入一次（幂等，失败也不阻断非播放用例）。"""
    prepare_libmpv()



@pytest.fixture()
def context(tmp_path: Path) -> AppContext:
    """独立的临时应用上下文（含已创建的数据目录与默认设置）。"""
    return create_context(tmp_path / "appdata")


@pytest.fixture()
def window(qtbot, context: AppContext):
    """已 show 且完成首次布局的主窗口。"""
    win = MainWindow(context=context)
    qtbot.addWidget(win)
    win.show()
    qtbot.wait(LAYOUT_SETTLE_MS)
    try:
        yield win
    finally:
        Toast.clear_all()
        win.close()
