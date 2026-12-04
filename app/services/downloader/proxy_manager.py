"""代理探测 + SOCKS5 → 同端口 HTTP 降级（纯 Python，零 Qt 依赖）。

职责边界（对齐上游 ``proxy_manager.py`` 的 ``validate_proxy`` 与
``_scanner_usable_proxy``，但探测范围按"离线可判定"收缩）：

- :func:`validate_proxy` 返回**结构化**结果：``ok`` / 失败阶段 / 可读中文错误 /
  最终可用的代理串，调用方（设置页、扫描器、下载器）不必再解析异常文本；
- 失败阶段分四档：``format``（格式）→ ``dns``（解析）→ ``tcp``（连接）→
  ``protocol``（SOCKS5 握手）；
- **不联网**：只探测到"代理本身能不能连、是不是 SOCKS5"，不做 CONNECT/TLS
  打洞。上游会拿 ``www.gstatic.com:443`` 做一次真实 HTTPS 请求，那让每一次
  "测试连通"都变成一次出网访问，且没有网络时必然失败、看不出是代理问题还是
  外网问题。这里改成两段式：本模块判"代理是否活着"，外网是否通由真正的
  下载器在 `--proxy <url>` 里自然暴露。
- **SOCKS5 → HTTP 降级**：本地代理程序（Clash/V2Ray 等）常把 mixed 端口同时
  暴露成 HTTP 与 SOCKS5；用户按 ``socks5://host:port`` 填了，实测该端口不是
  SOCKS5 时自动改用同端口的 ``http://host:port``，并把**最终可用的串**放进
  ``effective_proxy`` 交给调用方。

PySocks：yt-dlp 走 ``socks5://`` 时需要它；本模块的探测与降级用原生 socket
实现，**不依赖** PySocks（:func:`pysocks_available` 只用于诊断提示）。
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = [
    "PROXY_SCHEMES",
    "STAGE_DNS",
    "STAGE_FORMAT",
    "STAGE_OK",
    "STAGE_PROTOCOL",
    "STAGE_TCP",
    "ProxyEndpoint",
    "ProxyProbeResult",
    "parse_proxy",
    "probe_endpoint",
    "pysocks_available",
    "socks_fallback_endpoint",
    "usable_proxy",
    "validate_proxy",
]

#: 支持的代理协议（``socks`` 视为 ``socks5``）。
PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})

#: 失败/成功阶段标记。
STAGE_OK: str = "ok"
STAGE_FORMAT: str = "format"
STAGE_DNS: str = "dns"
STAGE_TCP: str = "tcp"
STAGE_PROTOCOL: str = "protocol"

_STAGE_LABELS: dict[str, str] = {
    STAGE_OK: "可用",
    STAGE_FORMAT: "格式",
    STAGE_DNS: "域名解析",
    STAGE_TCP: "端口连接",
    STAGE_PROTOCOL: "协议握手",
}

#: SOCKS5 握手：版本 5，1 种方法，无认证。
_SOCKS5_GREETING: bytes = b"\x05\x01\x00"


@dataclass(frozen=True)
class ProxyEndpoint:
    """一个规范化后的代理端点。"""

    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        auth = ""
        if self.username:
            auth = f"{self.username}:{self.password}@" if self.password else f"{self.username}@"
        return f"{self.scheme}://{auth}{host}:{self.port}"

    @property
    def is_socks(self) -> bool:
        return self.scheme in {"socks5", "socks5h"}


@dataclass(frozen=True)
class ProxyProbeResult:
    """一次代理探测的结构化结果。"""

    ok: bool
    stage: str
    message: str
    requested: str = ""
    effective_proxy: str = ""
    downgraded: bool = False
    elapsed_ms: int = 0

    @property
    def stage_label(self) -> str:
        return _STAGE_LABELS.get(self.stage, self.stage)


def pysocks_available() -> bool:
    """PySocks 是否可导入（yt-dlp 用 ``socks5://`` 时需要；仅诊断用）。"""
    try:
        import socks  # noqa: F401
    except Exception:  # noqa: BLE001 - 任何导入失败都等价于"没有"
        return False
    return True


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def parse_proxy(raw: str, *, default_scheme: str = "http") -> ProxyEndpoint | None:
    """把用户输入的代理串规范化；无法识别时返回 ``None``。

    接受 ``host:port``（补默认协议）、``http|https|socks|socks5|socks5h://``，
    以及带 ``user:pass@`` 的形式（认证信息原样保留给 yt-dlp）。
    """
    value = str(raw or "").strip()
    if not value:
        return None
    candidate = value if "://" in value else f"{default_scheme}://{value}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    scheme = parsed.scheme.casefold()
    if scheme == "socks":
        scheme = "socks5"
    if scheme not in PROXY_SCHEMES:
        return None
    try:
        port = parsed.port
    except ValueError:  # 端口越界 / 非数字
        return None
    host = parsed.hostname
    if not host or not port:
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not (0 < port < 65536):
        return None
    return ProxyEndpoint(
        scheme=scheme,
        host=host,
        port=port,
        username=parsed.username or "",
        password=parsed.password or "",
    )


