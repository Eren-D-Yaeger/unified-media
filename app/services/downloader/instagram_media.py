"""Instagram 作品的媒体类型判定 + 批次分流（图片通路 / 视频通路）。

背景
----
以前「主页批量」对整个批次强制 ``DownloadKind.IMAGE``（理由写在
``downloader_page.py`` 的注释里："本项目当前只支持 Instagram 图片通路"），于是
Reels / 纯视频作品在 ``instagram_images.collect_post_images`` 里走到
``NO_IMAGE_FOUND``——用户看到的是"该作品没有图片"，而事实是**它本来就没有图片**。

扫描器其实已经知道每条作品是什么（``MediaEntry.extra["media_type"]`` 有
``image`` / ``video`` / ``mixed``，见 ``instagram_scanner.aggregate_post_messages``）。
这里把这个信息落成分流规则：

================= ==================== ==========================================
media_type        走哪条通路            说明
================= ==================== ==========================================
``video``         ``DownloadKind.VIDEO`` yt-dlp 下载，**自动挂 Instagram cookies**
``image``         ``DownloadKind.IMAGE`` 既有图片管线（多图、去重、尺寸过滤都在）
``mixed``         ``DownloadKind.IMAGE`` 见下
其他/缺失         ``DownloadKind.IMAGE`` 保持旧行为（IG 批次原来是图片通路）
================= ==================== ==========================================

mixed 为什么选图片
------------------
"混合"= 多图作品里夹一个视频。两条通路各有取舍：

- 走图片：图片管线**显式跳过**视频记录（``collect_post_images`` 里
  ``skipped_videos`` 计数），保证**至少产出全部图片**；代价是那条视频不下。
- 走视频：yt-dlp 对 Instagram 轮播（carousel）URL 的解析不稳定，常见结果是只取
  到一条或直接报"没有可下载格式"；代价是**可能一张图都拿不到**。

判据是"哪条路保证有产物"。混合作品的定义包含"至少一张图"，所以图片通路的产物
**必然非空**；视频通路没有这个保证。选图片。这个取舍是**有损**的（丢一个视频），
在报告与文档里都写明，不假装是完整下载。

视频通路的 cookies
------------------
Instagram 的视频走 yt-dlp，必须带登录态，否则一律 401/登录墙。用户已经在
「设置 → Cookies」导入过 Instagram cookies.txt，视频页签**不该**再要求他配一次——
所以这里用 ``pick_instagram_cookie_file``（只认带 instagram 登录态的那份，
不会把 B 站 cookies 错当 IG 用）覆盖 ``options.cookie_file``。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable, Sequence

from app.services.downloader.instagram_images import pick_instagram_cookie_file
from app.services.downloader.instagram_scanner import is_instagram_work_url
from app.services.downloader.models import DownloadKind, DownloadOptions

__all__ = [
    "INSTAGRAM_MEDIA_IMAGE",
    "INSTAGRAM_MEDIA_MIXED",
    "INSTAGRAM_MEDIA_VIDEO",
    "entry_media_type",
    "instagram_entry_kind",
    "instagram_video_cookie_file",
    "plan_instagram_entry",
    "summarize_plans",
]

INSTAGRAM_MEDIA_IMAGE: str = "image"
INSTAGRAM_MEDIA_VIDEO: str = "video"
INSTAGRAM_MEDIA_MIXED: str = "mixed"


def entry_media_type(entry: Any) -> str:
    """读一条作品的 ``media_type``（归一化成小写；缺失返回空串）。"""
    extra = getattr(entry, "extra", None)
    if not isinstance(extra, dict):
        return ""
    return str(extra.get("media_type") or "").strip().casefold()


def instagram_entry_kind(media_type: str) -> DownloadKind:
    """``media_type`` → 通路。只有 ``video`` 走视频，其余（含 mixed/未知）走图片。"""
    if str(media_type or "").strip().casefold() == INSTAGRAM_MEDIA_VIDEO:
        return DownloadKind.VIDEO
    return DownloadKind.IMAGE


def instagram_video_cookie_file(explicit: str = "") -> str:
    """视频通路要用的 cookies：只认带 Instagram 登录态的那一份（空串 = 没有）。"""
    try:
        return str(pick_instagram_cookie_file(explicit or "") or "")
    except Exception:  # noqa: BLE001 - cookies 校验失败等价于"没有可用登录态"
        return ""


def plan_instagram_entry(entry: Any, options: DownloadOptions) -> tuple[DownloadKind, DownloadOptions]:
    """一条 Instagram 作品 → ``(kind, options)``。

    - 视频：``kind=VIDEO``，并把 ``cookie_file`` 换成 Instagram 登录态（有就换，
      没有就保持原值——错误会由下载失败路径翻译成中文，不会静默匿名）；
    - 图片 / 混合 / 未知：原样返回（不改 ``cookie_file``，图片管线不用它）。
    """
    kind = instagram_entry_kind(entry_media_type(entry))
    if kind is not DownloadKind.VIDEO:
        return kind, options
    cookie = instagram_video_cookie_file(getattr(options, "cookie_file", "") or "")
    if cookie:
        return kind, replace(options, cookie_file=cookie, kind=DownloadKind.VIDEO)
    return kind, options


def summarize_plans(
    entries: Sequence[Any], options: DownloadOptions
) -> dict[str, Any]:
    """给 UI 用的一行摘要（提交前就知道几条视频、几条图片、缺不缺登录态）。

    返回值：
    ``{"video": n, "image": m, "unknown": k, "missing_cookie": bool, "text": "..."}``
    """
    counts = {INSTAGRAM_MEDIA_VIDEO: 0, INSTAGRAM_MEDIA_IMAGE: 0, "unknown": 0}
    video_urls: list[str] = []
    for entry in entries:
        media_type = entry_media_type(entry)
        if not media_type or not is_instagram_work_url(str(getattr(entry, "url", "") or "")):
            counts["unknown"] += 1
            continue
        if instagram_entry_kind(media_type) is DownloadKind.VIDEO:
            counts[INSTAGRAM_MEDIA_VIDEO] += 1
            video_urls.append(str(getattr(entry, "url", "") or ""))
        else:
            counts[INSTAGRAM_MEDIA_IMAGE] += 1
    missing_cookie = bool(video_urls) and not instagram_video_cookie_file(
        getattr(options, "cookie_file", "") or ""
    )
    parts = [f"视频 {counts[INSTAGRAM_MEDIA_VIDEO]} 条", f"图片 {counts[INSTAGRAM_MEDIA_IMAGE]} 条"]
    if counts["unknown"]:
        parts.append(f"未识别 {counts['unknown']} 条")
    text = "；".join(parts)
    if missing_cookie:
        text += "（视频条目缺少 Instagram 登录态，可能被登录墙拦下）"
    return {**counts, "missing_cookie": missing_cookie, "text": text}
