"""运行日志落盘（RunLogger）单元测试。

覆盖三件事：
1. 三类事件真的落盘（批次开始 / 每条结果 / 批次结束结论）；
2. 脱敏复用现有的 ``RedactingFilter`` + ``SENSITIVE_KEYS``（日志里不出现明文令牌）；
3. 结束结论含成功/失败计数与失败明细；清理只碰 ``run-*.log``。
"""

from __future__ import annotations

from pathlib import Path

from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadOptions
from app.services.downloader.process_runner import ProcessOutcome
from app.services.runlog.run_logger import (
    RunLogger,
    new_run_log_path,
    open_run_log,
    prune_run_logs,
    stop_reason_text,
)

#: 假的敏感值：只要能原样出现在文件里就说明脱敏漏了。
FAKE_TOKEN = "S3CR3T-T0KEN-abcdef123456"
FAKE_SESSION = "FAKESESSIONID-9f8e7d6c5b4a"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 落盘 + 三类事件
# ---------------------------------------------------------------------------
def test_run_log_writes_file_and_three_event_kinds(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    logger = open_run_log(log_dir, prefix="run", title="批次标题：示例", batch_size=2)
    try:
        logger.record_result("第一条", state="completed", url="https://e.test/1", final_path="a.mp4")
        logger.record_result("第二条", state="failed", url="https://e.test/2", error="网络不可达")
        logger.finish(reason="completed")
    finally:
        logger.close()

    assert logger.path.is_file()
    assert logger.path.parent == log_dir
    text = _read(logger.path)
    assert "批次标题：示例" in text
    assert "【批次开始】共 2 条" in text
    assert "【结果】OK" in text and "【结果】FAIL" in text
    assert "【批次结束结论】" in text


# ---------------------------------------------------------------------------
# 2. 脱敏：复用 RedactingFilter + SENSITIVE_KEYS
# ---------------------------------------------------------------------------
def test_run_log_redacts_credentials_like_main_log(tmp_path: Path) -> None:
    logger = open_run_log(tmp_path / "logs")
    try:
        # ① 文本流：交给 handler 上的 RedactingFilter
        logger.info(f"cookie: sessionid={FAKE_SESSION}; csrftoken=abc")
        logger.info(f"Authorization: Bearer {FAKE_TOKEN}")
        logger.info(f"token={FAKE_TOKEN}")
        # ② 结构化附加信息：交给 settings_service.redact（SENSITIVE_KEYS）
        logger.record_result(
            "带密钥的条目",
            state="failed",
            url="https://e.test/3",
            error=f"api_key={FAKE_TOKEN}",
            detail={"task": "t-1", "token": FAKE_TOKEN, "password": FAKE_TOKEN},
        )
        logger.finish(reason="completed")
    finally:
        logger.close()

    text = _read(logger.path)
    assert FAKE_TOKEN not in text, "明文 token 出现在运行日志里"
    assert FAKE_SESSION not in text, "明文 sessionid 出现在运行日志里"
    assert "***" in text


def test_run_log_masks_platform_cookie_fields(tmp_path: Path) -> None:
    """上游 run_logger 的 Cookie 字段清单已并入共享脱敏规则（只做加法）。"""
    logger = open_run_log(tmp_path / "logs")
    try:
        logger.info(
            "cookies: SAPISID=AbCdEf123456; ttwid=TT-9988; web_session=WS-77; "
            "SID=SID1234; LOGIN_INFO=LI-55"
        )
        logger.finish(reason="completed")
    finally:
        logger.close()

    text = _read(logger.path)
    for secret in ("AbCdEf123456", "TT-9988", "WS-77", "SID1234", "LI-55"):
        assert secret not in text, f"Cookie 字段明文落盘：{secret}"


# ---------------------------------------------------------------------------
# 3. 结束结论：计数 + 停止原因 + 失败明细
# ---------------------------------------------------------------------------
def test_finish_reports_counts_reason_and_failure_detail(tmp_path: Path) -> None:
    logger = open_run_log(tmp_path / "logs", batch_size=3)
    logger.record_result("ok-1", state="completed")
    logger.record_result("ok-2", state="completed")
    logger.record_result(
        "bad-3", state="failed", url="https://e.test/bad", error="HTTP 404"
    )
    logger.finish(reason="cancelled")

    text = _read(logger.path)
    assert "成功 2 / 失败 1 / 取消 0 / 跳过 0" in text
    assert "部分失败" in text
    assert f"停止原因：{stop_reason_text('cancelled')}" in text
    assert "失败明细（1 条）" in text
    assert "bad-3" in text and "https://e.test/bad" in text and "HTTP 404" in text
    assert logger.closed is True
    # 关闭后再写是空操作，不抛异常
    logger.info("关闭后写入")
    logger.finish(reason="completed")


def test_finish_without_failures_says_none(tmp_path: Path) -> None:
    logger = open_run_log(tmp_path / "logs", batch_size=1)
    logger.record_result("only", state="completed")
    logger.finish(reason="completed")
    text = _read(logger.path)
    assert "成功 1 / 失败 0" in text
    assert "失败明细：无" in text
    assert "全部任务已处理完毕" in text


# ---------------------------------------------------------------------------
# 4. 路径与清理
# ---------------------------------------------------------------------------
def test_new_run_log_path_never_clobbers(tmp_path: Path) -> None:
    first = new_run_log_path(tmp_path, prefix="run")
    first.write_text("x", encoding="utf-8")
    second = new_run_log_path(tmp_path, prefix="run")
    assert second != first
    assert first.exists()


def test_prune_only_touches_run_logs(tmp_path: Path) -> None:
    """滚动日志 ``unifiedmedia.log`` 绝不能被运行日志的清理顺手删掉。"""
    main_log = tmp_path / "unifiedmedia.log"
    main_log.write_text("主日志", encoding="utf-8")
    (tmp_path / "unifiedmedia.log.1").write_text("备份", encoding="utf-8")
    for index in range(5):
        (tmp_path / f"run-2026010{index + 1}-000000.log").write_text(
            str(index), encoding="utf-8"
        )

    removed = prune_run_logs(tmp_path, keep=2, prefix="run")

    assert removed == 3
    assert main_log.is_file()
    assert (tmp_path / "unifiedmedia.log.1").is_file()
    assert len(list(tmp_path.glob("run-*.log"))) == 2


def test_prune_covers_cli_download_logs(tmp_path: Path) -> None:
    """★ 命令行（``prefix="download"``）落的是 ``download-*.log``，清理必须覆盖。

    这条是 1.5.2 的漏网之鱼：清理器只 glob ``run-*.log``，于是命令行那批
    运行日志永远不会被回收、只会一直堆积。
    """
    import os

    for index in range(4):
        path = tmp_path / f"download-2026010{index + 1}-000000.log"
        path.write_text(str(index), encoding="utf-8")
        os.utime(path, (1_000_000_000 + index, 1_000_000_000 + index))

    removed = prune_run_logs(tmp_path, keep=1)

    assert removed == 3, f"download-*.log 没被清理（只删了 {removed} 个）"
    left = sorted(path.name for path in tmp_path.glob("download-*.log"))
    assert left == ["download-20260104-000000.log"], "应保留最新一份命令行运行日志"


def test_prune_download_logs_keeps_main_log_and_backups(tmp_path: Path) -> None:
    """★ 反向锁：清理 ``download-*.log`` 时，主日志与 ``.1``~``.5`` 备份必须活着。"""
    import os

    main_log = tmp_path / "unifiedmedia.log"
    main_log.write_text("主日志", encoding="utf-8")
    backups = [tmp_path / f"unifiedmedia.log.{index}" for index in range(1, 6)]
    for path in backups:
        path.write_text("备份", encoding="utf-8")
        os.utime(path, (1_000_000_000, 1_000_000_000))
    for index in range(4):
        path = tmp_path / f"download-2026010{index + 1}-000000.log"
        path.write_text(str(index), encoding="utf-8")
        os.utime(path, (1_000_000_100 + index, 1_000_000_100 + index))

    removed = prune_run_logs(tmp_path, keep=1)

    assert removed == 3
    assert main_log.is_file(), "主日志绝不能被运行日志清理带走"
    assert all(path.is_file() for path in backups), "轮转备份（.1~.5）必须原样保留"
    assert len(list(tmp_path.glob("download-*.log"))) == 1


def test_open_run_log_prunes_both_prefixes(tmp_path: Path) -> None:
    """开 ``download`` 日志时也要顺手回收 ``run-*.log``（反之亦然）。"""
    import os

    for index in range(1, 4):
        path = tmp_path / f"run-2020010{index}-000000.log"
        path.write_text(str(index), encoding="utf-8")
        os.utime(path, (1_000_000_000 + index, 1_000_000_000 + index))
    main_log = tmp_path / "unifiedmedia.log"
    main_log.write_text("主日志", encoding="utf-8")

    logger = open_run_log(tmp_path, prefix="download", title="命令行下载", keep=2)
    logger.close()

    run_logs = sorted(path.name for path in tmp_path.glob("run-*.log"))
    assert run_logs == ["run-20200103-000000.log"], "开 download 日志时没有回收旧的 run 日志"
    assert len(list(tmp_path.glob("download-*.log"))) == 1
    assert main_log.is_file()


def test_run_logger_survives_unwritable_directory(tmp_path: Path) -> None:
    """目录不可写时退化成不落盘，但绝不抛给调用方。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("我是文件，不是目录", encoding="utf-8")
    logger = RunLogger(blocker / "run.log")
    logger.info("写不进去也不能炸")
    logger.record_result("x", state="failed", error="boom")
    logger.finish(reason="error")
    assert logger.counts["failed"] == 1


# ---------------------------------------------------------------------------
# 5. 下载服务接入点：批次开始 / 每条结果 / 批次结束结论
# ---------------------------------------------------------------------------
class _FailRunner:
    def run(self, command, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        return ProcessOutcome(exit_code=1, lines=["ERROR: boom"], stderr_tail="boom")

    def cancel(self) -> None:  # pragma: no cover - 本用例不取消
        pass


def test_downloader_service_logs_batch_events(tmp_path: Path) -> None:
    service = DownloaderService(
        runner_factory=lambda: _FailRunner(), max_attempts=1
    )
    log_path = Path(
        service.begin_run_log(tmp_path / "logs", total=1, extra={"out_dir": "out"})
    )
    assert log_path.is_file()
    try:
        service.submit(
            "https://example.test/video", DownloadOptions(output_dir=tmp_path / "out")
        )
        assert service.wait(timeout=20.0) is True
    finally:
        service.end_run_log(reason="completed")
        service.shutdown(timeout=2.0)

    text = _read(log_path)
    assert "【批次开始】共 1 条" in text
    assert "【结果】FAIL" in text
    assert "成功 0 / 失败 1" in text
    assert "【批次结束结论】" in text
    # 未接入运行日志时什么都不写（默认行为不变）
    plain = DownloaderService(runner_factory=lambda: _FailRunner(), max_attempts=1)
    assert plain.run_log_path == ""
    plain.submit("https://example.test/v2", DownloadOptions(output_dir=tmp_path / "o2"))
    assert plain.wait(timeout=20.0) is True
    plain.shutdown(timeout=2.0)
    assert plain.run_log_path == ""