def socks_fallback_endpoint(endpoint: ProxyEndpoint) -> ProxyEndpoint | None:
    """SOCKS5 端点的同端口 HTTP 候选；非 SOCKS5 返回 ``None``。"""
    if not endpoint.is_socks:
        return None
    return ProxyEndpoint("http", endpoint.host, endpoint.port)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------
def _describe_connect_error(exc: BaseException, endpoint: ProxyEndpoint, timeout: float) -> str:
    """把 ``OSError`` 翻译成能照做的中文。"""
    target = f"{endpoint.host}:{endpoint.port}"
    if isinstance(exc, socket.timeout) or "timed out" in str(exc).casefold():
        return f"连接超时（{timeout:g}s 内无响应）：{target}"
    if isinstance(exc, ConnectionRefusedError) or "refused" in str(exc).casefold():
        return f"连接被拒绝：{target} 上没有程序在监听"
    text = str(exc).strip() or type(exc).__name__
    return f"无法连接 {target}：{text}"


def _probe_socks5_greeting(endpoint: ProxyEndpoint, timeout: float) -> tuple[bool, str]:
    """只做 SOCKS5 问候（方法选择），验证对端确实说 SOCKS5。

    不发 CONNECT，因此不触碰外网；足以区分"mixed 端口里的 HTTP 监听"与
    "真正的 SOCKS5 监听"。
    """
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(_SOCKS5_GREETING)
            reply = sock.recv(2)
    except OSError as exc:
        return False, _describe_connect_error(exc, endpoint, timeout)
    if len(reply) < 2:
        return False, (
            f"{endpoint.host}:{endpoint.port} 未返回 SOCKS5 应答（很可能不是 SOCKS5 端口）"
        )
    if reply[0] != 0x05:
        return False, (
            f"{endpoint.host}:{endpoint.port} 返回的不是 SOCKS5 应答"
            f"（首字节 0x{reply[0]:02x}，很可能不是 SOCKS5 端口）"
        )
    if reply[1] != 0x00:
        return False, (
            f"SOCKS5 代理拒绝匿名连接（方法 0x{reply[1]:02x}），"
            "需要带账号密码的代理串"
        )
    return True, f"SOCKS5 握手成功：{endpoint.host}:{endpoint.port}"


