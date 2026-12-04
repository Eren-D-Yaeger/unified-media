"""YouTube 高码率格式的外部组件检测（Deno / PO Token 插件）+ 降级提示。

**范围（刻意划小）**：只做"检测 + 提示"，不做 PO Token 集成。
完整集成需要跑一个 node 服务（bgutil provider）或者给 yt-dlp 打补丁，
那会把"一个 Python 桌面程序"变成"还要装 node + 起守护进程"——收益不足以抵消
部署成本，也会让打包版多一个失败面。所以这里只回答两个问题：

1. 这台机器上有没有 ``deno``？有没有 ``bgutil-ytdlp-pot-provider``？
2. 下载失败（尤其"格式不可用"类）时，错误信息里该不该补一句可操作的提示？

上游出处：``batch_downloader.py:1718-1733``（PO Token 插件）、``:143-164``、
``:1745-1747``（Deno）。

三条硬约束
----------
- **不联网**：只用 ``shutil.which`` 与 ``importlib.util.find_spec``，两者都不发网络
  请求、不起子进程、不 import 目标模块（``find_spec`` 只查元数据）。
- **不阻塞**：全部是本地路径/元数据查找（微秒级）；结果按进程缓存，启动时查一次。
- **不改下载主流程的默认参数**：不注入 ``--js-runtimes``、不追加任何 yt-dlp 参数。
  组件齐不齐，下载命令**逐字相同**——这一条由测试钉住。
"""

from __future__ import annotations

import importlib.util
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "DEGRADATION_MARKERS",
    "DENO_NAME",
    "FORMAT_UNAVAILABLE_MARKERS",
    "POT_PLUGIN_CANDIDATES",
    "ToolchainStatus",
    "augment_youtube_error",
    "degradation_marker",
    "detect_toolchain",
    "explain_download_error",
    "find_deno",
    "find_pot_provider",
    "is_youtube_url",
    "looks_like_format_unavailable",
    "reset_toolchain_cache",
]

#: 随包 / PATH 上找的 Deno 可执行文件名
DENO_NAME: str = "deno.exe" if os.name == "nt" else "deno"

#: PO Token 插件的候选模块名（bgutil provider 有两种安装形态：独立包 / yt_dlp 插件命名空间）
POT_PLUGIN_CANDIDATES: tuple[str, ...] = (
    "bgutil_ytdlp_pot_provider",
    "yt_dlp_plugins.extractor.getpot_bgutil",
    "yt_dlp_plugins.extractor.getpot_bgutil_http",
)

#: 目录里出现这些片段即认为"有 pot 插件相关文件"（打包版手工放插件的情况）
POT_DIR_MARKERS: tuple[str, ...] = ("bgutil", "pot-provider", "pot_provider")

#: yt-dlp 报"拿不到你要的格式"时的英文特征（YouTube 无 PO Token 的典型输出）
FORMAT_UNAVAILABLE_MARKERS: tuple[str, ...] = (
    "requested format is not available",
    "requested format not available",
    "no video formats found",
    "only images are available",
    "some formats may be missing",
    "nsig extraction failed",
    "signature solving failed",
    "failed to extract any player response",
    "unable to extract yt initial data",
)

#: 能证明"确实降级了"的 yt-dlp 输出特征。
#: 这是**字符串匹配**，不是语义判断：yt-dlp 的措辞会随版本变，所以
#: :func:`degradation_marker` 只用于"落一条 WARNING 说明观察到降级"，不作为
#: "格式一定缺了多少"的结论。
DEGRADATION_MARKERS: tuple[str, ...] = (
    "some formats may be missing",
    "requested format is not available",
    "requested formats are incompatible",
    "only images are available",
    "no supported javascript runtime",
    "po token",
    "po_token",
    "nsig extraction failed",
)

