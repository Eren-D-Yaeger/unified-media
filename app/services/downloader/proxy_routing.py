"""把「用户配置的代理串」解析成「本次运行真正要用的代理串」。

这一层只做三件事，且都是纯 Python（零 Qt、零网络副作用）：

1. **空串快路径**：没配代理 → 立即返回 ``""``，**不探测、不写日志、不加任何
   命令行 token**。这是 1.5.2 的既有行为，一行都不许变（有测试锁死）。
2. **SOCKS5 → 同端口 HTTP 降级**：委托 :func:`~app.services.downloader.
   proxy_manager.validate_proxy`，拿它的 ``effective_proxy``（Clash/V2Ray 的
   mixed 端口常常同时是 HTTP 与 SOCKS5，用户按 socks5 填、端口其实只认 HTTP
   时，这里自动换成 ``http://host:port``）。
3. **探测失败不阻断下载**：回落「原始串」并落 WARNING。

为什么探测失败要回落原始串，而不是照 :func:`usable_proxy` 的语义返回空串
（= 直连）或直接报错停止：

- 探测只看「端口通不通 / 对端是不是真的说 SOCKS5」，**不验证认证**：带账号
  密码的 SOCKS5 代理会回 ``0xFF``（"没有可接受的认证方法"），
  :func:`validate_proxy` 会判成 ``protocol`` 阶段失败。按"探测失败 = 不可用"
  去拦截，等于把「本来就配了认证的代理」全部判死。
- 探测有超时（默认 1.5s）：代理程序正在启动、防火墙瞬时丢包、机器刚从睡眠
  恢复，都会让一次探测假失败。用一次探测的结论去阻断用户的整批下载，代价
  远大于收益。
- 真错了会有人兜底：yt-dlp / requests 拿原始串去打，失败信息由
  :func:`~app.services.downloader.profile_scanner.friendly_scan_error` 的
  ``proxy`` 标记翻成中文。用户看到的是「代理连不上」，而不是「任务被我们
  自己拦下了」——后者连重试的机会都没有。

缓存：同一串在 :data:`CACHE_TTL_S` 秒内只探一次。批量下载 26 条不会探 26 次，
也不会在 GUI 线程里反复付 DNS/TCP 的等待。

**两段式（1.5.3）**：探测会 DNS + TCP，最坏 2×1.5s。这个等待绝不能发生在
GUI 线程里（用户点「开始下载」，界面就冻结）。所以拆成两步：

1. :func:`prefilter_proxy_text` —— **零成本**（只做字符串处理），提交任务的
   那一侧（``DownloaderService.submit``）只调它：空串立刻定成直连，非空串
   原样带进任务，**一次网络动作都不做**；
2. :func:`resolve_proxy_text` —— 真正探测 + 降级，只允许在 **worker / 扫描
   线程**里调（``DownloaderService._run_task``、``ProfileScanner``、
   ``InstagramProfileScanner``）。

两步共用同一个 30s 缓存，所以"提交 26 条"仍然只探 1 次。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from app.bootstrap.logging_setup import redact_text
from app.services.downloader.proxy_manager import (
    ProxyProbeResult,
    parse_proxy,
    validate_proxy,
)

__all__ = [
    "CACHE_TTL_S",
    "DEFAULT_ROUTE_TIMEOUT_S",
    "LOGGER_NAME",
    "ProxyDecision",
    "clear_proxy_cache",
    "prefilter_proxy_text",
    "resolve_proxy_text",
]

#: 单次探测的域名解析 / TCP / SOCKS5 握手超时（秒）。
#: 比设置页「测试连通」的 3.0s 更短：这条路径在用户点「开始下载」时同步执行，
#: 宁可少等、把真正的失败交给下载器报。
DEFAULT_ROUTE_TIMEOUT_S: float = 1.5

#: 同一代理串的探测结论缓存多久（秒）。改设置 = 换串 = 新 key，立刻重探。
CACHE_TTL_S: float = 30.0

#: 日志命名空间（与 downloader 其它模块同一棵树）。
LOGGER_NAME: str = "unifiedmedia.downloader.proxy_route"

_LOGGER = logging.getLogger(LOGGER_NAME)

#: ``原始串 → (过期单调时刻, 解析结果)``。
_cache: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()


def clear_proxy_cache() -> None:
    """清空探测缓存（测试与"改完设置立刻重探"的场景使用）。"""
    with _cache_lock:
        _cache.clear()


def _masked(text: str) -> str:
    """日志里的代理串要脱敏（``http://user:pass@host:port`` 不许留密码）。"""
    try:
        return redact_text(text)
    except Exception:  # noqa: BLE001 - 脱敏失败也不能让日志调用抛异常
        return text


