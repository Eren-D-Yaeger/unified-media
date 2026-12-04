"""代理探测 + SOCKS5→HTTP 降级单元测试（全部离线）。

「不可达」一律用 ``127.0.0.1:1``：本机立即 RST，不依赖外网、不等待超时。
「可用」一律用本进程里现开的监听端口，因此不需要真的装一个代理程序。
"""

from __future__ import annotations

import socket
import threading
from contextlib import contextmanager
from typing import Iterator

from app.services.downloader.proxy_manager import (
    STAGE_FORMAT,
    STAGE_OK,
    STAGE_PROTOCOL,
    STAGE_TCP,
    parse_proxy,
    pysocks_available,
    probe_endpoint,
    socks_fallback_endpoint,
    usable_proxy,
    validate_proxy,
)

#: 本机必然无人监听的端口（Windows 下立即 ConnectionRefused）。
DEAD_PORT = 1


class _LocalListener:
    """最小 TCP 监听器：接受连接、读掉问候、按需回一段字节。"""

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
            except OSError:  # 监听器已关闭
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
# 解析
# ---------------------------------------------------------------------------
def test_parse_proxy_accepts_common_forms() -> None:
    assert parse_proxy("127.0.0.1:7890").url == "http://127.0.0.1:7890"
    assert parse_proxy("socks://127.0.0.1:7890").scheme == "socks5"
    assert parse_proxy("socks5h://127.0.0.1:7890").is_socks is True
    assert parse_proxy("http://user:pass@127.0.0.1:7890").url == (
        "http://user:pass@127.0.0.1:7890"
    )


def test_parse_proxy_rejects_invalid_text() -> None:
    assert parse_proxy("") is None
    assert parse_proxy("not-a-proxy") is None       # 缺端口
    assert parse_proxy("ftp://127.0.0.1:21") is None  # 不支持的协议
    assert parse_proxy("http://127.0.0.1:99999") is None  # 端口越界


def test_socks_fallback_endpoint_only_for_socks() -> None:
    socks = parse_proxy("socks5://127.0.0.1:7890")
    assert socks is not None
    fallback = socks_fallback_endpoint(socks)
    assert fallback is not None and fallback.url == "http://127.0.0.1:7890"
    http = parse_proxy("http://127.0.0.1:7890")
    assert http is not None and socks_fallback_endpoint(http) is None


# ---------------------------------------------------------------------------
# 探测：可用 / 非法格式 / 不可达
# ---------------------------------------------------------------------------
def test_validate_accepts_reachable_proxy() -> None:
    with _listener() as server:
        result = validate_proxy(f"http://127.0.0.1:{server.port}", timeout=1.0)

    assert result.ok is True
    assert result.stage == STAGE_OK
    assert result.effective_proxy == f"http://127.0.0.1:{server.port}"
    assert result.downgraded is False
    assert "可达" in result.message


def test_validate_rejects_invalid_format() -> None:
    result = validate_proxy("not-a-proxy")

    assert result.ok is False
    assert result.stage == STAGE_FORMAT
    assert "无效" in result.message
    assert result.effective_proxy == ""


def test_validate_unreachable_port_fails_at_tcp_stage() -> None:
    result = validate_proxy(f"http://127.0.0.1:{DEAD_PORT}", timeout=0.5)

    assert result.ok is False
    assert result.stage == STAGE_TCP
    assert "127.0.0.1" in result.message
    assert result.elapsed_ms >= 0


def test_validate_empty_means_direct_connection() -> None:
    result = validate_proxy("")
    assert result.ok is True
    assert "直连" in result.message


# ---------------------------------------------------------------------------
# SOCKS5 协议判定 + 降级
# ---------------------------------------------------------------------------
def test_socks5_port_that_answers_greeting_is_ok() -> None:
    with _listener(reply=b"\x05\x00") as server:
        result = validate_proxy(f"socks5://127.0.0.1:{server.port}", timeout=1.0)

    assert result.ok is True
    assert result.downgraded is False
    assert result.effective_proxy == f"socks5://127.0.0.1:{server.port}"
    assert "SOCKS5 握手成功" in result.message


def test_socks5_downgrades_to_same_port_http() -> None:
    """mixed 端口：不是 SOCKS5，但同端口的 HTTP 监听是通的 → 自动降级。"""
    with _listener(reply=b"HTTP/1.1 400 Bad Request\r\n\r\n") as server:
        result = validate_proxy(f"socks5://127.0.0.1:{server.port}", timeout=1.0)

    assert result.ok is True
    assert result.downgraded is True
    assert result.effective_proxy == f"http://127.0.0.1:{server.port}"
    assert "降级" in result.message


def test_socks5_on_dead_port_reports_both_failures() -> None:
    result = validate_proxy(f"socks5://127.0.0.1:{DEAD_PORT}", timeout=0.5)

    assert result.ok is False
    assert result.stage == STAGE_TCP
    assert "SOCKS5 与同端口 HTTP 都不可用" in result.message


def test_probe_endpoint_reports_protocol_stage_for_non_socks_port() -> None:
    with _listener(reply=b"GET / HTTP/1.1\r\n\r\n") as server:
        endpoint = parse_proxy(f"socks5://127.0.0.1:{server.port}")
        assert endpoint is not None
        result = probe_endpoint(endpoint, timeout=1.0)

    assert result.ok is False
    assert result.stage == STAGE_PROTOCOL


def test_usable_proxy_returns_downgraded_string() -> None:
    with _listener(reply=b"HTTP/1.1 400 Bad Request\r\n\r\n") as server:
        assert usable_proxy(f"socks5://127.0.0.1:{server.port}", timeout=1.0) == (
            f"http://127.0.0.1:{server.port}"
        )
    assert usable_proxy(f"http://127.0.0.1:{DEAD_PORT}", timeout=0.5) == ""


def test_pysocks_probe_is_bool() -> None:
    """PySocks 只是诊断提示，装没装都不能抛异常。"""
    assert isinstance(pysocks_available(), bool)
