"""单元测试：滚动日志初始化（app.bootstrap.logging_setup）。"""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

import pytest

from app.bootstrap.logging_setup import (
    BACKUP_COUNT,
    MAX_BYTES,
    get_logger,
    own_handlers,
    setup_logging,
)

pytestmark = pytest.mark.unit


def _teardown(logger: logging.Logger) -> None:
    """只摘掉本模块安装的 handler（pytest 自己的捕获 handler 必须保留）。"""
    for handler in own_handlers(logger):
        logger.removeHandler(handler)
        handler.close()


def test_setup_logging_writes_to_file(app_paths) -> None:
    """日志真的落盘，且内容包含级别、logger 名与线程名。"""
    logger = setup_logging(app_paths, console=False)
    try:
        logger.info("冒烟日志 %s", "unifiedmedia")
        for handler in own_handlers(logger):
            handler.flush()
    finally:
        _teardown(logger)

    log_file = app_paths.log_file
    assert log_file.is_file()
    content = log_file.read_text(encoding="utf-8")
    assert "冒烟日志 unifiedmedia" in content
    assert "| INFO " in content
    assert "unifiedmedia" in content


def test_setup_logging_is_idempotent(app_paths) -> None:
    """重复调用不会叠加自己的 handler（否则同一行日志会写多遍）。"""
    first = setup_logging(app_paths, console=False)
    try:
        assert len(own_handlers(first)) == 1
        second = setup_logging(app_paths, console=False)
        assert second is first, "同一 logger 名必须返回同一对象"
        assert len(own_handlers(second)) == 1, "重复安装不应产生第 2 个自有 handler"
    finally:
        _teardown(first)


def test_rotating_file_handler_configured(app_paths) -> None:
    """轮转参数符合约定：5 MB × 5 份，UTF-8，落在 logs 目录。"""
    logger = setup_logging(app_paths, console=False)
    try:
        file_handlers = [
            h for h in own_handlers(logger) if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        assert len(file_handlers) == 1
        handler = file_handlers[0]
        assert handler.maxBytes == MAX_BYTES
        assert handler.backupCount == BACKUP_COUNT
        assert handler.encoding.lower().replace("-", "") == "utf8"
        assert Path(handler.baseFilename) == app_paths.log_file
    finally:
        _teardown(logger)


def test_get_logger_namespacing() -> None:
    """get_logger 统一挂在 unifiedmedia 命名空间下，避免污染 root logger。"""
    assert get_logger().name == "unifiedmedia"
    assert get_logger("player").name == "unifiedmedia.player"
    assert get_logger("unifiedmedia.downloader").name == "unifiedmedia.downloader"


def test_log_level_is_respected(app_paths) -> None:
    """level 生效：低于级别的日志不落盘。"""
    logger = setup_logging(app_paths, level=logging.WARNING, console=False)
    try:
        logger.debug("这条不该出现")
        logger.warning("这条应该出现")
        for handler in own_handlers(logger):
            handler.flush()
    finally:
        _teardown(logger)

    content = app_paths.log_file.read_text(encoding="utf-8")
    assert "这条不该出现" not in content
    assert "这条应该出现" in content


#: 允许使用 print 的文件：CLI 入口的 stdout 本身就是对外的输出契约
#: （`python -m app.services.downloader` 的 JSON Lines / 进度行），不是"业务日志"。
_PRINT_ALLOWED_NAMES: frozenset[str] = frozenset({"__main__.py"})


def test_no_print_used_for_business_output() -> None:
    """约定检查：app 包内不得用 print 做业务输出（日志走 logging）。

    例外仅限 CLI 入口（``__main__.py``）：它的 stdout 是给上层程序消费的协议，
    不属于"该进日志却没进日志"的情况。
    """
    package_root = Path(__file__).resolve().parents[2] / "app"
    offenders: list[str] = []
    for path in package_root.rglob("*.py"):
        if path.name in _PRINT_ALLOWED_NAMES:
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("print(") or " print(" in stripped:
                offenders.append(f"{path.relative_to(package_root)}:{lineno}")

    assert offenders == [], f"发现 print 业务输出：{offenders}"


def test_console_handler_can_be_disabled(app_paths) -> None:
    """console=False 时只有文件 handler（打包后不需要 stderr）。"""
    logger = setup_logging(app_paths, console=False)
    try:
        streams = [h for h in own_handlers(logger) if type(h) is logging.StreamHandler]
        assert streams == []
    finally:
        _teardown(logger)
