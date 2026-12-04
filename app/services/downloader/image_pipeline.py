"""图片下载管线（纯 Python，零 Qt 依赖）。

三步走，每一步都可单独调用（也方便单测）：

1. :func:`resolve` —— URL → 候选图片 URL 列表
   - 直链图片：直接返回它自己（不发请求）；
   - HTML 页面：抓页面 → :func:`extract_image_urls` 抽 ``og:image`` /
     ``img[src]`` / ``srcset`` / 懒加载属性（``data-src`` / ``data-original`` 等），
     相对路径用 :func:`urllib.parse.urljoin` 补全，同一张图的多尺寸候选按
     :func:`candidate_score` 择优（画质择优 = 旧项目 ``_candidate_score`` 的移植）。
2. :func:`download_one` —— 单张：流式下载 + ``Content-Length`` 校验 +
   PIL ``verify()`` + 尺寸过滤 + 去重（同 URL / 同内容 hash）。
3. :func:`run_batch` —— 批量：``ThreadPoolExecutor`` 并发、每链接子目录、
   单张失败不中断、进度回调。

硬约束：
- **零 Qt**（`app/services/**` 有 AST 护栏）；
- 不新增第三方依赖：只用已安装的 ``requests`` / ``beautifulsoup4`` / ``Pillow``；
- 单张失败必须只影响那一张（异常在 :func:`download_one` 内部收敛成 ``ImageResult``）。
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image, UnidentifiedImageError

from app.services.downloader.image_history import ImageHistory
from app.services.downloader.image_models import (
    IMAGE_EXTENSIONS,
    IMAGE_SUFFIXES,
    ImageBatchResult,
    ImageErrorCode,
    ImageOptions,
    ImagePipelineError,
    ImageProgress,
    ImageResult,
    ImageTask,
)

#: 懒加载图片的常见属性（站点五花八门，全试一遍最省事）
LAZY_ATTRIBUTES: tuple[str, ...] = (
    "data-src",
    "data-original",
    "data-lazy-src",
    "data-actualsrc",
    "data-echo",
    "data-url",
    "data-image",
    "data-original-src",
)

#: 页面级封面图（通常就是最大最完整的那张）
META_IMAGE_PROPERTIES: frozenset[str] = frozenset(
    {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}
)

#: 不能当图片 URL 用的 scheme
_UNUSABLE_SCHEMES: frozenset[str] = frozenset(
    {"data", "javascript", "about", "blob", "mailto", "tel", "file"}
)

#: 从 URL 里读尺寸参数（旧项目 `_candidate_dimensions_from_url` 的同一正则）
_SIZE_IN_URL = re.compile(r"(?:[?&](?:w|width)=|[spx_])(\d{2,5})[xX_](\d{2,5})")

#: Windows 非法文件名字符
_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)

MAX_FOLDER_NAME_LENGTH: int = 60
MAX_STEM_LENGTH: int = 80

#: PIL 格式名 → 扩展名
_PIL_EXTENSION: dict[str, str] = {
    "JPEG": "jpg",
    "MPO": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
    "BMP": "bmp",
    "AVIF": "avif",
}


# ---------------------------------------------------------------------------
# 纯函数：URL 判断 / srcset 解析 / 画质打分 / HTML 抽图
# ---------------------------------------------------------------------------
def is_direct_image_url(url: str) -> bool:
    """URL 的路径后缀是不是图片扩展名（直链判定，不联网）。"""
    try:
        path = urlparse(str(url)).path
    except ValueError:
        return False
    return Path(path).suffix.casefold() in IMAGE_SUFFIXES


def extension_for_url(url: str) -> str:
    """从 URL 推断扩展名；推不出就返回空串（交给下载后的 PIL 判定）。"""
    try:
        suffix = Path(urlparse(str(url)).path).suffix.casefold().lstrip(".")
    except ValueError:
        return ""
    if suffix == "jpeg":
        return "jpg"
    return suffix if suffix in IMAGE_EXTENSIONS else ""


def is_usable_image_url(url: str) -> bool:
    """过滤 ``data:`` / ``javascript:`` / 空串等不能下载的 URL。"""
    text = (url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    if parsed.scheme.casefold() in _UNUSABLE_SCHEMES:
        return False
    return parsed.scheme.casefold() in {"http", "https"}


def parse_srcset(value: str) -> list[tuple[str, int]]:
    """解析 ``srcset`` → ``[(url, 宽度描述符)]``（纯函数）。

    支持 ``1000w``（宽度描述符）与 ``2x``（像素密度描述符，按 1000×倍数
    折算成可比较的宽度权重，仅用于排序，不代表真实像素）。
    """
    out: list[tuple[str, int]] = []
    for part in str(value or "").split(","):
        chunk = part.strip()
        if not chunk:
            continue
        bits = chunk.split()
        url = bits[0]
        width = 0
        if len(bits) > 1:
            descriptor = bits[1].strip()
            match = re.fullmatch(r"(\d+)[wW]", descriptor)
            if match:
                width = int(match.group(1))
            else:
                density = re.fullmatch(r"(\d+(?:\.\d+)?)[xX]", descriptor)
                if density:
                    width = int(float(density.group(1)) * 1000)
        out.append((url, width))
    return out


def dimensions_from_url(url: str) -> tuple[int, int]:
    """从 URL 的尺寸参数推断宽高（``?w=800&h=600``、``/s1080x1440/`` 等）。

    推不出返回 ``(0, 0)``——绝不猜测。
    """
    decoded = unquote(str(url or ""))
    sizes = [(int(first), int(second)) for first, second in _SIZE_IN_URL.findall(decoded)]
    return max(sizes, key=lambda size: size[0] * size[1], default=(0, 0))


def candidate_score(url: str, width: int = 0, height: int = 0, quality: str = "") -> tuple[int, int, int]:
    """候选图片排序键：官方 original > default > 预览 > 其他；同级按像素，最后按 URL 长度。

    移植自旧项目 ``_candidate_score``：裁剪缩略图与完整原图不属同一 rendition，
    因此"官方画质标记"排在像素数之前，避免完整原图被正方形裁剪缩略图压下去。

    只有宽度描述符时（``srcset`` 的 ``1000w``）用 ``width²`` 作为**可比较的排序权重**
    ——它不代表真实像素面积，只保证 900w 排在 100w 前面。
    """
    if width > 0 and height > 0:
        area = width * height
    elif width > 0:
        area = width * width
    else:
        url_width, url_height = dimensions_from_url(url)
        area = url_width * url_height
    quality_rank = (
        3 if quality == "original" else 2 if quality == "default" else 1 if quality == "preview" else 0
    )
    return quality_rank, area, len(url)


def _best_in_group(group: Sequence[tuple[str, int]]) -> tuple[str, int]:
    """同一张图的多个候选里挑最清晰的一个（纯函数）。"""
    return max(group, key=lambda item: candidate_score(item[0], item[1], 0, ""))


def extract_image_urls(html: str, base_url: str) -> list[str]:
    """从 HTML 抽出候选图片 URL（纯函数，不联网 → 单测主战场）。

    抽取顺序与优先级：
    1. ``<meta property="og:image">`` 等页面封面图（最完整的那张）；
    2. 每个 ``<img>`` 的一组候选（``src`` + 懒加载属性 + ``srcset``/``data-srcset``），
       组内按 :func:`candidate_score` 择优；
    3. ``<a href="*.jpg">`` 裸图集链接（图集页常见）；
    4. 相对路径统一 :func:`urljoin` 补全，``data:``/``javascript:`` 直接丢弃；
    5. 结果按出现顺序去重。
    """
    soup = BeautifulSoup(str(html or ""), "html.parser")
    ordered: list[str] = []

    def push(url: str) -> None:
        text = (url or "").strip()
        if not text or not is_usable_image_url(text):
            return
        if text not in ordered:
            ordered.append(text)

    # 1) 页面封面图
    for meta in soup.find_all("meta"):
        prop = str(meta.get("property") or meta.get("name") or "").strip().casefold()
        if prop in META_IMAGE_PROPERTIES:
            content = str(meta.get("content") or "").strip()
            if content:
                push(urljoin(base_url, content))

    # 2) <img> 元素（组内择优）
    for image in soup.find_all("img"):
        group: list[tuple[str, int]] = []
        for attribute in ("src",) + LAZY_ATTRIBUTES:
            raw = image.get(attribute)
            if isinstance(raw, str) and raw.strip():
                group.append((urljoin(base_url, raw.strip()), 0))
        for attribute in ("srcset", "data-srcset"):
            raw = image.get(attribute)
            if isinstance(raw, str) and raw.strip():
                for candidate, width in parse_srcset(raw):
                    group.append((urljoin(base_url, candidate), width))
        if not group:
            # 懒加载站点常见：<a href="大图"><img src="占位图"></a>
            parent = image.find_parent("a")
            href = parent.get("href") if parent is not None else None
            if isinstance(href, str) and is_direct_image_url(href.strip()):
                group.append((urljoin(base_url, href.strip()), 0))
        if group:
            push(_best_in_group(group)[0])

    # 3) 裸图集链接
    for anchor in soup.find_all("a"):
        href = anchor.get("href")
        if isinstance(href, str) and is_direct_image_url(href.strip()):
            push(urljoin(base_url, href.strip()))

    return ordered


# ---------------------------------------------------------------------------
# 文件名 / 目录命名（移植旧项目 sanitize_folder_name / unique_*_path）
# ---------------------------------------------------------------------------
def safe_title(value: str, *, limit: int = MAX_STEM_LENGTH) -> str:
    """把标题变成合法文件名主干（空结果返回"图片"）。"""
    cleaned = _INVALID_FILENAME.sub("_", re.sub(r"\s+", " ", str(value or ""))).strip(" .")
    return cleaned[:limit] or "图片"


def sanitize_folder_name(value: str) -> str:
    """Windows 合法化文件夹名；非法或空结果返回空字符串。"""
    cleaned = _INVALID_FILENAME.sub("_", re.sub(r"\s+", " ", str(value or ""))).strip(" .")
    if not cleaned:
        return ""
    if cleaned.casefold() in WINDOWS_RESERVED_NAMES:
        cleaned += "_"
    return cleaned[:MAX_FOLDER_NAME_LENGTH]


def unique_path(path: Path) -> Path:
    """同名文件已存在时加 ``(2) (3)`` 后缀，绝不覆盖。"""
    if not path.exists():
        return path
    stem, suffix, counter = path.stem, path.suffix, 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{stem} ({counter}){suffix}")
        counter += 1
    return candidate


def is_within(path: Path, root: Path) -> bool:
    """``path`` 是否位于 ``root`` 目录内（大小写不敏感，Windows 友好）。"""
    try:
        target = Path(os.path.abspath(str(path)))
        base = Path(os.path.abspath(str(root)))
        return os.path.normcase(str(target)).startswith(os.path.normcase(str(base)) + os.sep)
    except (OSError, ValueError):
        return False


def _sha256_of(path: Path) -> str:
    """算文件 sha256（历史复制路径登记内容去重用）。"""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(256 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def copy_from_history(source: Path, destination: Path) -> Path | None:
    """把历史命中的旧文件**复制**到本次输出目录（不重复耗流量）。

    复制后仍要做一次 PIL 校验：旧文件可能已损坏。
    返回最终路径；任何一步失败返回 ``None``（调用方退回真实下载）。
    """
    if not source.is_file():
        return None
    target = unique_path(destination)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        _probe_image(target)  # 损坏的旧副本不要
    except (OSError, ImagePipelineError) as exc:
        _LOGGER.warning("从历史复制图片失败（改为重新下载）：%s", exc)
        _discard(target)
        return None
    return target


def allocate_link_folder(base_dir: Path, title: str, index: int = 1) -> Path:
    """为单个链接分配子目录（只算路径，不建目录）。

    命名优先级：标题 → ``图片_<序号>``；同名目录已存在且非空则加 ``(2) (3)``。
    已存在但为空的目录直接复用（用户重复下载同一链接时不会堆一堆空目录）。
    """
    base = sanitize_folder_name(title)
    candidate = base_dir / base if base else None
    if candidate is None:
        candidate = base_dir / f"图片_{index:03d}"
    counter = 2
    while candidate.exists() and any(candidate.iterdir()):
        stem = (base or f"图片_{index:03d}")
        candidate = base_dir / f"{stem} ({counter})"
        counter += 1
    return candidate


# ---------------------------------------------------------------------------
# HTTP 基础设施
# ---------------------------------------------------------------------------
def new_session(options: ImageOptions) -> requests.Session:
    """建一个带默认 UA / 代理的 Session。"""
    session = requests.Session()
    session.headers.update({"User-Agent": options.user_agent, "Accept": "*/*"})
    if options.headers:
        session.headers.update(options.headers)
    if options.proxy:
        session.proxies.update({"http": options.proxy, "https": options.proxy})
    return session


def _header(headers: Any, name: str) -> str:
    """大小写不敏感地取一个响应头。"""
    try:
        for key, value in (headers or {}).items():
            if str(key).casefold() == name.casefold():
                return str(value)
    except (AttributeError, TypeError):
        return ""
    return ""


def _response_text(response: Any) -> str:
    """按 charset → utf-8 → gb18030 依次解码页面（中文站点必备）。"""
    content = getattr(response, "content", None)
    if not isinstance(content, (bytes, bytearray)):
        text = getattr(response, "text", "")
        return text if isinstance(text, str) else ""
    charset = ""
    match = re.search(r"charset=([\w\-]+)", _header(getattr(response, "headers", {}), "content-type"), re.I)
    if match:
        charset = match.group(1)
    for candidate in (charset, "utf-8", "gb18030"):
        if not candidate:
            continue
        try:
            return bytes(content).decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
    return bytes(content).decode("utf-8", errors="replace")


def classify_http_error(status: int, body: str = "") -> ImagePipelineError:
    """HTTP 状态码 → 可判定错误码（旧项目 `classify_extractor_error` 的思路）。"""
    if status == 403:
        return ImagePipelineError(ImageErrorCode.FORBIDDEN, f"站点拒绝访问（HTTP 403）：{body[:120]}")
    if status == 429:
        return ImagePipelineError(ImageErrorCode.RATE_LIMITED, "请求过于频繁（HTTP 429）")
    if status in (401, 407):
        return ImagePipelineError(ImageErrorCode.AUTH_REQUIRED, f"需要登录或代理认证（HTTP {status}）")
    return ImagePipelineError(ImageErrorCode.HTTP, f"HTTP {status}：{body[:120]}")


# ---------------------------------------------------------------------------
# 1) resolve
# ---------------------------------------------------------------------------
def resolve(
    url: str,
    options: ImageOptions | None = None,
    session: Any | None = None,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> list[str]:
    """URL → 候选图片 URL 列表（按"最清晰优先"排序）。

    - 直链图片：不发请求，直接返回 ``[url]``；
    - 响应本身就是 ``image/*``（CDN 动态地址）：返回重定向后的最终 URL；
    - HTML：抽图后返回候选列表；抽不到抛
      :class:`ImagePipelineError` (``NO_IMAGE_FOUND``)。
    """
    options = (options or ImageOptions(output_dir=Path("."))).normalized()
    text = str(url or "").strip()
    if not text:
        raise ImagePipelineError(ImageErrorCode.NO_IMAGE_FOUND, "链接为空")
    if is_direct_image_url(text):
        return [text]
    if should_stop is not None and should_stop():
        raise ImagePipelineError(ImageErrorCode.CANCELLED, "已取消")

    own_session = session is None
    client = session if session is not None else new_session(options)
    try:
        try:
            response = client.get(
                text,
                timeout=options.timeout,
                allow_redirects=True,
                headers={"User-Agent": options.user_agent, **options.headers},
            )
        except requests.RequestException as exc:
            raise ImagePipelineError(ImageErrorCode.NETWORK, f"页面请求失败：{exc}") from exc
        try:
            status = int(getattr(response, "status_code", 0) or 0)
            if status and status >= 400:
                raise classify_http_error(status, _response_text(response))
            content_type = _header(getattr(response, "headers", {}), "content-type").casefold()
            final_url = str(getattr(response, "url", "") or text)
            if content_type.startswith("image/"):
                return [final_url]
            if content_type and not any(
                marker in content_type for marker in ("html", "xml", "text/plain")
            ):
                raise ImagePipelineError(
                    ImageErrorCode.PAGE_PARSE_ERROR,
                    f"页面响应不是 HTML：{content_type}",
                )
            candidates = extract_image_urls(_response_text(response), final_url)
            if not candidates:
                raise ImagePipelineError(
                    ImageErrorCode.NO_IMAGE_FOUND,
                    "页面里没有找到可下载的图片（可能由 JS 动态渲染，或需要登录）",
                )
            return candidates
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    finally:
        if own_session:
            close_session = getattr(client, "close", None)
            if callable(close_session):
                close_session()


# ---------------------------------------------------------------------------
# 2) download_one
# ---------------------------------------------------------------------------
_LOGGER = logging.getLogger("unifiedmedia.downloader.image")
_THREAD_LOCAL = threading.local()


def _client_for(options: ImageOptions, session: Any | None) -> Any:
    """取一个 HTTP 客户端：显式注入 > 线程本地 Session（复用连接池）。"""
    if session is not None:
        return session
    client = getattr(_THREAD_LOCAL, "session", None)
    if client is None:
        client = new_session(options)
        _THREAD_LOCAL.session = client
    return client


def _close_quietly(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _discard(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _safe_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _stream_to_file(
    url: str,
    dest: Path,
    options: ImageOptions,
    client: Any,
    should_stop: Callable[[], bool] | None,
) -> tuple[str, int, str]:
    """流式下载到 ``<dest>.part``，校验 Content-Length 后原子改名。

    Returns:
        ``(sha256, 字节数, content-type)``
    """
    temporary = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    received = 0
    response = None
    try:
        try:
            response = client.get(
                url,
                timeout=options.timeout,
                stream=True,
                allow_redirects=True,
                headers={"User-Agent": options.user_agent, **options.headers},
            )
        except requests.RequestException as exc:
            raise ImagePipelineError(ImageErrorCode.NETWORK, f"图片请求失败：{exc}") from exc

        status = int(getattr(response, "status_code", 0) or 0)
        if status and status >= 400:
            raise classify_http_error(status)
        content_type = _header(getattr(response, "headers", {}), "content-type").casefold()
        if content_type and not content_type.startswith("image/"):
            raise ImagePipelineError(
                ImageErrorCode.NOT_AN_IMAGE, f"响应不是图片：{content_type or '未知类型'}"
            )

        try:
            with open(temporary, "wb") as stream:
                for chunk in response.iter_content(128 * 1024):
                    if should_stop is not None and should_stop():
                        raise ImagePipelineError(ImageErrorCode.CANCELLED, "已取消")
                    if not chunk:
                        continue
                    stream.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise ImagePipelineError(ImageErrorCode.WRITE_FAILED, f"写入失败：{exc}") from exc

        # ★ Content-Length 校验：截断/半包必须判失败，不能"看起来下完了"
        expected = -1
        declared = _header(getattr(response, "headers", {}), "content-length")
        if declared:
            try:
                expected = int(declared)
            except (TypeError, ValueError):
                expected = -1
        if expected >= 0 and received != expected:
            raise ImagePipelineError(
                ImageErrorCode.CONTENT_LENGTH_MISMATCH,
                f"Content-Length 不符：声明 {expected} 字节，实际收到 {received} 字节",
            )
        if received <= 0:
            raise ImagePipelineError(ImageErrorCode.NOT_AN_IMAGE, "图片内容为空")

        try:
            os.replace(temporary, dest)
        except OSError as exc:
            raise ImagePipelineError(ImageErrorCode.WRITE_FAILED, f"落盘失败：{exc}") from exc
        return digest.hexdigest(), received, content_type
    finally:
        _close_quietly(response)
        _discard(temporary)


def _probe_image(path: Path) -> tuple[int, int, str]:
    """PIL 真解码校验 + 读真实尺寸；坏图/伪装成图片的 HTML 在这里挡住。"""
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            width, height = image.size
            image_format = str(image.format or "").upper()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise ImagePipelineError(ImageErrorCode.NOT_AN_IMAGE, f"不是有效图片：{exc}") from exc
    return int(width), int(height), image_format


def match_extension(path: Path, image_format: str) -> Path:
    """把文件后缀改成 PIL 识别出的真实格式（URL 无扩展名/CDN 动态地址必备）。"""
    wanted = _PIL_EXTENSION.get(str(image_format or "").upper(), "")
    if not wanted:
        return path
    current = path.suffix.casefold().lstrip(".")
    if current == wanted or (current == "jpeg" and wanted == "jpg"):
        return path
    target = unique_path(path.with_suffix(f".{wanted}"))
    try:
        os.replace(path, target)
    except OSError:
        return path
    return target


def download_one(
    url: str,
    dest: str | Path,
    options: ImageOptions | None = None,
    session: Any | None = None,
    *,
    history: ImageHistory | None = None,
    seen_hashes: dict[str, Path] | None = None,
    hash_lock: threading.Lock | None = None,
    source_url: str = "",
    should_stop: Callable[[], bool] | None = None,
) -> ImageResult:
    """下载单张图片。**永不抛异常**——失败一律收敛成 ``ok=False`` 的结果。

    顺序：同 URL 去重 → 流式下载（Content-Length 校验）→ PIL 校验 →
    最小尺寸过滤 → 同内容 hash 去重 → 登记历史。
    """
    options = (options or ImageOptions(output_dir=Path("."))).normalized()
    destination = Path(dest)
    output_root = Path(options.output_dir)
    source = source_url or str(url)
    started = time.time()

    # 1) 同 URL 去重：**只在"旧文件确实在本次输出目录内"时才跳过**
    #    否则直接返回旧路径会让 `--out` 被静默忽略（打包版验收暴露的真实缺陷）。
    if history is not None:
        existing = history.path_for(str(url))
        if existing is not None and is_within(existing, output_root):
            return ImageResult(
                url=str(url), ok=True, skipped=True, path=existing,
                bytes=_safe_size(existing), source_url=source,
                reason="history-same-dir", elapsed=time.time() - started,
            )
        if existing is not None:
            # 历史命中但不在本次目录 → 复制一份到本次目录（不重新耗流量）
            copied = copy_from_history(existing, destination)
            if copied is not None:
                digest = _sha256_of(copied)
                size = _safe_size(copied)
                with (hash_lock if hash_lock is not None else contextlib.nullcontext()):
                    history.record(str(url), copied, size, digest)
                _LOGGER.info(
                    "历史命中但目录不同，已复制到本次输出目录：%s -> %s", existing, copied
                )
                return ImageResult(
                    url=str(url), ok=True, skipped=False, path=copied,
                    bytes=size, sha256=digest, source_url=source,
                    reason="copied-from-history", elapsed=time.time() - started,
                )
            # 复制失败 → 继续走真实下载（下面会覆盖 destination）

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return ImageResult(
            url=str(url), ok=False, error=f"无法创建目录：{exc}",
            error_code=ImageErrorCode.WRITE_FAILED.value, source_url=source,
            elapsed=time.time() - started,
        )

    client = _client_for(options, session)
    last_error: ImagePipelineError | None = None
    attempts = 0
    digest = ""
    size = 0
    for attempt in range(1, max(1, options.retries) + 1):
        attempts = attempt
        if should_stop is not None and should_stop():
            return ImageResult(
                url=str(url), ok=False, error="已取消",
                error_code=ImageErrorCode.CANCELLED.value, source_url=source,
                attempts=attempts, elapsed=time.time() - started,
            )
        try:
            digest, size, _content_type = _stream_to_file(
                str(url), destination, options, client, should_stop
            )
            last_error = None
            break
        except ImagePipelineError as exc:
            last_error = exc
            # 这些错误重试也没用（被拒/限流/取消）
            if exc.code in (
                ImageErrorCode.CANCELLED,
                ImageErrorCode.FORBIDDEN,
                ImageErrorCode.RATE_LIMITED,
                ImageErrorCode.AUTH_REQUIRED,
            ):
                break
        except requests.RequestException as exc:
            last_error = ImagePipelineError(ImageErrorCode.NETWORK, f"图片请求失败：{exc}")
        except OSError as exc:
            last_error = ImagePipelineError(ImageErrorCode.WRITE_FAILED, f"写入失败：{exc}")

    if last_error is not None:
        return ImageResult(
            url=str(url), ok=False, error=str(last_error), error_code=last_error.code_value,
            source_url=source, attempts=attempts, elapsed=time.time() - started,
        )

    # 2) PIL 校验（真解码一次）
    try:
        width, height, image_format = _probe_image(destination)
    except ImagePipelineError as exc:
        _discard(destination)
        return ImageResult(
            url=str(url), ok=False, error=str(exc), error_code=exc.code_value,
            source_url=source, attempts=attempts, elapsed=time.time() - started,
        )

    # 3) 最小尺寸过滤
    too_small = (options.min_width and width < options.min_width) or (
        options.min_height and height < options.min_height
    )
    if too_small:
        _discard(destination)
        return ImageResult(
            url=str(url), ok=False, width=width, height=height,
            error=f"图片尺寸过小：{width}×{height} < {options.min_width}×{options.min_height}",
            error_code=ImageErrorCode.TOO_SMALL.value, source_url=source,
            attempts=attempts, elapsed=time.time() - started,
        )

    final_path = match_extension(destination, image_format)

    # 4) 同内容去重（本批次 + 历史），重复就删掉刚下的文件
    guard = hash_lock if hash_lock is not None else contextlib.nullcontext()
    duplicate_path: Path | None = None
    with guard:
        if seen_hashes is not None and digest in seen_hashes:
            duplicate_path = seen_hashes[digest]
        elif history is not None and history.has_hash(digest):
            duplicate_path = history.path_for_hash(digest)
        elif seen_hashes is not None:
            seen_hashes[digest] = final_path
    if duplicate_path is not None:
        if is_within(duplicate_path, output_root):
            _discard(final_path)
            return ImageResult(
                url=str(url), ok=True, skipped=True, path=duplicate_path,
                bytes=size, sha256=digest, width=width, height=height,
                source_url=source, attempts=attempts,
                reason="duplicate-content", elapsed=time.time() - started,
            )
        # 同内容副本在**别的目录**：保留本次刚落地的文件，别把 --out 丢掉
        _LOGGER.info(
            "同内容图片已在其他目录（%s），本次仍保留新文件：%s", duplicate_path, final_path
        )

    # 5) 登记历史
    if history is not None:
        history.record(str(url), final_path, size, digest)
    return ImageResult(
        url=str(url), ok=True, path=final_path, bytes=size, sha256=digest,
        width=width, height=height, source_url=source,
        attempts=attempts, reason="downloaded", elapsed=time.time() - started,
    )


# ---------------------------------------------------------------------------
# 3) run_batch
# ---------------------------------------------------------------------------
def _emit(on_progress: Callable[[ImageProgress], None] | None, progress: ImageProgress) -> None:
    if on_progress is None:
        return
    try:
        on_progress(progress)
    except Exception:  # noqa: BLE001 - 进度回调异常绝不能中断下载
        _LOGGER.exception("图片进度回调失败")


def page_folder_title(url: str) -> str:
    """给"页面型链接"起一个稳定的子目录名（``www.w3school.com.cn/i/photo/`` → ``w3school.com.cn_photo``）。"""
    try:
        parsed = urlparse(str(url))
    except ValueError:
        return "图片"
    host = (parsed.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    segments = [segment for segment in parsed.path.split("/") if segment]
    stem = ""
    if segments:
        last = segments[-1]
        if last.casefold() in {"index.html", "index.htm"} and len(segments) > 1:
            last = segments[-2]
        stem = Path(last).stem or last
    return safe_title(f"{host}_{stem}" if stem else (host or "图片"))


def _reserve(candidate: Path, taken: set[Path]) -> Path:
    """在"本批次已占用 + 磁盘已存在"的前提下给一个不冲突的路径。"""
    path = candidate
    counter = 2
    stem, suffix = candidate.stem, candidate.suffix
    while path in taken or path.exists():
        path = candidate.with_name(f"{stem} ({counter}){suffix}")
        counter += 1
    taken.add(path)
    return path


def _dest_for(folder: Path, title: str, index: int, candidate_url: str, per_link_folder: bool) -> Path:
    """命名规则：每链接子目录内 ``01.jpg``；平铺时 ``标题_01.jpg``（移植旧项目两条命名函数）。"""
    extension = extension_for_url(candidate_url) or "jpg"
    stem = f"{index:02d}" if per_link_folder else f"{safe_title(title)}_{index:02d}"
    return folder / f"{stem}.{extension}"


def _download_task(
    task: ImageTask,
    options: ImageOptions,
    session: Any | None,
    history: ImageHistory | None,
    seen_hashes: dict[str, Path],
    hash_lock: threading.Lock,
    should_stop: Callable[[], bool] | None,
) -> ImageResult:
    return download_one(
        task.url,
        task.dest if task.dest is not None else Path(task.url),
        options,
        session,
        history=history,
        seen_hashes=seen_hashes,
        hash_lock=hash_lock,
        source_url=task.source_url,
        should_stop=should_stop,
    )


def run_batch(
    urls: Iterable[str],
    options: ImageOptions,
    on_progress: Callable[[ImageProgress], None] | None = None,
    *,
    should_stop: Callable[[], bool] | None = None,
    session: Any | None = None,
) -> ImageBatchResult:
    """批量下载：解析（顺序）→ 并发下载 → 汇总。

    - 并发用 ``ThreadPoolExecutor``（默认 4，见 :class:`ImageOptions`）；
    - ``per_link_folder=True`` 时每个链接一个子目录，文件名 ``01.jpg``/``02.png``；
    - **单张失败不中断整批**：异常在 :func:`download_one` 内部收敛；
    - 每个链接的解析失败也只影响该链接（其它链接照常下）。
    """
    options = options.normalized()
    url_list = [str(value).strip() for value in urls if str(value or "").strip()]
    base_dir = Path(options.output_dir)
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        failure = ImageResult(
            url="", ok=False, error=f"无法创建输出目录：{exc}",
            error_code=ImageErrorCode.WRITE_FAILED.value,
        )
        return ImageBatchResult(results=[failure], links=len(url_list))

    history = ImageHistory(options.history_file) if options.use_history else None
    resolver = session if session is not None else new_session(options)
    plan: list[ImageTask] = []
    directories: list[Path] = []
    results: list[ImageResult] = []
    seen_hashes: dict[str, Path] = {}
    hash_lock = threading.Lock()
    taken: set[Path] = set()
    cancelled = False

    # ---- 阶段一：解析（顺序执行 → 目录名/文件序号稳定可预测）------------
    try:
        for position, url in enumerate(url_list, start=1):
            if should_stop is not None and should_stop():
                cancelled = True
                break
            _emit(
                on_progress,
                ImageProgress(
                    done=0, total=0, stage="resolving",
                    message=f"正在解析第 {position}/{len(url_list)} 个链接",
                ),
            )
            try:
                candidates = resolve(url, options, resolver, should_stop=should_stop)
            except ImagePipelineError as exc:
                results.append(
                    ImageResult(url=url, ok=False, error=str(exc),
                                error_code=exc.code_value, source_url=url)
                )
                continue
            except Exception as exc:  # noqa: BLE001 - 单链接异常不拖垮整批
                _LOGGER.exception("解析图片链接失败：%s", url)
                results.append(
                    ImageResult(url=url, ok=False, error=str(exc),
                                error_code=ImageErrorCode.INTERNAL.value, source_url=url)
                )
                continue

            if options.per_link_folder:
                title = page_folder_title(url) if not is_direct_image_url(url) else safe_title(
                    Path(urlparse(url).path).stem or "图片"
                )
                folder = allocate_link_folder(base_dir, title, position)
                directories.append(folder)
            else:
                title = safe_title(Path(urlparse(url).path).stem or page_folder_title(url))
                folder = base_dir
            for index, candidate in enumerate(candidates, start=1):
                plan.append(
                    ImageTask(
                        url=candidate,
                        source_url=url,
                        title=title,
                        index=index,
                        dest=_reserve(
                            _dest_for(folder, title, index, candidate, options.per_link_folder),
                            taken,
                        ),
                    )
                )

        # ---- 阶段二：并发下载 -------------------------------------------
        total = len(plan)
        done = 0
        if plan and not cancelled:
            with ThreadPoolExecutor(
                max_workers=max(1, options.concurrency), thread_name_prefix="image-dl"
            ) as pool:
                futures = {
                    pool.submit(
                        _download_task, task, options, session, history,
                        seen_hashes, hash_lock, should_stop,
                    ): task
                    for task in plan
                }
                for future in as_completed(futures):
                    task = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001 - 兜底：只算这一张失败
                        _LOGGER.exception("图片下载线程异常：%s", task.url)
                        result = ImageResult(
                            url=task.url, ok=False, error=str(exc),
                            error_code=ImageErrorCode.INTERNAL.value,
                            source_url=task.source_url,
                        )
                    done += 1
                    results.append(result)
                    _emit(
                        on_progress,
                        ImageProgress(
                            done=done, total=total, stage="downloading",
                            message=f"已处理 {done}/{total} 张",
                        ),
                    )
    finally:
        if history is not None:
            history.save()
        if session is None:
            close = getattr(resolver, "close", None)
            if callable(close):
                close()

    # 只保留真正有文件的子目录；全失败/被去重跳过的空目录直接删掉
    kept: list[Path] = []
    for folder in directories:
        try:
            empty = not any(folder.iterdir())
        except OSError:
            empty = True
        if empty:
            with contextlib.suppress(OSError):
                folder.rmdir()
            continue
        kept.append(folder)
    return ImageBatchResult(
        results=results, directories=kept, links=len(url_list), cancelled=cancelled
    )

# ---------------------------------------------------------------------------
# 预解析批次：给"图片直链由外部引擎解析好"的站点用（如 gallery-dl 拿 Instagram 直链）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PreparedPost:
    """一个"作品"的预解析结果（已拿到图片直链，不再抓页面）。

    ``gallery-dl`` 之类的引擎负责把作品页解析成直链，本管线只负责下载，
    避免为每个站点各写一套下载逻辑。字段刻意最小化：
    - ``source_url``：作品页 URL（写进 ``ImageResult.source_url``，也用于历史去重）；
    - ``folder_title``：per-work 子目录名（通常用作品 shortcode，稳定、可复现）；
    - ``image_urls``：图片直链（保序，序号即 ``01``/``02``）。
    """

    source_url: str
    folder_title: str = ""
    image_urls: tuple[str, ...] = ()
    post_id: str = ""
    title: str = ""


def run_prepared_posts(
    posts: Iterable[PreparedPost],
    options: ImageOptions,
    on_progress: Callable[[ImageProgress], None] | None = None,
    *,
    should_stop: Callable[[], bool] | None = None,
    session: Any | None = None,
) -> ImageBatchResult:
    """下载一批**已解析好直链**的作品（不抓页面，不需要网络解析）。

    与 :func:`run_batch` 共用同一套落盘逻辑（``allocate_link_folder`` /
    ``_dest_for`` / ``_reserve`` / ``download_one`` / 历史去重），
    只是把"解析阶段"换成调用方给的直链，因此：
    每个作品一个子目录、同名不覆盖、按内容哈希去重、单张失败不中断整批，
    这些行为与页面型链接完全一致。
    """
    options = options.normalized()
    base_dir = Path(options.output_dir)
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        failure = ImageResult(
            url="", ok=False, error=f"无法创建输出目录：{exc}",
            error_code=ImageErrorCode.WRITE_FAILED.value,
        )
        return ImageBatchResult(results=[failure], links=0)

    history = ImageHistory(options.history_file) if options.use_history else None
    resolver = session if session is not None else new_session(options)
    plan: list[ImageTask] = []
    directories: list[Path] = []
    results: list[ImageResult] = []
    seen_hashes: dict[str, Path] = {}
    hash_lock = threading.Lock()
    taken: set[Path] = set()
    cancelled = False

    try:
        for position, post in enumerate(posts, start=1):
            if should_stop is not None and should_stop():
                cancelled = True
                break
            source_url = str(post.source_url or "").strip()
            candidates = [str(url).strip() for url in post.image_urls if str(url or "").strip()]
            if not candidates:
                results.append(
                    ImageResult(
                        url=source_url,
                        ok=False,
                        error="该作品没有可下载的图片（可能是纯视频作品 / Reels，或解析结果为空）。",
                        error_code=ImageErrorCode.NO_IMAGE_FOUND.value,
                        source_url=source_url,
                    )
                )
                continue
            _emit(
                on_progress,
                ImageProgress(
                    done=0, total=0, stage="resolving",
                    message=f"正在准备第 {position} 个作品（{len(candidates)} 张）",
                ),
            )
            title = post.folder_title or post.post_id or page_folder_title(source_url)
            if options.per_link_folder:
                folder = allocate_link_folder(base_dir, title, position)
                directories.append(folder)
            else:
                folder = base_dir
            for index, candidate in enumerate(candidates, start=1):
                plan.append(
                    ImageTask(
                        url=candidate,
                        source_url=source_url,
                        title=title,
                        index=index,
                        dest=_reserve(
                            _dest_for(folder, title, index, candidate, options.per_link_folder),
                            taken,
                        ),
                    )
                )

        total = len(plan)
        done = 0
        if plan and not cancelled:
            with ThreadPoolExecutor(
                max_workers=max(1, options.concurrency), thread_name_prefix="image-dl"
            ) as pool:
                futures = {
                    pool.submit(
                        _download_task, task, options, session, history,
                        seen_hashes, hash_lock, should_stop,
                    ): task
                    for task in plan
                }
                for future in as_completed(futures):
                    task = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001 - 兜底：只算这一张失败
                        _LOGGER.exception("图片下载线程异常：%s", task.url)
                        result = ImageResult(
                            url=task.url, ok=False, error=str(exc),
                            error_code=ImageErrorCode.INTERNAL.value,
                            source_url=task.source_url,
                        )
                    done += 1
                    results.append(result)
                    _emit(
                        on_progress,
                        ImageProgress(
                            done=done, total=total, stage="downloading",
                            message=f"已处理 {done}/{total} 张",
                        ),
                    )
    finally:
        if history is not None:
            history.save()
        if session is None:
            close = getattr(resolver, "close", None)
            if callable(close):
                close()

    kept: list[Path] = []
    for folder in directories:
        try:
            empty = not any(folder.iterdir())
        except OSError:
            empty = True
        if empty:
            with contextlib.suppress(OSError):
                folder.rmdir()
            continue
        kept.append(folder)
    return ImageBatchResult(
        results=results, directories=kept, links=len(directories), cancelled=cancelled
    )