@dataclass(frozen=True)
class ProxyDecision:
    """提交阶段（GUI 线程）的零成本判定结果。

    Attributes:
        text: 立刻可以确定的代理串。空串 = 直连（不加任何命令行 token）。
        needs_probe: ``True`` = 还得在 worker 线程里探测/降级；
            ``False`` = 已经能定下来（空串，或格式非法→原样交给下载器报错）。
        reason: 判定依据（``empty`` / ``format`` / ``pending``），只用于日志。
    """

    text: str = ""
    needs_probe: bool = False
    reason: str = ""


def prefilter_proxy_text(raw: str) -> ProxyDecision:
    """**零成本**判定（不 DNS、不 TCP、不加锁，可在 GUI 线程调用）。

    只做两件立刻能做完的事：

    1. 空 / 纯空白 → 直连（``text=""``，不探测）；
    2. 格式明显非法（``parse_proxy`` 已能离线判死的串）→ 原样返回，
       且**不安排探测**：这种串探测必然失败，白等 1.5s 也改不出可用值；
       交给下载器照原串去打、由它报错，与"探测失败回落原始串"的结果一致。

    其余情况一律 ``needs_probe=True``，真正探测发生在 worker / 扫描线程
    （见 :func:`resolve_proxy_text`）。
    """
    text = str(raw or "").strip()
    if not text:
        return ProxyDecision(text="", needs_probe=False, reason="empty")
    try:
        endpoint = parse_proxy(text)
    except Exception:  # noqa: BLE001 - 解析器出问题也不许打断提交
        endpoint = None
    if endpoint is None:
        # 可观测性：格式判死也要留一条 WARNING（原先由探测失败那条日志承担，
        # 现在不探了，不能因此把"代理配错了"变成静默）
        _LOGGER.warning(
            "代理串格式无法识别（%s），已原样交给下载器；请检查「设置 → 代理」",
            _masked(text),
        )
        return ProxyDecision(text=text, needs_probe=False, reason="format")
    return ProxyDecision(text=text, needs_probe=True, reason="pending")


def resolve_proxy_text(
    raw: str,
    *,
    timeout: float = DEFAULT_ROUTE_TIMEOUT_S,
    probe: Callable[..., ProxyProbeResult] | None = None,
) -> str:
    """返回本次真正要交给下载器的代理串；``""`` 表示直连。

    Args:
        raw: 用户配置的代理串（``http://h:p`` / ``socks5://h:p`` / ``h:p``）。
        timeout: 单次探测超时（秒）。
        probe: 注入点，默认 :func:`validate_proxy`（测试可给假探测）。

    Returns:
        - 空/纯空白 → ``""``（**不探测**）；
        - 探测通过 → ``effective_proxy``（SOCKS5 不通时是同端口 HTTP 串）；
        - 探测失败/异常 → **原始串**（并在 WARNING 里说明原因）。
    """
    text = str(raw or "").strip()
    if not text:
        # ★ 无代理：零探测、零日志、零 token。1.5.2 的行为原样保留。
        return ""

    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(text)
    if cached is not None and cached[0] > now:
        return cached[1]

    resolver = probe or validate_proxy
    try:
        result = resolver(text, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 探测异常绝不打断下载
        _LOGGER.warning(
            "代理探测异常（%s: %s），继续用原始代理串 %s 尝试",
            type(exc).__name__,
            exc,
            _masked(text),
        )
        effective = text
    else:
        if result.ok:
            effective = result.effective_proxy or text
            if result.downgraded:
                _LOGGER.info(
                    "代理已降级：%s → %s（%s）", _masked(text), _masked(effective), result.message
                )
        else:
            effective = text
            _LOGGER.warning(
                "代理探测未通过（%s：%s），继续用原始代理串 %s 尝试；"
                "若下载仍失败请检查「设置 → 代理」",
                result.stage_label,
                result.message,
                _masked(text),
            )

    with _cache_lock:
        _cache[text] = (now + CACHE_TTL_S, effective)
    return effective