def probe_endpoint(endpoint: ProxyEndpoint, *, timeout: float = 3.0) -> ProxyProbeResult:
    """探测一个端点：域名解析 → TCP → （SOCKS5 才做）协议握手。"""
    started = time.monotonic()
    requested = endpoint.url

    def _fail(stage: str, message: str) -> ProxyProbeResult:
        return ProxyProbeResult(
            ok=False,
            stage=stage,
            message=message,
            requested=requested,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    # 1) 域名解析
    try:
        socket.getaddrinfo(endpoint.host, endpoint.port, 0, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return _fail(STAGE_DNS, f"域名解析失败：无法解析 {endpoint.host}（{exc.strerror or exc}）")
    except OSError as exc:  # pragma: no cover - 极少见
        return _fail(STAGE_DNS, f"域名解析失败：{exc}")

    # 2) 端口连接
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=timeout):
            pass
    except OSError as exc:
        return _fail(STAGE_TCP, _describe_connect_error(exc, endpoint, timeout))

    # 3) SOCKS5 协议握手（HTTP 代理到这一步就算通了）
    if endpoint.is_socks:
        ok, message = _probe_socks5_greeting(endpoint, timeout)
        if not ok:
            return _fail(STAGE_PROTOCOL, message)
    else:
        message = f"代理端口可达：{endpoint.host}:{endpoint.port}"

    return ProxyProbeResult(
        ok=True,
        stage=STAGE_OK,
        message=message,
        requested=requested,
        effective_proxy=requested,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )


def validate_proxy(
    raw: str,
    *,
    timeout: float = 3.0,
    allow_socks_fallback: bool = True,
) -> ProxyProbeResult:
    """校验代理串，必要时把 SOCKS5 降级到同端口 HTTP。

    Args:
        raw: 用户输入的代理串（``http://h:p`` / ``socks5://h:p`` / ``h:p``）。
        timeout: 单次连接/握手的超时秒数（调用方负责放到工作线程里跑）。
        allow_socks_fallback: 允许 SOCKS5 → HTTP 同端口降级。

    Returns:
        :class:`ProxyProbeResult`；成功时 ``effective_proxy`` 是**最终可用**的
        代理串（降级后可能是 ``http://host:port``）。

    空串视为"不使用代理"，返回 ``ok=True``（设置页的"直连"分支）。
    """
    started = time.monotonic()
    text = str(raw or "").strip()
    if not text:
        return ProxyProbeResult(
            ok=True,
            stage=STAGE_OK,
            message="未设置代理（直连）",
            requested="",
            elapsed_ms=0,
        )

    endpoint = parse_proxy(text)
    if endpoint is None:
        return ProxyProbeResult(
            ok=False,
            stage=STAGE_FORMAT,
            message=(
                "代理地址无效：需要 http://host:port 或 socks5://host:port"
                "（协议、主机、端口都要有）"
            ),
            requested=text,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    first = probe_endpoint(endpoint, timeout=timeout)
    if first.ok:
        return first

    fallback = socks_fallback_endpoint(endpoint) if allow_socks_fallback else None
    if fallback is None:
        return first

    second = probe_endpoint(fallback, timeout=timeout)
    elapsed = int((time.monotonic() - started) * 1000)
    if second.ok:
        return ProxyProbeResult(
            ok=True,
            stage=STAGE_OK,
            message=(
                f"SOCKS5 不可用（{first.message}），"
                f"已降级为同端口 HTTP 代理：{fallback.url}"
            ),
            requested=text,
            effective_proxy=fallback.url,
            downgraded=True,
            elapsed_ms=elapsed,
        )
    return ProxyProbeResult(
        ok=False,
        stage=second.stage if second.stage != STAGE_OK else first.stage,
        message=(
            f"SOCKS5 与同端口 HTTP 都不可用：{first.message}；{second.message}"
        ),
        requested=text,
        elapsed_ms=elapsed,
    )


def usable_proxy(raw: str, *, timeout: float = 3.0) -> str:
    """返回最终可用的代理串（降级后的那个）；不可用时返回空串。

    扫描器只需这一行就能拿到"该用哪个串去跑 yt-dlp"：
    ``usable_proxy("socks5://127.0.0.1:7890")`` → ``"http://127.0.0.1:7890"``
    （当该端口其实是 mixed 的 HTTP 监听时）。
    """
    result = validate_proxy(raw, timeout=timeout)
    return result.effective_proxy if result.ok else ""
