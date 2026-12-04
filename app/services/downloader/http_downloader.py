"""直链 HTTP 下载（纯 requests，零 Qt、零 yt-dlp）。

职责
----
只做一件事：把一个**已经拿到手**的 HTTP(S) 媒体直链，流式写到 ``output_dir``
下的文件；过程中回报进度、可被协作式取消，并且保证失败/取消时不留下"看着像
下完了、其实是半截"的文件。

对外只有一个入口 :func:`download_direct`，返回 :class:`DirectResult`，
**不向调用方抛异常**——所有失败都归一成可读的 ``error`` 文案。

为什么不走 yt-dlp
-----------------
抖音这类平台真正的媒体地址由上层（页面解析 / 适配器）提取，且**地址自带签名**：
实测 ``https://v26-web-prime.douyinvod.com/...`` 不带 cookie、不带 UA 也能拿到
``206`` + ``Content-Type: video/mp4`` + 标准 MP4 头（``\\x00\\x00\\x00 ftypisom``），
30,771,712 字节全程 26.5s。地址既然已经可直接取用，再塞给 yt-dlp 的通用提取器
只是多一层猜测（重新解析页面、重新匹配格式、多一轮风控），更慢、更容易失败，
还要背一个外部可执行文件。所以这里只保留「HTTP → 文件」这条最短路：
零 Qt（可在任意线程 / 子进程里跑）、零 yt-dlp。

落盘策略
--------
1. 先写 ``<最终名>.part``，成功后 ``os.replace`` 改成最终名（同盘原子改名）；
2. 中途失败 / 取消 / 0 字节 → 删掉 ``.part``，目录里不留半成品；
3. 目标文件已存在时**避让**成 ``name (1).ext``、``name (2).ext``……，绝不覆盖。
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

import requests

from app.services.downloader.models import UnsafeOutputDirectory, assert_safe_output_dir

#: Windows 文件名里不允许出现的字符（含路径分隔符）
_ILLEGAL_NAME_CHARS = '\\/:*?"<>|'
#: 文件名长度上限（含扩展名），给长路径留余量
_MAX_NAME_LENGTH = 120
#: 读错误响应体做提示时最多读这么多字节
_ERROR_BODY_BYTES = 4096

#: Content-Type → 扩展名（精确匹配优先）
_EXTENSION_BY_MIME: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/x-flv": ".flv",
    "video/mp2t": ".ts",
    "video/x-msvideo": ".avi",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/svg+xml": ".svg",
}

#: ``image/*`` 子类型里的历史别名
_IMAGE_SUBTYPE_ALIASES: dict[str, str] = {"jpeg": "jpg", "x-icon": "ico", "vnd.microsoft.icon": "ico"}

#: Content-Range 里的 ``bytes <start>-<end>/<total>``（total 可能是 ``*``）
_CONTENT_RANGE_TOTAL = re.compile(r"/\s*(\d+)\s*$")


@dataclass
class DirectResult:
    """一次直链下载的结果。"""

    ok: bool
    final_path: str = ""
    bytes_written: int = 0
    error: str = ""


def download_direct(
    url: str,
    output_dir: Path,
    *,
    filename_hint: str = "",
    proxy: str = "",
    referer: str = "",
    user_agent: str = "",
    on_progress: Callable[[float, int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    timeout: float = 60.0,
    chunk_size: int = 256 * 1024,
) -> DirectResult:
    """把 url 流式下载到 output_dir，返回落地路径。

    on_progress(percent, downloaded_bytes, total_bytes)：total 未知时传 0，percent 传 0.0
    should_stop()：返回 True 时中止下载并删除半成品，DirectResult.ok=False, error="已取消"

    所有失败都以 ``ok=False`` + 中文 ``error`` 返回，**不抛异常**。
    """
    part_path: Path | None = None
    written_so_far = 0
    try:
        out_dir = _prepare_output_dir(output_dir)

        response = requests.get(
            url,
            headers=_build_headers(user_agent=user_agent, referer=referer),
            proxies=_build_proxies(proxy),
            timeout=(timeout, timeout),  # 连接和读取都用同一个超时，避免 0 字节连接卡死
            stream=True,
        )
        with response:
            status = int(getattr(response, "status_code", 0) or 0)
            if status >= 400:
                return DirectResult(
                    ok=False,
                    error=f"HTTP {status}：{_error_body_snippet(response)}",
                )

            total = _total_bytes(response.headers)
            name = _resolve_filename(url, response.headers, filename_hint)
            final_path = _unique_path(out_dir, name)
            part_path = final_path.with_name(final_path.name + ".part")

            cancelled = False
            with open(part_path, "wb") as handle:
                for chunk in response.iter_content(chunk_size=max(1, int(chunk_size))):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    written_so_far += len(chunk)
                    if on_progress is not None:
                        on_progress(_percent(written_so_far, total), written_so_far, total)
                    # 每写完一个 chunk 才检查取消：保证已收到的数据先落盘再判断
                    if should_stop is not None and should_stop():
                        cancelled = True
                        break

            if cancelled:
                _discard(part_path)
                return DirectResult(ok=False, bytes_written=written_so_far, error="已取消")
            if written_so_far == 0:
                _discard(part_path)
                return DirectResult(ok=False, error="下载内容为空")

            # ★ 完整性校验（不能省）：服务端只回一个切片（抖音首个响应就是
            #   ``Content-Range: bytes 0-2047/30771712``）或网络中途断流时，
            #   written 会小于 total。残缺文件一旦 os.replace 成最终名，
            #   上层只看 ok=True 就会拿到一个放不出来的视频。
            if total > 0 and written_so_far < total:
                _discard(part_path)
                return DirectResult(
                    ok=False,
                    bytes_written=written_so_far,
                    error=f"下载不完整：{written_so_far}/{total} 字节",
                )

            os.replace(part_path, final_path)
            part_path = None  # 已经改名成最终文件，别再删
            return DirectResult(
                ok=True, final_path=str(final_path), bytes_written=written_so_far
            )
    except UnsafeOutputDirectory as exc:
        # 系统受保护目录：直接把它的中文说明透给调用方
        return DirectResult(ok=False, error=str(exc))
    except requests.RequestException as exc:
        _discard(part_path)
        return DirectResult(ok=False, bytes_written=written_so_far, error=f"网络错误：{exc}")
    except OSError as exc:
        _discard(part_path)
        return DirectResult(ok=False, bytes_written=written_so_far, error=f"写入失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 兜底：任何异常都不许抛给调用方
        _discard(part_path)
        return DirectResult(
            ok=False,
            bytes_written=written_so_far,
            error=f"下载异常：{type(exc).__name__}: {exc}",
        )


# ---------------------------------------------------------------------------
# 目录与请求参数
# ---------------------------------------------------------------------------
def _prepare_output_dir(output_dir: Path | str) -> Path:
    """校验目录安全（拒绝系统目录）并确保存在。"""
    safe_dir = assert_safe_output_dir(output_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    return safe_dir


def _build_headers(*, user_agent: str, referer: str) -> dict[str, str]:
    """按需拼请求头；两个都是空就不加，交给 requests 的默认值。"""
    headers: dict[str, str] = {"Accept": "*/*"}
    agent = (user_agent or "").strip()
    if agent:
        headers["User-Agent"] = agent
    source = (referer or "").strip()
    if source:
        headers["Referer"] = source
    return headers


def _build_proxies(proxy: str) -> dict[str, str | None]:
    """有代理就全用它；没有则**显式**给 None，避免环境变量里的代理干扰。"""
    value = (proxy or "").strip()
    if value:
        return {"http": value, "https": value}
    return {"http": None, "https": None}


# ---------------------------------------------------------------------------
# 响应头解析
# ---------------------------------------------------------------------------
def _header(headers: object, name: str) -> str:
    """大小写不敏感地取一个响应头。"""
    if headers is None:
        return ""
    try:
        value = headers.get(name)  # type: ignore[union-attr]
    except (AttributeError, TypeError):
        value = None
    if value:
        return str(value)
    try:
        items = headers.items()  # type: ignore[union-attr]
    except (AttributeError, TypeError):
        return ""
    for key, candidate in items:
        if str(key).casefold() == name.casefold():
            return str(candidate)
    return ""


def _total_bytes(headers: object) -> int:
    """从 Content-Range 的 total 优先取总长度，退化到 Content-Length；未知返回 0。"""
    content_range = _header(headers, "Content-Range")
    if content_range:
        match = _CONTENT_RANGE_TOTAL.search(content_range)
        if match:
            return int(match.group(1))
    content_length = _header(headers, "Content-Length")
    try:
        return max(0, int(str(content_length).strip()))
    except (TypeError, ValueError):
        return 0


def _error_body_snippet(response: requests.Response) -> str:
    """读一小段错误响应体做提示（最多 120 字），读不到就返回空串。"""
    collected: list[bytes] = []
    size = 0
    with contextlib.suppress(Exception):
        for chunk in response.iter_content(chunk_size=1024):
            if not chunk:
                continue
            collected.append(chunk)
            size += len(chunk)
            if size >= _ERROR_BODY_BYTES:
                break
    text = b"".join(collected).decode("utf-8", errors="replace").strip()
    return text[:120]


def _percent(written: int, total: int) -> float:
    """百分比；total 未知（0）时按约定返回 0.0。"""
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, written * 100.0 / total))


# ---------------------------------------------------------------------------
# 文件名推断
# ---------------------------------------------------------------------------
def _resolve_filename(url: str, headers: object, filename_hint: str) -> str:
    """按 hint → Content-Disposition → URL 末段 → 时间戳 的优先级决定文件名。"""
    extension = _extension_for(_header(headers, "Content-Type"))
    candidates = (
        filename_hint,
        _filename_from_disposition(_header(headers, "Content-Disposition")),
        _filename_from_url(url),
    )
    for candidate in candidates:
        name = _clean_name(candidate)
        if not name:
            continue
        if not Path(name).suffix:
            name += extension
        return _truncate_name(name)
    return f"download_{time.strftime('%Y%m%d_%H%M%S')}{extension}"


def _clean_name(name: str) -> str:
    """清洗非法字符：``\\/:*?"<>|`` 与控制字符一律换成 ``_``，去掉首尾空白/点。"""
    text = (name or "").strip()
    if not text:
        return ""
    cleaned = "".join(
        "_" if (ch in _ILLEGAL_NAME_CHARS or ord(ch) < 32) else ch for ch in text
    )
    # Windows 不允许文件名以点或空格结尾
    return cleaned.strip().strip(".").strip()


