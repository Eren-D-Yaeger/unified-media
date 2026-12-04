"""Instagram 作品 → 图片管线对接（全部离线）。

下载动作被打桩（monkeypatch ``image_pipeline.download_one``），只验证
**计划与落盘结构**：每个作品一个子目录、同一作品内 01/02 序号、同名不覆盖。
真实图片下载需要网络，不在这批用例里。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.services.downloader import image_pipeline
from app.services.downloader import instagram_images as mod
from app.services.downloader.image_models import (
    ImageErrorCode,
    ImageOptions,
    ImagePipelineError,
    ImageResult,
)
from app.services.downloader.image_pipeline import PreparedPost, run_prepared_posts
from app.services.downloader.instagram_images import (
    collect_post_images,
    pick_instagram_cookie_file,
    resolve_post_images,
)


def msg(url: str, shortcode: str, **extra: object) -> tuple[int, str, dict]:
    payload: dict = {"post_shortcode": shortcode}
    payload.update(extra)
    return (3, url, payload)


def write_cookie(path: Path, sessionid: str = "sess") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        f".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\t{sessionid}\n",
        encoding="utf-8",
    )
    return path


def fake_downloader(created: list[Path]):
    """打桩下载：按目标路径落一个小文件并返回成功结果。"""

    def _fake(
        url: str,
        dest: Any,
        options: Any,
        session: Any,
        history: Any = None,
        seen_hashes: Any = None,
        hash_lock: Any = None,
        source_url: str = "",
        should_stop: Any = None,
    ) -> ImageResult:
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake-image-bytes")
        created.append(target)
        return ImageResult(
            url=url, ok=True, path=target, bytes=16,
            source_url=source_url, reason="downloaded",
        )

    return _fake


# ---------------------------------------------------------------------------
# 1) 解析：gallery-dl 消息 → PreparedPost（纯函数）
# ---------------------------------------------------------------------------


def test_collect_post_images_skips_videos_and_dedupes() -> None:
    messages = [
        msg("https://cdn/1.jpg", "ABC"),
        msg("https://cdn/1.jpg", "ABC"),  # 重复 URL 只收一次
        msg("https://cdn/2.jpg", "ABC", description="标题第一行"),
        msg("https://cdn/3.mp4", "ABC", video_url="https://cdn/3.mp4", extension="mp4"),
    ]
    result = collect_post_images(messages, source_url="https://www.instagram.com/p/ABC/")
    assert result.post.image_urls == ("https://cdn/1.jpg", "https://cdn/2.jpg")
    assert result.skipped_videos == 1
    # 目录名 = shortcode（稳定、可复现）
    assert result.post.folder_title == "ABC"
    assert result.post.source_url == "https://www.instagram.com/p/ABC/"
    assert result.image_count == 2


def test_collect_post_images_raises_when_only_videos() -> None:
    messages = [msg("https://cdn/1.mp4", "ABC", video_url="https://cdn/1.mp4")]
    with pytest.raises(ImagePipelineError) as err:
        collect_post_images(messages, source_url="https://www.instagram.com/p/ABC/")
    assert err.value.code is ImageErrorCode.NO_IMAGE_FOUND
    assert "图片" in str(err.value)


def test_collect_post_images_empty_stream_reports_login() -> None:
    """没有视频也没有图片：按"登录态可能失效"报 AUTH_REQUIRED（别触发换视频兜底）。"""
    with pytest.raises(ImagePipelineError) as err:
        collect_post_images([], source_url="https://www.instagram.com/p/ABC/")
    assert err.value.code is ImageErrorCode.AUTH_REQUIRED
    assert "cookies.txt" in str(err.value)


# ---------------------------------------------------------------------------
# 2) 登录态选择 / 解析入口
# ---------------------------------------------------------------------------


def test_pick_cookie_file_prefers_explicit_then_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    explicit = write_cookie(tmp_path / "explicit.txt")
    default = write_cookie(tmp_path / "default" / "instagram-cookies.txt", "other")
    monkeypatch.setattr(mod, "default_instagram_cookie_file", lambda: default)
    assert pick_instagram_cookie_file(str(explicit)) == str(explicit)
    assert pick_instagram_cookie_file("") == str(default)

    # 显式设置是别的站点的 cookies.txt（很常见）→ 必须回落到默认路径
    other = tmp_path / "bilibili.txt"
    other.write_text(".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tabc\n", encoding="utf-8")
    assert pick_instagram_cookie_file(str(other)) == str(default)


def test_pick_cookie_file_returns_empty_when_nothing_has_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mod, "default_instagram_cookie_file", lambda: tmp_path / "nope.txt")
    assert pick_instagram_cookie_file("") == ""


def test_resolve_post_images_requires_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """★ 与扫描器同一条红线：没有 Instagram 登录态时不许匿名解析。"""
    monkeypatch.setattr(mod, "default_instagram_cookie_file", lambda: tmp_path / "missing.txt")
    with pytest.raises(ImagePipelineError) as err:
        resolve_post_images("https://www.instagram.com/p/ABC/")
    assert err.value.code is ImageErrorCode.AUTH_REQUIRED
    assert "登录" in str(err.value)


def test_resolve_post_images_rejects_non_work_url() -> None:
    with pytest.raises(ImagePipelineError) as err:
        resolve_post_images("https://www.instagram.com/nasa/")
    assert "作品" in str(err.value)


def test_resolve_post_images_builds_prepared_post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cookie = write_cookie(tmp_path / "cookies" / "instagram-cookies.txt")
    monkeypatch.setattr(mod, "default_instagram_cookie_file", lambda: cookie)
    seen: list[str] = []

    def provider(url: str):
        seen.append(url)
        return [
            msg("https://cdn/a.jpg", "ABC"),
            msg("https://cdn/b.jpg", "ABC"),
        ]

    result = resolve_post_images(
        "https://www.instagram.com/reels/ABC/?hl=en", message_provider=provider
    )
    # 作品 URL 被归一（reels → reel，带结尾斜杠），provider 收到规范 URL
    assert seen == ["https://www.instagram.com/reel/ABC/"]
    assert result.post.folder_title == "ABC"
    assert result.post.image_urls == ("https://cdn/a.jpg", "https://cdn/b.jpg")


def test_resolve_post_images_maps_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cookie = write_cookie(tmp_path / "cookies" / "instagram-cookies.txt")
    monkeypatch.setattr(mod, "default_instagram_cookie_file", lambda: cookie)

    def provider(_url: str):
        raise RuntimeError("HTTP redirect to login page")

    with pytest.raises(ImagePipelineError) as err:
        resolve_post_images("https://www.instagram.com/p/ABC/", message_provider=provider)
    assert err.value.code is ImageErrorCode.AUTH_REQUIRED
    assert "登录" in str(err.value)


# ---------------------------------------------------------------------------
# 3) 落盘结构：per-work 子目录 / 不覆盖 / 空作品
# ---------------------------------------------------------------------------


def build_options(root: Path) -> ImageOptions:
    return ImageOptions(
        output_dir=root / "out",
        per_link_folder=True,
        concurrency=2,
        use_history=False,
    )


def test_run_prepared_posts_writes_per_work_subdir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created: list[Path] = []
    monkeypatch.setattr(image_pipeline, "download_one", fake_downloader(created))
    post = PreparedPost(
        source_url="https://www.instagram.com/p/ABC/",
        folder_title="ABC",
        image_urls=("https://cdn/a.jpg", "https://cdn/b.jpg"),
        post_id="ABC",
    )
    batch = run_prepared_posts([post], build_options(tmp_path))

    work_dir = tmp_path / "out" / "ABC"
    assert work_dir.is_dir()
    assert [path.name for path in sorted(work_dir.iterdir())] == ["01.jpg", "02.jpg"]
    assert batch.directories == [work_dir]
    assert batch.primary_path() == work_dir  # final_path 给目录，避免 P64 式的归属错配
    assert [Path(path).name for path in batch.all_files] == ["01.jpg", "02.jpg"]


def test_run_prepared_posts_two_works_and_no_overwrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created: list[Path] = []
    monkeypatch.setattr(image_pipeline, "download_one", fake_downloader(created))
    posts = [
        PreparedPost(source_url="https://www.instagram.com/p/AAA/", folder_title="AAA",
                     image_urls=("https://cdn/a.jpg",)),
        PreparedPost(source_url="https://www.instagram.com/p/BBB/", folder_title="BBB",
                     image_urls=("https://cdn/b1.jpg", "https://cdn/b2.jpg")),
    ]
    first = run_prepared_posts(posts, build_options(tmp_path))
    assert sorted(path.name for path in first.directories) == ["AAA", "BBB"]
    original = tmp_path / "out" / "AAA" / "01.jpg"
    assert original.read_bytes() == b"fake-image-bytes"

    # 第二次下载同一批：同名目录已存在且非空 → 新建 "AAA (2)"，旧文件一个字节都不能变
    second = run_prepared_posts(posts, build_options(tmp_path))
    assert sorted(path.name for path in second.directories) == ["AAA (2)", "BBB (2)"]
    assert original.read_bytes() == b"fake-image-bytes"


def test_run_prepared_posts_empty_images_reports_clearly(tmp_path: Path) -> None:
    post = PreparedPost(source_url="https://www.instagram.com/p/ABC/", folder_title="ABC")
    batch = run_prepared_posts([post], build_options(tmp_path))
    assert batch.directories == []
    assert batch.failed and batch.failed[0].error_code == ImageErrorCode.NO_IMAGE_FOUND.value
    assert "图片" in batch.failed[0].error
