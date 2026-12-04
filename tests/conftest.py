"""pytest 全局配置。

关键点：
1. **在导入 Qt 之前**把平台插件固定为 ``offscreen``，否则 CI/无显示环境会直接崩；
2. 提供 ``app_paths`` / ``settings_service`` 等夹具，测试**绝不写用户真实数据目录**；
3. ``qapp`` 由 pytest-qt 提供，测试里不要自己 new QApplication。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterator

# --- 必须在任何 PySide6 导入之前 ---------------------------------------
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

import pytest  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.bootstrap.logging_setup import setup_logging  # noqa: E402
from app.bootstrap.paths import AppPaths, resolve_paths  # noqa: E402
from app.services.settings.settings_service import SettingsService  # noqa: E402


@pytest.fixture(scope="session")
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture()
def app_paths(tmp_path: Path) -> AppPaths:
    """临时数据根目录（已创建 config/logs/library/history/cache）。"""
    return resolve_paths(tmp_path / "data").ensure()


@pytest.fixture()
def settings_service(app_paths: AppPaths) -> SettingsService:
    """指向临时目录的设置服务（磁盘上尚无 settings.json）。"""
    return SettingsService(settings_file=app_paths.settings_file)


@pytest.fixture()
def log_path(app_paths: AppPaths) -> Iterator[Path]:
    """安装到临时目录的滚动日志，测试结束后摘掉 handler。"""
    import logging

    logger = setup_logging(app_paths, console=False)
    try:
        yield app_paths.log_file
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 ``UNIFIEDMEDIA_HOME`` 指向临时目录（验证环境变量覆盖）。"""
    home = tmp_path / "envhome"
    monkeypatch.setenv("UNIFIEDMEDIA_HOME", str(home))
    return home