#: 中文提示的两段尾巴。**用哪一段取决于观测**，不能一律说"已自动降级"：
#: 下载**失败**时根本没降级成功，说"已降级"是假话（比不说更糟）。
#: 措辞不写"当前未安装"——deno 常在、只有 PO Token 插件缺（本机实测就是这样），
#: 具体缺什么由括号里的 ``missing()`` 说，避免文案与事实打架。
_HINT_BASE = "YouTube 高码率格式需要 Deno/PO Token 组件，当前环境不完整"
_HINT_DEGRADED = "；本次已自动降级到可用格式（画质/音质可能低于源）"
_HINT_NOT_DEGRADED = "；安装后可拿到更高码率格式，或在「设置」里改用兼容画质重试"

_YOUTUBE_HOSTS: frozenset[str] = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
        "youtu.be",
    }
)


@dataclass(frozen=True)
class ToolchainStatus:
    """一次检测的结果。空串 = 没找到。"""

    deno: str = ""
    pot_provider: str = ""
    #: 检测用的 bin 目录（诊断信息）
    bin_dir: str = ""

    @property
    def deno_ok(self) -> bool:
        return bool(self.deno)

    @property
    def pot_ok(self) -> bool:
        return bool(self.pot_provider)

    @property
    def complete(self) -> bool:
        return self.deno_ok and self.pot_ok

    def missing(self) -> tuple[str, ...]:
        missing: list[str] = []
        if not self.deno_ok:
            missing.append("deno")
        if not self.pot_ok:
            missing.append("bgutil-ytdlp-pot-provider")
        return tuple(missing)

    def hint(self, *, degraded: bool = False) -> str:
        """缺失时的中文提示；组件齐全时返回**空串**（不许对完整环境多嘴）。

        Args:
            degraded: 是否**已确认**降级发生（由 :func:`degradation_marker` 在
                yt-dlp 输出里找到特征）。默认 False —— 即"没观察到降级"，那就
                不能说"已降级"。
        """
        if self.complete:
            return ""
        missing = "、".join(self.missing())
        tail = _HINT_DEGRADED if degraded else _HINT_NOT_DEGRADED
        return f"{_HINT_BASE}（缺少：{missing}）{tail}"


def _default_bin_dir() -> str:
    try:
        from app.bootstrap import resources

        return str(resources.bin_dir())
    except Exception:  # noqa: BLE001 - 资源层不可用不该让检测崩
        return ""


def find_deno(bin_dir: str = "", *, which: Callable[[str], str | None] | None = None) -> str:
    """找 ``deno``：先看随包 ``bin\\``，再看 PATH。返回路径或空串。

    ``which`` 可注入（测试用假 PATH，避免依赖跑测试的机器装没装 deno）。
    ``shutil.which`` 只查 PATH 环境变量与文件可执行位，**不发网络请求、不起进程**。
    """
    directory = str(bin_dir or _default_bin_dir() or "")
    if directory:
        candidate = Path(directory) / DENO_NAME
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:  # pragma: no cover - 权限异常等价于找不到
            pass
    finder = which or shutil.which
    try:
        found = finder("deno")
    except Exception:  # noqa: BLE001 - 探测异常等价于没有
        return ""
    return str(found or "")


def find_pot_provider(
    bin_dir: str = "",
    *,
    spec_finder: Callable[[str], Any] | None = None,
) -> str:
    """找 ``bgutil-ytdlp-pot-provider``：先看已安装模块元数据，再看 ``bin\\``。"""
    finder = spec_finder or importlib.util.find_spec
    for name in POT_PLUGIN_CANDIDATES:
        try:
            spec = finder(name)
        except Exception:  # noqa: BLE001 - 找不到会抛 ModuleNotFoundError
            spec = None
        if spec is not None:
            origin = str(getattr(spec, "origin", "") or "")
            return origin or name

    directory = str(bin_dir or _default_bin_dir() or "")
    if not directory:
        return ""
    try:
        base = Path(directory)
        if not base.is_dir():
            return ""
        for child in base.iterdir():
            lowered = child.name.casefold()
            if any(marker in lowered for marker in POT_DIR_MARKERS):
                return str(child)
    except OSError:  # pragma: no cover - 目录不可读等价于没有
        return ""
    return ""


#: 进程内缓存：启动时查一次就够（"检测不阻塞"的实现方式之一）
_CACHE: ToolchainStatus | None = None


