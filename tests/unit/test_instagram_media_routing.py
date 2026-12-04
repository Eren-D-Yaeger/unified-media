"""Instagram 作品分流（缺口 4）单元测试。

离线：``pick_instagram_cookie_file`` 注入假实现，批次管理器用假服务，
**不联网、不跑 yt-dlp / gallery-dl、不真下载**。

钉住的五件事：
1. ``media_type=video`` 的条目走 ``DownloadKind.VIDEO``；
2. ``media_type=image`` 走 ``DownloadKind.IMAGE``；
3. 视频通路的 Instagram cookies 真的拼进 yt-dlp 命令（``--cookies``）；
4. Reels 不再被送进图片通路（也就不会再报"没有图片"）；
5. 非 Instagram 条目完全不受影响。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.downloader import instagram_media
from app.services.downloader.instagram_media import (
    entry_media_type,
    instagram_entry_kind,
    plan_instagram_entry,
    summarize_plans,
)
from app.services.downloader.models import DownloadKind, DownloadOptions
from app.services.downloader.profile_batch import BATCHES_FILE_NAME, BatchStore, ProfileBatchManager
from app.services.downloader.profile_scanner import MediaEntry
from app.services.downloader.ytdlp_commands import build_download_command


def _entry(url: str, media_type: str = "", **extra: object) -> MediaEntry:
    payload = {"platform": "instagram", "media_type": media_type, **extra}
    return MediaEntry(url=url, title="t", extra=payload)


class _FakeService:
    """只记录 ``submit`` 的入参（不建 worker、不执行命令）。"""

    on_progress = None
    on_completed = None
    on_failed = None
    on_log = None

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def submit(self, url, options, *, kind=None, title="", smart=False):  # noqa: ANN001
        self.calls.append({"url": url, "kind": kind, "options": options, "title": title})
        return SimpleNamespace(task_id=f"t{len(self.calls)}")

    def task(self, task_id):  # noqa: ANN001
        return None

    def cancel(self, task_id):  # noqa: ANN001
        return False


def _manager(service: _FakeService, tmp_path: Path) -> ProfileBatchManager:
    manager = ProfileBatchManager(service, store=BatchStore(tmp_path / "h" / BATCHES_FILE_NAME))
    # 心跳线程与本用例无关；关掉它，避免后台线程读假服务
    manager.start_heartbeat = lambda *a, **k: None  # type: ignore[assignment]
    return manager


def _options(tmp_path: Path, cookie_file: str = "") -> DownloadOptions:
    return DownloadOptions(output_dir=tmp_path, cookie_file=cookie_file)


def _ig_cookie(tmp_path: Path) -> str:
    path = tmp_path / "cookies" / "instagram-cookies.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------
# 1 / 2 / mixed：单条判定
# ---------------------------------------------------------------------------
def test_video_entry_routes_to_video_kind(tmp_path: Path) -> None:
    entry = _entry("https://www.instagram.com/reel/Cabc/", "video")
    kind, _ = plan_instagram_entry(entry, _options(tmp_path))

    assert entry_media_type(entry) == "video"
    assert kind is DownloadKind.VIDEO


def test_image_entry_routes_to_image_kind(tmp_path: Path) -> None:
    entry = _entry("https://www.instagram.com/p/Cxyz/", "image")
    options = _options(tmp_path)
    kind, returned = plan_instagram_entry(entry, options)

    assert kind is DownloadKind.IMAGE
    assert returned is options  # 图片通路不改任何参数


def test_mixed_entry_takes_image_path(tmp_path: Path) -> None:
    """混合（多图夹视频）走图片：图片管线至少能产出全部图片，视频通路没有保证。"""
    entry = _entry("https://www.instagram.com/p/Cmix/", "mixed")
    kind, _ = plan_instagram_entry(entry, _options(tmp_path))

    assert instagram_entry_kind("mixed") is DownloadKind.IMAGE
    assert kind is DownloadKind.IMAGE


def test_unknown_media_type_keeps_old_image_behaviour(tmp_path: Path) -> None:
    """没有 media_type（旧扫描结果）时保持 IG 批次原来的图片通路。"""
    entry = _entry("https://www.instagram.com/p/Cold/", "")
    kind, _ = plan_instagram_entry(entry, _options(tmp_path))
    assert kind is DownloadKind.IMAGE


# ---------------------------------------------------------------------------
# 3. cookies 真的拼进命令
# ---------------------------------------------------------------------------
def test_video_entry_injects_instagram_cookies_into_command(
    tmp_path: Path, monkeypatch
) -> None:
    cookie = _ig_cookie(tmp_path)
    # 只认过 Instagram 登录态的 cookie（这里直接注入，不读真实磁盘）
    monkeypatch.setattr(instagram_media, "pick_instagram_cookie_file", lambda explicit="": cookie)

    entry = _entry("https://www.instagram.com/reel/Cabc/", "video")
    kind, options = plan_instagram_entry(entry, _options(tmp_path, cookie_file=""))

    assert kind is DownloadKind.VIDEO
    assert options.cookie_file == cookie
    command = build_download_command(entry.url, options)
    assert command[command.index("--cookies") + 1] == cookie


def test_video_entry_without_ig_cookie_keeps_original(tmp_path: Path, monkeypatch) -> None:
    """没有 Instagram 登录态时不静默塞别的站的 cookie（B 站 cookie 不能当 IG 用）。"""
    monkeypatch.setattr(instagram_media, "pick_instagram_cookie_file", lambda explicit="": "")
    bili_cookie = tmp_path / "bili.txt"
    bili_cookie.write_text("x", encoding="utf-8")

    entry = _entry("https://www.instagram.com/reel/Cabc/", "video")
    kind, options = plan_instagram_entry(entry, _options(tmp_path, cookie_file=str(bili_cookie)))

    assert kind is DownloadKind.VIDEO
    assert options.cookie_file == str(bili_cookie)  # 原样保留，不冒充 IG 登录


# ---------------------------------------------------------------------------
# 4. Reels 不再进图片通路 / 5. 非 IG 不受影响（走真实的批次提交）
# ---------------------------------------------------------------------------
def test_batch_routes_reels_to_video_and_images_to_image(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        instagram_media, "pick_instagram_cookie_file", lambda explicit="": _ig_cookie(tmp_path)
    )
    entries = [
        _entry("https://www.instagram.com/reel/Creel1/", "video"),
        _entry("https://www.instagram.com/p/Cpost1/", "image"),
        _entry("https://www.instagram.com/reel/Creel2/", "video"),
    ]
    service = _FakeService()
    manager = _manager(service, tmp_path)
    options = _options(tmp_path)

    batch = manager.submit(
        entries,
        options,
        source_url="https://www.instagram.com/nasa/",
        kind=DownloadKind.IMAGE,
        router=lambda entry: plan_instagram_entry(entry, options),
    )

    kinds = [call["kind"] for call in service.calls]
    assert kinds == [DownloadKind.VIDEO, DownloadKind.IMAGE, DownloadKind.VIDEO]
    # Reels 走 yt-dlp 而不是图片管线 → 不会再触发"该作品没有图片"
    assert [call["url"] for call in service.calls] == [entry.url for entry in entries]
    assert batch.total == 3
    # 视频条目全部带上 Instagram cookies
    for call in service.calls:
        if call["kind"] is DownloadKind.VIDEO:
            assert call["options"].cookie_file.endswith("instagram-cookies.txt")


def test_batch_without_router_is_unchanged(tmp_path: Path) -> None:
    """不传 router：整批同一个 kind / 同一个 options（1.5.x 行为逐字不变）。"""
    entries = [
        _entry("https://space.bilibili.com/96822050/video/BV1aa", "video"),
        _entry("https://space.bilibili.com/96822050/video/BV1bb", "image"),
    ]
    service = _FakeService()
    manager = _manager(service, tmp_path)
    options = _options(tmp_path)

    manager.submit(entries, options, source_url="https://space.bilibili.com/96822050", kind=DownloadKind.VIDEO)

    assert [call["kind"] for call in service.calls] == [DownloadKind.VIDEO, DownloadKind.VIDEO]
    assert all(call["options"] is options for call in service.calls)


def test_summary_counts_and_reports_missing_cookie(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(instagram_media, "pick_instagram_cookie_file", lambda explicit="": "")
    entries = [
        _entry("https://www.instagram.com/reel/Creel1/", "video"),
        _entry("https://www.instagram.com/p/Cpost1/", "image"),
        MediaEntry(url="https://space.bilibili.com/1", title="bili", extra={}),
    ]

    summary = summarize_plans(entries, _options(tmp_path))

    assert summary["video"] == 1
    assert summary["image"] == 1
    assert summary["unknown"] == 1
    assert summary["missing_cookie"] is True
    assert "缺少 Instagram 登录态" in summary["text"]
