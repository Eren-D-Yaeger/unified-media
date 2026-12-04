"""Instagram 作品 → 现有图片管线的**薄适配器**（不新写下载器）。

职责边界
- 用 gallery-dl 把一条作品页解析成**图片直链**（``/p/<code>/``、``/reel/<code>/``）；
- 转成 :class:`app.services.downloader.image_pipeline.PreparedPost`，
  交给 ``run_prepared_posts`` 走既有落盘逻辑（子目录 / 不覆盖 / 去重 / 并发）；
- 错误码复用 :class:`ImageErrorCode`，UI 的既有分类显示不用改。

为什么不做两套下载：gallery-dl 自带 downloader，但本项目已有 requests + PIL 校验 +
历史去重 + 尺寸过滤的管线；再引一套会让"同一张图下两次、去重键不一致"。
这里只接**解析**，下载仍归本项目。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from app.services.downloader.image_models import ImageErrorCode, ImagePipelineError
from app.services.downloader.image_pipeline import PreparedPost
from app.services.downloader.instagram_scanner import (
    InstagramScanError,
    _iter_file_records,
    _require_gallery_dl,
    cookie_file_has_instagram_login,
    default_instagram_cookie_file,
    friendly_instagram_error,
    instagram_work_id,
    is_instagram_work_url,
    is_video_media,
    normalize_instagram_work_url,
)

__all__ = [
    "PostImages",
    "collect_post_images",
    "resolve_post_images",
    "pick_instagram_cookie_file",
    "is_instagram_work_url",
]


@dataclass(frozen=True)
class PostImages:
    """一条作品的解析结果：图片直链 + 被跳过的视频数。"""

    post: PreparedPost
    skipped_videos: int = 0

    @property
    def image_count(self) -> int:
        return len(self.post.image_urls)


def collect_post_images(
    messages: Iterable[Any],
    *,
    source_url: str = "",
    title: str = "",
) -> PostImages:
    """把 gallery-dl 的作品消息流聚成一条 :class:`PreparedPost`（纯函数）。

    - 只收图片消息（``is_video_media`` 为真的记录计数后跳过）；
    - 直链按出现顺序去重（同一张图 gallery-dl 偶尔会给重复 URL）；
    - 一条图片都没有时抛 ``NO_IMAGE_FOUND``（Reels / 纯视频作品走到这里）。
    """
    urls: list[str] = []
    seen: set[str] = set()
    skipped_videos = 0
    post_id = ""
    caption = ""
    for url, kwdict in _iter_file_records(messages):
        if not post_id:
            post_id = str(kwdict.get("post_shortcode") or kwdict.get("shortcode") or "").strip()
        if not caption:
            caption = str(kwdict.get("description") or kwdict.get("title") or "").strip()
        if is_video_media(kwdict):
            skipped_videos += 1
            continue
        candidate = str(url or "").strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        urls.append(candidate)

    work_url = normalize_instagram_work_url(source_url) if source_url else ""
    shortcode = instagram_work_id(source_url) or post_id
    if not urls:
        if skipped_videos:
            raise ImagePipelineError(
                ImageErrorCode.NO_IMAGE_FOUND,
                "该 Instagram 作品没有图片（可能是 Reels / 纯视频作品，当前图片通路不支持）",
            )
        # 不是视频却一张图都解析不出来：最常见原因是登录态过期（页面被换成登录页），
        # 用 AUTH_REQUIRED 而不是 PAGE_PARSE_ERROR——后者会触发"图片猜错→换视频"
        # 的智能兜底，在一个登录问题上白打一轮 yt-dlp。
        raise ImagePipelineError(
            ImageErrorCode.AUTH_REQUIRED,
            "该 Instagram 作品没有解析到图片直链（登录态可能已失效，请重新导入 cookies.txt）。",
        )
    first_line = caption.strip().splitlines()[0].strip() if caption.strip() else ""
    return PostImages(
        post=PreparedPost(
            source_url=work_url or source_url,
            # 目录名用 shortcode：稳定、可复现，同一作品重复下载时落到同一命名规则
            folder_title=shortcode or "instagram",
            image_urls=tuple(urls),
            post_id=shortcode,
            title=(title or first_line)[:120],
        ),
        skipped_videos=skipped_videos,
    )


def pick_instagram_cookie_file(explicit: str = "") -> str:
    """选出真正含 Instagram 登录态的 cookies.txt（显式设置优先，其次默认导入路径）。

    显式设置若是别的站点的 cookies.txt（很常见：用户只配了 B 站），不能直接拿去
    扫 Instagram——那会退化成"匿名 + 看起来配过了"，正是要避免的静默降级。
    """
    if explicit and cookie_file_has_instagram_login(explicit):
        return str(explicit)
    default = default_instagram_cookie_file()
    if cookie_file_has_instagram_login(default):
        return str(default)
    return ""


def _gallery_dl_messages(url: str, *, cookie_file: str, proxy: str, timeout: float) -> Iterable[Any]:
    """默认解析通路：配置 gallery-dl 后返回单条作品 extractor（可迭代）。"""
    gdl_config, gdl_extractor = _require_gallery_dl()
    if cookie_file:
        gdl_config.set(("extractor",), "cookies", cookie_file)
    if proxy:
        gdl_config.set((), "proxy", proxy)
        gdl_config.set(("extractor",), "proxy", proxy)
    gdl_config.set(("extractor",), "timeout", max(5.0, float(timeout or 60.0)))
    try:
        extractor_instance = gdl_extractor.find(url)
    except Exception as exc:  # noqa: BLE001 - gallery-dl 内部异常统一转错误码
        raise _pipeline_error(exc) from None
    if extractor_instance is None:
        raise ImagePipelineError(
            ImageErrorCode.PAGE_PARSE_ERROR,
            "无法识别该 Instagram 作品链接，请确认地址是否正确。",
        )
    return extractor_instance


def _pipeline_error(exc: object) -> ImagePipelineError:
    """gallery-dl / 网络异常 → 带错误码的中文异常（UI 按码分类）。"""
    text = str(exc or "").casefold()
    message = friendly_instagram_error(exc)
    if any(marker in text for marker in ("login", "auth", "401", "unauthorized", "challenge")):
        return ImagePipelineError(ImageErrorCode.AUTH_REQUIRED, message)
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return ImagePipelineError(ImageErrorCode.RATE_LIMITED, message)
    if any(marker in text for marker in ("timed out", "timeout", "connection", "proxy", "ssl")):
        return ImagePipelineError(ImageErrorCode.NETWORK, message)
    if "404" in text or "not found" in text:
        return ImagePipelineError(ImageErrorCode.HTTP, message)
    return ImagePipelineError(ImageErrorCode.PAGE_PARSE_ERROR, message)


def resolve_post_images(
    url: str,
    *,
    cookie_file: str = "",
    proxy: str = "",
    timeout: float = 60.0,
    message_provider: Callable[[str], Iterable[Any]] | None = None,
) -> PostImages:
    """解析一条 Instagram 作品的图片直链（默认走 gallery-dl；测试注入 provider）。

    Raises:
        ImagePipelineError: 链接不是作品、未配置登录态、解析失败、没有图片。
    """
    if not is_instagram_work_url(url):
        raise ImagePipelineError(
            ImageErrorCode.PAGE_PARSE_ERROR,
            "这不是 Instagram 作品链接（应为 /p/<code>/ 或 /reel/<code>/）。",
        )
    target = normalize_instagram_work_url(url)
    cookie = pick_instagram_cookie_file(cookie_file)
    if not cookie:
        # 与扫描器同一条红线：不静默降级成匿名解析。
        raise ImagePipelineError(
            ImageErrorCode.AUTH_REQUIRED,
            "Instagram 作品需要登录才能解析图片。请在「设置 → Cookies」导入 Instagram "
            "cookies.txt（需含 instagram.com 的 sessionid）后重试。",
        )
    provider = message_provider or (
        lambda value: _gallery_dl_messages(
            value, cookie_file=cookie, proxy=proxy, timeout=timeout
        )
    )
    try:
        messages = provider(target)
        return collect_post_images(messages, source_url=target)
    except ImagePipelineError:
        raise
    except InstagramScanError as exc:
        raise _pipeline_error(exc) from None
    except Exception as exc:  # noqa: BLE001 - 网络/解析异常一律转错误码
        raise _pipeline_error(exc) from None