def detect_toolchain(
    bin_dir: str = "",
    *,
    which: Callable[[str], str | None] | None = None,
    spec_finder: Callable[[str], Any] | None = None,
    refresh: bool = False,
) -> ToolchainStatus:
    """检测 Deno / PO Token 插件（结果缓存，``refresh=True`` 强制重查）。"""
    global _CACHE
    if _CACHE is not None and not refresh and not bin_dir and which is None and spec_finder is None:
        return _CACHE
    directory = str(bin_dir or _default_bin_dir() or "")
    status = ToolchainStatus(
        deno=find_deno(directory, which=which),
        pot_provider=find_pot_provider(directory, spec_finder=spec_finder),
        bin_dir=directory,
    )
    if not bin_dir and which is None and spec_finder is None:
        _CACHE = status
    return status


def reset_toolchain_cache() -> None:
    """清缓存（测试用；也供"用户刚装了 deno"后手动刷新）。"""
    global _CACHE
    _CACHE = None


# ---------------------------------------------------------------------------
# 判定：这条错误该不该补提示
# ---------------------------------------------------------------------------
def is_youtube_url(url: str) -> bool:
    """是不是 YouTube 的链接（只按 host 判断，不解析路径）。"""
    text = str(url or "").strip()
    if not text:
        return False
    if "//" not in text:
        text = "https://" + text
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(text).hostname or "").casefold()
    except ValueError:
        return False
    if not host:
        return False
    if host in _YOUTUBE_HOSTS:
        return True
    return host.endswith(".youtube.com") or host.endswith(".youtu.be")


def _haystack(text: str) -> str:
    return str(text or "").casefold()


def looks_like_format_unavailable(error: str) -> bool:
    """错误文本是不是"拿不到格式"这一类（YouTube 缺组件的典型症状）。"""
    lowered = _haystack(error)
    return any(marker in lowered for marker in FORMAT_UNAVAILABLE_MARKERS)


def degradation_marker(lines: Iterable[str]) -> str:
    """在 yt-dlp 输出行里找"降级特征"；命中返回**原始行片段**，否则空串。

    返回值刻意是命中的行而不是 bool：日志里能直接看到 yt-dlp 说了什么，
    下次有人问"凭什么说降级了"时有据可查。
    """
    for raw in lines or ():
        line = str(raw or "")
        lowered = line.casefold()
        for marker in DEGRADATION_MARKERS:
            if marker in lowered:
                return line.strip()[:200]
    return ""


def augment_youtube_error(
    error: str,
    *,
    url: str = "",
    status: ToolchainStatus | None = None,
    degraded: bool = False,
) -> str:
    """给"格式不可用"类错误补一句可操作提示。

    只在这三个条件同时成立时才补：
    1. 目标确实是 YouTube（避免给 B 站/其它站点的同款报错乱扣帽子）；
    2. 错误属于"拿不到格式"一类；
    3. 组件确实缺失（``status.hint()`` 非空）。

    其余情况**原样返回**——"不缺失时不多嘴"是硬要求。

    Args:
        degraded: 是否已从 yt-dlp 输出里**确认**降级发生，决定提示说"已降级"
            还是"装上再试"。
    """
    text = str(error or "")
    if not text:
        return text
    if status is None:
        status = detect_toolchain()
    if status.complete:
        return text
    hint = status.hint(degraded=degraded)
    if not hint:
        return text
    if not is_youtube_url(url):
        return text
    if not looks_like_format_unavailable(text):
        return text
    if hint in text:  # 幂等：同一条错误被加工两次不重复追加
        return text
    return f"{text}\n提示：{hint}"


def explain_download_error(
    error: str,
    *,
    url: str = "",
    lines: Sequence[str] | None = None,
    status: ToolchainStatus | None = None,
) -> str:
    """下载失败错误的统一出口：补 YouTube 组件提示，其余原样返回。

    ``lines`` 用来判断"降级是否真的发生了"（命中 :data:`DEGRADATION_MARKERS`）。
    """
    marker = degradation_marker(lines or ())
    return augment_youtube_error(error, url=url, status=status, degraded=bool(marker))