def _truncate_name(name: str, limit: int = _MAX_NAME_LENGTH) -> str:
    """截断到 limit 个字符，尽量保住扩展名。"""
    if len(name) <= limit:
        return name
    suffix = Path(name).suffix
    if suffix and len(suffix) < limit:
        return name[: limit - len(suffix)] + suffix
    return name[:limit]


def _filename_from_disposition(value: str) -> str:
    """解析 Content-Disposition 的 ``filename=`` / ``filename*=``。"""
    if not value:
        return ""
    match = re.search(r"filename\*\s*=\s*([^;]+)", value, re.I)
    if match:
        raw = match.group(1).strip().strip('"').strip("'")
        if "''" in raw:  # RFC 5987：UTF-8''<percent-encoded>
            raw = raw.split("''", 1)[1]
        return _strip_any_path(unquote(raw))
    match = re.search(r'filename\s*=\s*"([^"]*)"', value, re.I)
    if match:
        return _strip_any_path(match.group(1))
    match = re.search(r"filename\s*=\s*([^;]+)", value, re.I)
    if match:
        return _strip_any_path(match.group(1).strip().strip('"'))
    return ""


def _strip_any_path(value: str) -> str:
    """有的站点在 filename 里塞完整路径（老 IE 风格），只留最后一段。"""
    text = (value or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rsplit("/", 1)[-1]


def _filename_from_url(url: str) -> str:
    """URL path 的最后一段（query / fragment 已由 urlsplit 去掉）。"""
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return ""
    segment = path.rstrip("/").rsplit("/", 1)[-1]
    return unquote(segment)


def _extension_for(content_type: str) -> str:
    """Content-Type → 扩展名；推不出就 ``.bin``。"""
    mime = (content_type or "").split(";", 1)[0].strip().casefold()
    if not mime:
        return ".bin"
    if mime in _EXTENSION_BY_MIME:
        return _EXTENSION_BY_MIME[mime]
    if mime.startswith("image/"):
        subtype = mime.split("/", 1)[1].split("+")[0].strip()
        subtype = _IMAGE_SUBTYPE_ALIASES.get(subtype, subtype)
        subtype = re.sub(r"[^a-z0-9]", "", subtype)
        if subtype:
            return f".{subtype}"
    return ".bin"


def _unique_path(out_dir: Path, name: str) -> Path:
    """同名避让：``name.ext`` 被占用就退到 ``name (1).ext``、``name (2).ext``……"""
    candidate = out_dir / name
    if not candidate.exists():
        return candidate
    suffix = candidate.suffix
    stem = candidate.name[: len(candidate.name) - len(suffix)] if suffix else candidate.name
    counter = 1
    while True:
        candidate = out_dir / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _discard(path: Path | None) -> None:
    """删半成品；删不掉也不算致命错误（不影响返回值语义）。"""
    if path is None:
        return
    with contextlib.suppress(OSError):
        path.unlink()
