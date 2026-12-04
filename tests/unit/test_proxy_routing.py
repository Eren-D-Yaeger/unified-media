"""代理解析接线（``proxy_routing``）单元测试（**全部离线**）。

要锁住四件事：

1. **没配代理 → 命令字节级完全不变**（1.5.2 行为，一个 token 都不许加）；
2. 配了代理 → 用**降级判定后**的串（``socks5://`` 端口其实是 HTTP → 同端口 http）；
3. 探测失败 → **继续用原始串**并落 WARNING（不因为一次探测失败阻断下载）；
4. 设置变了只影响**新提交**的任务，已经在跑/已排队的任务保持自己的快照。

「不可达」用 ``127.0.0.1:1``（本机立即 RST）；「可用」用本进程现开的监听端口。
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

from app.services.downloader import proxy_routing
from app.services.downloader.download_service import DownloaderService
from app.services.downloader.models import DownloadOptions
from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.profile_scanner import ProfileScanner
from app.services.downloader.proxy_routing import resolve_proxy_text
from app.services.downloader.ytdlp_commands import build_download_command

pytestmark = pytest.mark.unit

#: 本机必然无人监听的端口。
DEAD_PORT = 1

URL = "https://example.test/watch?v=abc12345678"

ROUTE_LOGGER = proxy_routing.LOGGER_NAME


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """每个用例开始/结束都清缓存：探测结论不许跨用例泄漏。"""
    proxy_routing.clear_proxy_cache()
    yield
    proxy_routing.clear_proxy_cache()


# ---------------------------------------------------------------------------
# 本地监听器（冒充"mixed 端口里的 HTTP 监听"）
# ---------------------------------------------------------------------------
class _LocalListener:
    def __init__(self, reply: bytes = b"") -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port: int = self._sock.getsockname()[1]
        self._reply = reply
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(0.2)
                    conn.recv(64)
                    if self._reply:
                        conn.sendall(self._reply)
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


@contextmanager
def _listener(reply: bytes = b"") -> Iterator[_LocalListener]:
    server = _LocalListener(reply)
    try:
        yield server
    finally:
        server.close()


# ---------------------------------------------------------------------------
# 假 runner：只记录命令行，直接返回"失败"（不需要真产物，跑一次就够）
# ---------------------------------------------------------------------------
class _RecordingRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        self.commands.append(list(command))
        return ProcessOutcome(exit_code=1, lines=["ERROR: fake"], stderr_tail="fake")

    def cancel(self) -> None:  # pragma: no cover - 本文件不取消
        pass


def _service(runner: _RecordingRunner, **kwargs) -> DownloaderService:
    return DownloaderService(runner_factory=lambda: runner, max_attempts=1, **kwargs)


# ---------------------------------------------------------------------------
# 1. 无代理：命令字节级不变
# ---------------------------------------------------------------------------
def test_no_proxy_keeps_download_command_byte_identical(tmp_path: Path) -> None:
    """没配代理 → 命令行与"完全不经过服务层"的基线**逐字节相同**。"""
    out = tmp_path / "out"
    out.mkdir()
    runner = _RecordingRunner()
    service = _service(runner)
    try:
        service.submit(URL, DownloadOptions(output_dir=out, proxy=""))
        assert service.wait(timeout=20.0) is True
    finally:
        service.shutdown(timeout=2.0)

    assert runner.commands, "服务层没有真正跑起来（没记录到命令行）"
    baseline = build_download_command(URL, DownloadOptions(output_dir=out))
    assert runner.commands[0] == baseline, "无代理时命令行被改动了（1.5.2 行为被破坏）"
    assert "--proxy" not in runner.commands[0]


def test_blank_proxy_is_direct_and_never_probed() -> None:
    """空串 / 纯空白 → 直连，且**一次探测都不做**。"""

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("空代理不该触发探测")

    assert resolve_proxy_text("", probe=_boom) == ""
    assert resolve_proxy_text("   ", probe=_boom) == ""
    assert resolve_proxy_text(None, probe=_boom) == ""  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. 配了代理：用降级后的串
# ---------------------------------------------------------------------------
def test_configured_proxy_uses_downgraded_string(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with _listener(reply=b"HTTP/1.1 400 Bad Request\r\n\r\n") as server:
        raw = f"socks5://127.0.0.1:{server.port}"
        runner = _RecordingRunner()
        service = _service(runner)
        try:
            task = service.submit(URL, DownloadOptions(output_dir=out, proxy=raw))
            assert service.wait(timeout=20.0) is True
        finally:
            service.shutdown(timeout=2.0)

    expected = f"http://127.0.0.1:{server.port}"
    assert task.options.proxy == expected, "任务没有拿到降级后的代理串"
    command = runner.commands[0]
    assert "--proxy" in command
    assert command[command.index("--proxy") + 1] == expected


# ---------------------------------------------------------------------------
# 3. 探测失败：继续用原始串 + WARNING
# ---------------------------------------------------------------------------
def test_probe_failure_keeps_raw_proxy_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    raw = f"http://127.0.0.1:{DEAD_PORT}"
    runner = _RecordingRunner()
    service = _service(runner)
    try:
        with caplog.at_level(logging.WARNING, logger=ROUTE_LOGGER):
            task = service.submit(URL, DownloadOptions(output_dir=out, proxy=raw))
            assert service.wait(timeout=20.0) is True
    finally:
        service.shutdown(timeout=2.0)

    # ★ 保守选择：探测失败**不拦截**，照原串交给 yt-dlp（探测可能误判）
    assert task.options.proxy == raw
    command = runner.commands[0]
    assert command[command.index("--proxy") + 1] == raw
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert warnings, "探测失败没有落 WARNING"
    assert any("代理探测未通过" in record.getMessage() for record in warnings)


def test_probe_exception_falls_back_quietly_to_raw(tmp_path: Path) -> None:
    """探测函数本身抛异常也不许把任务打死（回落原始串）。"""

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("探测炸了")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(proxy_routing, "validate_proxy", _boom)
    try:
        assert resolve_proxy_text("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# 4. 扫描路径同样走降级判定
# ---------------------------------------------------------------------------
class _ScanRunner:
    """假 yt-dlp：返回一份 flat 播放列表（标题/时长都有 → 不触发补全）。"""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[list[str]] = []

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        self.calls.append(list(command))
        return ProcessOutcome(exit_code=0, lines=[json.dumps(self.payload)])

    def cancel(self) -> None:  # pragma: no cover
        pass


def _flat_payload() -> dict:
    return {
        "_type": "playlist",
        "entries": [
            {
                "id": "abc12345678",
                "url": "https://www.youtube.com/watch?v=abc12345678",
                "title": "示例条目",
                "duration": 10,
            }
        ],
    }


def test_scanner_uses_downgraded_proxy() -> None:
    with _listener(reply=b"HTTP/1.1 400 Bad Request\r\n\r\n") as server:
        runner = _ScanRunner(_flat_payload())
        scanner = ProfileScanner(
            runner_factory=lambda: runner,
            proxy=f"socks5://127.0.0.1:{server.port}",
            retry_delay=0.0,
        )
        entries = scanner.scan("https://www.youtube.com/@demo", limit=1)

    assert entries, "扫描器没有返回条目（假 yt-dlp 没被调用？）"
    command = runner.calls[0]
    assert command[command.index("--proxy") + 1] == f"http://127.0.0.1:{server.port}"


def test_scanner_without_proxy_adds_no_proxy_flag() -> None:
    runner = _ScanRunner(_flat_payload())
    scanner = ProfileScanner(runner_factory=lambda: runner, retry_delay=0.0)
    scanner.scan("https://www.youtube.com/@demo", limit=1)

    assert "--proxy" not in runner.calls[0]


# ---------------------------------------------------------------------------
# 5. 设置变更只影响新任务
# ---------------------------------------------------------------------------
def test_setting_change_applies_only_to_new_tasks(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with _listener(reply=b"HTTP/1.1 400 Bad Request\r\n\r\n") as server:
        downgraded = f"http://127.0.0.1:{server.port}"
        runner = _RecordingRunner()
        service = _service(runner)
        try:
            first = service.submit(
                URL, DownloadOptions(output_dir=out, proxy=f"socks5://127.0.0.1:{server.port}")
            )
            # 用户在任务已经提交之后把代理清空（模拟"设置页改了"）
            second = service.submit(URL + "&b", DownloadOptions(output_dir=out, proxy=""))
            assert service.wait(timeout=20.0) is True
        finally:
            service.shutdown(timeout=2.0)

    assert first.options.proxy == downgraded, "已提交的任务被后来的设置改动影响了"
    assert second.options.proxy == "", "新任务没有读到新设置（应走直连）"


# ---------------------------------------------------------------------------
# 6. 缓存：同一串 30 秒内只探一次
# ---------------------------------------------------------------------------
def test_resolution_is_cached_between_calls() -> None:
    calls: list[str] = []

    class _Ok:
        ok = True
        stage = "ok"
        message = "ok"
        downgraded = False

        def __init__(self, url: str) -> None:
            self.effective_proxy = url

    def _probe(raw: str, *, timeout: float = 0.0):  # noqa: ANN202
        calls.append(raw)
        return _Ok(raw)

    raw = "http://127.0.0.1:7890"
    assert resolve_proxy_text(raw, probe=_probe) == raw
    assert resolve_proxy_text(raw, probe=_probe) == raw
    assert calls == [raw], "同一代理串被重复探测了（缓存没生效）"

    proxy_routing.clear_proxy_cache()
    assert resolve_proxy_text(raw, probe=_probe) == raw
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 7. 探测不在 GUI 线程：提交只做零成本格式判定，worker 才真探
# ---------------------------------------------------------------------------
class _SlowProbe:
    """假解析器（注入点 ``proxy_resolver``：串 → 串）：耗时 0.8s，记录调用线程。"""

    def __init__(self, delay: float = 0.8) -> None:
        self.delay = delay
        self.calls: list[tuple[str, str]] = []

    def __call__(self, raw: str) -> str:
        self.calls.append((str(raw), threading.current_thread().name))
        time.sleep(self.delay)
        return str(raw)


def test_submit_never_probes_in_calling_thread(tmp_path: Path) -> None:
    """★ 点「开始下载」不许等探测：提交必须立刻返回，探测只发生在 worker 线程。

    配的是黑洞 socks5（``127.0.0.1:1`` 立即 RST，真实探测也要等超时），
    假解析器故意睡 0.8s —— 若它跑在提交线程里，``submit`` 至少慢 0.8s。
    """
    out = tmp_path / "out"
    out.mkdir()
    probe = _SlowProbe()
    runner = _RecordingRunner()
    service = DownloaderService(
        runner_factory=lambda: runner, max_attempts=1, proxy_resolver=probe
    )
    try:
        started = time.monotonic()
        task = service.submit(
            URL, DownloadOptions(output_dir=out, proxy="socks5://127.0.0.1:1")
        )
        submit_elapsed = time.monotonic() - started
        assert submit_elapsed < 0.5, (
            f"submit() 在 GUI 线程里等了 {submit_elapsed:.2f}s（探测没移出提交路径）"
        )
        assert service.wait(timeout=20.0) is True
    finally:
        service.shutdown(timeout=5.0)

    assert task.options.proxy == "socks5://127.0.0.1:1"
    assert len(probe.calls) == 1, f"代理解析次数异常：{probe.calls}"
    assert probe.calls[0][0] == "socks5://127.0.0.1:1"
    assert probe.calls[0][1].startswith("dl-worker"), (
        f"代理解析跑在 {probe.calls[0][1]}，不是 worker 线程"
    )


def test_worker_resolves_proxy_before_building_command(tmp_path: Path) -> None:
    """★ worker 里真的做了解析：命令行拿到的是降级后的串。"""
    out = tmp_path / "out"
    out.mkdir()
    raw = "socks5://127.0.0.1:7890"
    downgraded = "http://127.0.0.1:7890"
    calls: list[str] = []

    def _resolver(value: str) -> str:
        calls.append(value)
        return downgraded

    runner = _RecordingRunner()
    service = DownloaderService(
        runner_factory=lambda: runner, max_attempts=1, proxy_resolver=_resolver
    )
    try:
        task = service.submit(URL, DownloadOptions(output_dir=out, proxy=raw))
        assert service.wait(timeout=20.0) is True
    finally:
        service.shutdown(timeout=2.0)

    assert calls == [raw], "worker 没有解析代理（或重复解析）"
    assert task.options.proxy == downgraded
    command = runner.commands[0]
    assert command[command.index("--proxy") + 1] == downgraded


def test_malformed_proxy_is_settled_without_probing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """格式明显非法：提交阶段就定案，worker 也不白等 1.5s 探测；但要留 WARNING。"""
    out = tmp_path / "out"
    out.mkdir()
    calls: list[str] = []

    def _probe(value: str, *, timeout: float = 0.0) -> str:  # noqa: ARG001
        calls.append(value)
        raise AssertionError("格式非法的代理串不该被探测")

    runner = _RecordingRunner()
    service = DownloaderService(
        runner_factory=lambda: runner, max_attempts=1, proxy_resolver=_probe
    )
    try:
        with caplog.at_level(logging.WARNING, logger=ROUTE_LOGGER):
            task = service.submit(URL, DownloadOptions(output_dir=out, proxy="http://h:99999"))
            assert service.wait(timeout=20.0) is True
    finally:
        service.shutdown(timeout=2.0)

    assert calls == [], "格式非法的代理串被探测了"
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("代理串格式无法识别" in r.getMessage() for r in warnings), (
        "格式判死没有留 WARNING（配错代理会变成静默失败）"
    )
    # 原串照旧交给下载器去打（回落语义：不拦截、让真错误暴露出来）
    assert task.options.proxy == "http://h:99999"
    command = runner.commands[0]
    assert command[command.index("--proxy") + 1] == "http://h:99999"
