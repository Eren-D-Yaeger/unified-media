"""日志初始化。

职责：把 stdlib ``logging`` 配置成统一形态——滚动文件 + 控制台。

要点：
- 文件 ``<数据目录>\\logs\\unifiedmedia.log``，UTF-8，5 MB × 5 份轮转；
- 重复调用是幂等的：先摘掉本模块装过的 handler，避免同一条日志写多遍
  （测试与 ``MainWindow`` 重建都会重复触发）；
- 不使用 ``print`` 做业务输出。

格式化里固定带 ``logger`` 名与线程名，方便区分 UI 线程 / 下载工作线程。
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

from app.bootstrap.paths import AppPaths, resolve_paths
from app.services.settings.settings_service import redact

ROOT_LOGGER_NAME: str = "unifiedmedia"

LOG_FORMAT: str = "%(asctime)s | %(levelname)-7s | %(name)s | %(threadName)s | %(message)s"
DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"

MAX_BYTES: int = 5 * 1024 * 1024
BACKUP_COUNT: int = 5

#: 标记本模块安装的 handler，便于幂等清理。
_HANDLER_MARK = "_unifiedmedia_handler"
_FILE_HANDLER_MARK = "_unifiedmedia_file_handler"


def own_handlers(logger: logging.Logger) -> list[logging.Handler]:
    """返回本模块安装的 handler（不含 pytest/第三方挂上来的 handler）。

    只清理自己的 handler 是刻意的：测试运行期 ``pytest`` 会把
    ``LogCaptureHandler`` 挂到同名 logger 上，摘掉它会让 caplog 失效。
    """
    return [handler for handler in logger.handlers if getattr(handler, _HANDLER_MARK, False)]


def _detach_own_handlers(logger: logging.Logger) -> None:
    for handler in own_handlers(logger):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - 关闭失败不影响后续安装
            pass


def setup_logging(
    paths: AppPaths | str | Path | None = None,
    *,
    level: int = logging.INFO,
    console: bool = True,
    logger_name: str = ROOT_LOGGER_NAME,
) -> logging.Logger:
    """安装滚动文件日志与控制台日志。

    Args:
        paths: ``AppPaths`` 或数据根目录；``None`` 时走 :func:`resolve_paths`。
        level: 根 logger 级别。
        console: 是否同时输出到 stderr（打包后建议关闭）。
        logger_name: 应用根 logger 名，子模块用 ``getLogger("unifiedmedia.xxx")`` 继承。

    Returns:
        配置好的根 logger。
    """
    if paths is None:
        app_paths = resolve_paths()
    elif isinstance(paths, AppPaths):
        app_paths = paths
    else:
        app_paths = resolve_paths(paths)

    app_paths.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = app_paths.log_file

    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False
    _detach_own_handlers(logger)

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT)

    file_handler = logging.handlers.RotatingFileHandler(
        filename=str(log_file),
        maxBytes=MAX_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
        delay=False,
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)
    setattr(file_handler, _HANDLER_MARK, True)
    setattr(file_handler, _FILE_HANDLER_MARK, True)
    logger.addHandler(file_handler)

    # 冻结环境坑：`--windowed` 打包后 sys.stdout / sys.stderr 可能是 None，
    # 直接建 StreamHandler 会在第一条日志时抛异常。有可用流才挂控制台 handler。
    #
    # 追加约束（打包版验证发现的真实缺陷，2026-11-05）：
    # 冻结态**一律不挂** stderr handler。父进程把 exe 的 stderr 重定向到管道却
    # 不排空时，匿名管道缓冲区（Windows 约 4KB）写满后进程会**永久阻塞**在写日志
    # 上——现象正是"下载已完成、日志最后一行是成功、进程却不退出"。打包版的日志
    # 只进文件；对外结果用退出码 + --result-json。
    frozen = bool(getattr(sys, "frozen", False))
    if console and sys.stderr is not None and not frozen:
        stream_handler = logging.StreamHandler(stream=sys.stderr)
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(level)
        setattr(stream_handler, _HANDLER_MARK, True)
        logger.addHandler(stream_handler)

    # 第三方库降噪：yt-dlp / urllib3 在 INFO 下会淹没自己的日志。
    for noisy in ("yt_dlp", "urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    install_redaction(logger)
    logger.debug("日志已初始化：%s", log_file)
    return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """取得应用命名空间下的 logger。"""
    if not name or name == ROOT_LOGGER_NAME:
        return logging.getLogger(ROOT_LOGGER_NAME)
    if name.startswith(f"{ROOT_LOGGER_NAME}."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


# ---------------------------------------------------------------------------
# 敏感信息脱敏（I6 / P3）
# ---------------------------------------------------------------------------
import re as _re

#: 常见敏感片段：Cookie 头、URL userinfo、token/password 键值
_SECRET_PATTERNS: tuple[tuple[_re.Pattern[str], str], ...] = (
    (_re.compile(r"(?i)(cookie\s*[:=]\s*)([^\r\n'\"]+)"), r"\1***"),
    (_re.compile(r"(?i)(set-cookie\s*:\s*)([^\r\n]+)"), r"\1***"),
    (_re.compile(r"(?i)(authorization\s*[:=]\s*)([^\r\n'\"]+)"), r"\1***"),
    (_re.compile(r"(?i)(https?://)([^/@\s:]+):([^/@\s]+)@"), r"\1***:***@"),
    (_re.compile(r"(?i)\b(sessdata|token|password|passwd|secret|api[_-]?key)\b(\s*[=:]\s*)([^\s,;'\"}]+)"), r"\1\2***"),
    # 平台登录态字段（Cookie 键名）：值里不含分隔符，单独一条规则。
    # 清单来自上游 run_logger.py 的同一张表——迁移运行日志时发现这些键名
    # 原来的规则一个都盖不住（SAPISID / ttwid / web_session …），
    # 顺着 Cookie 头之外的形态（如 ``cookies: SAPISID=xxx``）就会明文落盘。
    # 只做**加法**：新增的只是更多打码，不会让已脱敏的内容重新变明文。
    (
        _re.compile(
            r"(?i)\b("
            r"sessionid_ss|sessionid|csrftoken|ds_user_id|ig_did|ig_nrcb|"
            r"datr|mid|ttwid|s_v_web_id|web_session|passport_csrf_token|"
            r"SAPISID|HSID|SSID|APISID|SID|LOGIN_INFO"
            r")\b(\s*[=:]\s*)([^\s,;'\"}&]+)"
        ),
        r"\1\2***",
    ),
)


def redact_text(text: str) -> str:
    """对单段文本做敏感信息脱敏（cookie / token / URL 凭据 / 密码）。"""
    if not text:
        return text
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


class RedactingFilter(logging.Filter):
    """把消息与异常栈里的敏感值替换成 ``***``（挂在 handler 上最稳妥）。"""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - logging API
        try:
            record.msg = redact_text(str(record.msg))
            if record.args:
                # 只脱敏字符串参数；数字/对象保持原类型，否则 "%.1f"/"%d" 会格式化失败
                def _clean(value):  # noqa: ANN001, ANN202
                    return redact_text(value) if isinstance(value, str) else value

                if isinstance(record.args, dict):
                    record.args = {key: _clean(value) for key, value in record.args.items()}
                elif isinstance(record.args, tuple):
                    record.args = tuple(_clean(value) for value in record.args)
            if record.exc_info and record.exc_info[0] is not None:
                # 用脱敏后的异常文本替换栈（保留类型，避免下游格式化报错）
                exc_text = logging.Formatter().formatException(record.exc_info)
                record.exc_text = redact_text(exc_text)
                record.exc_info = None
        except Exception:  # noqa: BLE001 - 脱敏失败绝不能影响写日志
            pass
        return True


def install_redaction(logger: logging.Logger | None = None) -> None:
    """给所有自有 handler 挂上脱敏 Filter（幂等）。"""
    target = logger or logging.getLogger(ROOT_LOGGER_NAME)
    for handler in own_handlers(target):
        if not any(isinstance(existing, RedactingFilter) for existing in handler.filters):
            handler.addFilter(RedactingFilter())
