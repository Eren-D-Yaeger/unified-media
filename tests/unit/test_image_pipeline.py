"""单元测试：图片管线（假 HTTP，不联网）。

覆盖：
- ``resolve``：直链不联网 · HTML 抽图 · 相对路径 · ``srcset`` · 懒加载属性 · 抽不到图报错；
- ``download_one``：正常落盘 + PIL 可打开 · ``Content-Length`` 不符必须失败 ·
  非图片内容必须失败 · 最小尺寸过滤 · 同 URL 去重 · 同内容 hash 去重；
- ``run_batch``：单张失败不影响其余 · 每链接子目录命名 · 平铺命名 · 进度回调。

全部用 :class:`FakeSession` 假 HTTP，**不发任何真实请求**。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
import requests
from PIL import Image

from app.services.downloader.image_history import ImageHistory
from app.services.downloader.image_models import (
    ImageBatchResult,
    ImageErrorCode,
    ImageOptions,
    ImagePipelineError,
)
from app.services.downloader.image_pipeline import (
    candidate_score,
    download_one,
    extract_image_urls,
    is_direct_image_url,
    page_folder_title,
    parse_srcset,
    resolve,
    run_batch,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假 HTTP
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(
        self,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        status_code: int = 200,
        url: str = "",
    ) -> None:
        self.content = content
        self.headers = dict(headers or {})
        self.status_code = status_code
        self.url = url
        self.closed = False

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def iter_content(self, chunk_size: int = 1024):
        for start in range(0, len(self.content), max(1, chunk_size)):
            yield self.content[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """按 URL 路由的假 Session（记录调用，便于断言"没有发请求"）。"""

    def __init__(self, routes: dict[str, FakeResponse] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[str] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs):  # noqa: ANN003, ANN201
        self.calls.append(str(url))
        if str(url) in self.routes:
            return self.routes[str(url)]
        raise requests.ConnectionError(f"FakeSession 没有该路由：{url}")

    def close(self) -> None:
        return None


def png_bytes(width: int = 8, height: int = 8, color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def image_response(payload: bytes, **kwargs) -> FakeResponse:  # noqa: ANN003
    headers = {"content-type": "image/png", "content-length": str(len(payload))}
    headers.update(kwargs.pop("headers", {}))
    return FakeResponse(content=payload, headers=headers, **kwargs)


def html_response(html: str, url: str = "https://site.test/gallery/") -> FakeResponse:
    return FakeResponse(
        content=html.encode("utf-8"),
        headers={"content-type": "text/html; charset=utf-8"},
        url=url,
    )


def make_options(tmp_path: Path, **kwargs) -> ImageOptions:  # noqa: ANN003
    kwargs.setdefault("history_file", tmp_path / "history" / "images.json")
    kwargs.setdefault("retries", 1)
    kwargs.setdefault("timeout", 5.0)
    return ImageOptions(output_dir=tmp_path / "out", **kwargs).normalized()


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def test_is_direct_image_url() -> None:
    assert is_direct_image_url("https://a.test/b/c.JPG") is True
    assert is_direct_image_url("https://a.test/gallery/index.html") is False


def test_parse_srcset_supports_width_and_density() -> None:
    assert parse_srcset("a.png 100w, b.png 900w") == [("a.png", 100), ("b.png", 900)]
    assert parse_srcset("c.png 2x") == [("c.png", 2000)]


def test_candidate_score_prefers_larger_width_descriptor() -> None:
    small = candidate_score("https://a.test/x.png", 100, 0)
    large = candidate_score("https://a.test/x.png", 900, 0)
    assert large > small


def test_extract_image_urls_order_and_relative_resolution() -> None:
    html = """
    <html><head><meta property="og:image" content="/cover.jpg"></head>
    <body>
      <img src="sub/a.png">
      <a href="raw/b.webp">download</a>
    </body></html>
    """
    urls = extract_image_urls(html, "https://site.test/gallery/")

    assert urls[0] == "https://site.test/cover.jpg"
    assert "https://site.test/gallery/sub/a.png" in urls
    assert "https://site.test/gallery/raw/b.webp" in urls


def test_extract_image_urls_picks_largest_srcset_and_lazy_attribute() -> None:
    html = """
    <img data-src="lazy.png"
         srcset="thumb.png 100w, big.png 1200w">
    <img data-original="orig.png">
    """
    urls = extract_image_urls(html, "https://site.test/p/")

    assert urls[0] == "https://site.test/p/big.png"
    assert "https://site.test/p/orig.png" in urls


def test_extract_image_urls_drops_data_uri() -> None:
    html = '<img src="data:image/png;base64,AAAA"><img src="real.png">'
    assert extract_image_urls(html, "https://site.test/") == ["https://site.test/real.png"]


def test_page_folder_title_is_stable() -> None:
    assert page_folder_title("https://www.w3school.com.cn/i/photo/index.html") == "w3school.com.cn_photo"
    assert page_folder_title("https://site.test/gallery/") == "site.test_gallery"


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------
def test_resolve_direct_image_does_not_touch_network(tmp_path: Path) -> None:
    session = FakeSession()

    urls = resolve("https://site.test/pic/a.jpg", make_options(tmp_path), session)

    assert urls == ["https://site.test/pic/a.jpg"]
    assert session.calls == [], "直链图片不应该发任何请求"


def test_resolve_html_page_returns_candidates(tmp_path: Path) -> None:
    html = '<html><body><img src="a.png"><img src="b.png"></body></html>'
    session = FakeSession({"https://site.test/g/": html_response(html, "https://site.test/g/")})

    urls = resolve("https://site.test/g/", make_options(tmp_path), session)

    assert urls == ["https://site.test/g/a.png", "https://site.test/g/b.png"]


def test_resolve_image_content_type_returns_final_url(tmp_path: Path) -> None:
    session = FakeSession(
        {"https://site.test/cdn?id=1": image_response(png_bytes(), url="https://cdn.test/real.png")}
    )

    assert resolve("https://site.test/cdn?id=1", make_options(tmp_path), session) == [
        "https://cdn.test/real.png"
    ]


def test_resolve_without_images_raises_no_image_found(tmp_path: Path) -> None:
    session = FakeSession({"https://site.test/empty": html_response("<html>没有图</html>")})

    with pytest.raises(ImagePipelineError) as excinfo:
        resolve("https://site.test/empty", make_options(tmp_path), session)

    assert excinfo.value.code is ImageErrorCode.NO_IMAGE_FOUND


# ---------------------------------------------------------------------------
# download_one
# ---------------------------------------------------------------------------
def test_download_one_writes_openable_image(tmp_path: Path) -> None:
    payload = png_bytes(16, 12)
    session = FakeSession({"https://site.test/a.png": image_response(payload)})
    dest = tmp_path / "out" / "01.png"

    result = download_one("https://site.test/a.png", dest, make_options(tmp_path), session)

    assert result.ok is True, result.error
    assert result.skipped is False
    assert result.path is not None and result.path.is_file()
    assert result.bytes == len(payload)
    assert (result.width, result.height) == (16, 12)
    with Image.open(result.path) as image:
        assert image.size == (16, 12)


def test_download_one_content_length_mismatch_fails(tmp_path: Path) -> None:
    payload = png_bytes()
    broken = image_response(payload, headers={"content-length": str(len(payload) + 500)})
    session = FakeSession({"https://site.test/a.png": broken})

    result = download_one("https://site.test/a.png", tmp_path / "out" / "01.png", make_options(tmp_path), session)

    assert result.ok is False
    assert result.error_code == ImageErrorCode.CONTENT_LENGTH_MISMATCH.value
    assert "Content-Length" in result.error
    assert not (tmp_path / "out" / "01.png").exists(), "失败的下载不能留下半成品"


def test_download_one_rejects_non_image_payload(tmp_path: Path) -> None:
    fake = FakeResponse(
        content=b"<html>not an image</html>",
        headers={"content-type": "image/png"},
    )
    session = FakeSession({"https://site.test/a.png": fake})

    result = download_one("https://site.test/a.png", tmp_path / "out" / "01.png", make_options(tmp_path), session)

    assert result.ok is False
    assert result.error_code == ImageErrorCode.NOT_AN_IMAGE.value


def test_download_one_applies_min_size_filter(tmp_path: Path) -> None:
    session = FakeSession({"https://site.test/small.png": image_response(png_bytes(8, 8))})
    options = make_options(tmp_path, min_width=100, min_height=100)

    result = download_one("https://site.test/small.png", tmp_path / "out" / "01.png", options, session)

    assert result.ok is False
    assert result.error_code == ImageErrorCode.TOO_SMALL.value
    assert not (tmp_path / "out" / "01.png").exists()


def test_download_one_skips_same_url_without_http(tmp_path: Path) -> None:
    payload = png_bytes()
    session = FakeSession({"https://site.test/a.png": image_response(payload)})
    options = make_options(tmp_path)
    history = ImageHistory(options.history_file)

    first = download_one(
        "https://site.test/a.png", tmp_path / "out" / "01.png", options, session, history=history
    )
    calls_after_first = len(session.calls)
    second = download_one(
        "https://site.test/a.png", tmp_path / "out" / "02.png", options, session, history=history
    )

    assert first.ok and not first.skipped
    assert second.ok and second.skipped
    assert second.path == first.path
    assert len(session.calls) == calls_after_first, "同 URL 去重不应该再发请求"


def test_download_one_skips_same_content_from_different_url(tmp_path: Path) -> None:
    payload = png_bytes(color=(0, 0, 255))
    session = FakeSession(
        {
            "https://site.test/a.png": image_response(payload),
            "https://mirror.test/a-copy.png": image_response(payload),
        }
    )
    options = make_options(tmp_path)
    history = ImageHistory(options.history_file)

    first = download_one(
        "https://site.test/a.png", tmp_path / "out" / "01.png", options, session, history=history
    )
    second = download_one(
        "https://mirror.test/a-copy.png", tmp_path / "out" / "02.png", options, session, history=history
    )

    assert first.ok and not first.skipped
    assert second.ok and second.skipped, "同内容不同 URL 必须去重"
    assert second.path == first.path
    assert not (tmp_path / "out" / "02.png").exists(), "去重后不能留重复文件"


# ---------------------------------------------------------------------------
# 缺陷 2：历史命中时的语义（旧实现会静默忽略 --out）
# ---------------------------------------------------------------------------
def test_history_hit_in_same_output_dir_is_skipped(tmp_path: Path) -> None:
    """命中且旧文件就在本次 output_dir 内 → skipped=True，且不再发请求。"""
    payload = png_bytes()
    session = FakeSession({"https://site.test/a.png": image_response(payload)})
    options = make_options(tmp_path)
    history = ImageHistory(options.history_file)

    first = download_one(
        "https://site.test/a.png", tmp_path / "out" / "01.png", options, session, history=history
    )
    calls_after_first = len(session.calls)
    second = download_one(
        "https://site.test/a.png", tmp_path / "out" / "02.png", options, session, history=history
    )

    assert first.ok and not first.skipped
    assert second.ok
    assert second.skipped is True
    assert second.reason == "history-same-dir"
    assert second.path == first.path
    assert len(session.calls) == calls_after_first, "同目录命中不应再发请求"
    assert not (tmp_path / "out" / "02.png").exists()


def test_history_hit_in_other_output_dir_lands_in_new_dir(tmp_path: Path) -> None:
    """命中但旧文件在**另一个**目录 → 必须落到本次 --out，不能静默返回旧路径。"""
    payload = png_bytes(color=(0, 128, 0))
    session = FakeSession({"https://site.test/a.png": image_response(payload)})
    first_options = make_options(tmp_path)
    history = ImageHistory(first_options.history_file)
    first = download_one(
        "https://site.test/a.png",
        tmp_path / "out_a" / "01.png",
        first_options,
        session,
        history=history,
    )
    assert first.ok and first.path is not None

    # 第二次：不同 output_dir（模拟用户换了 --out）
    other = ImageOptions(
        output_dir=tmp_path / "out_b",
        history_file=first_options.history_file,
        retries=1,
        timeout=5.0,
    ).normalized()
    new_dir = other.output_dir
    unreachable = FakeSession({})  # 一旦发请求就会抛 ConnectionError
    second = download_one(
        "https://site.test/a.png",
        new_dir / "01.png",
        other,
        unreachable,
        history=history,
    )

    assert second.ok is True, second.error
    assert second.skipped is False, "换了目录就不能再说'跳过'"
    assert second.reason == "copied-from-history"
    assert second.path is not None
    assert second.path.parent == new_dir, f"产物必须落在本次 --out 内：{second.path}"
    assert second.path.is_file()
    assert second.path.read_bytes() == payload
    assert unreachable.calls == [], "同 URL 换目录应复制文件而不是重新下载"


def test_history_hit_but_file_deleted_redownloads(tmp_path: Path) -> None:
    """命中但旧文件已被删 → 必须重新下载（不能返回不存在的路径）。"""
    payload = png_bytes(color=(0, 0, 128))
    session = FakeSession({"https://site.test/a.png": image_response(payload)})
    options = make_options(tmp_path)
    history = ImageHistory(options.history_file)

    first = download_one(
        "https://site.test/a.png", tmp_path / "out" / "01.png", options, session, history=history
    )
    assert first.ok and first.path is not None
    first.path.unlink()
    calls_before = len(session.calls)

    second = download_one(
        "https://site.test/a.png", tmp_path / "out" / "02.png", options, session, history=history
    )

    assert second.ok is True, second.error
    assert second.skipped is False
    assert second.reason == "downloaded"
    assert second.path is not None and second.path.is_file()
    assert len(session.calls) > calls_before, "文件已删时必须重新请求"


def test_download_one_retries_then_succeeds(tmp_path: Path) -> None:
    class FlakySession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def get(self, url: str, **kwargs):  # noqa: ANN003, ANN201
            self.attempts += 1
            if self.attempts == 1:
                return FakeResponse(content=b"", headers={}, status_code=503)
            return image_response(png_bytes())

    options = make_options(tmp_path, retries=3)
    result = download_one("https://site.test/a.png", tmp_path / "out" / "01.png", options, FlakySession())

    assert result.ok is True, result.error
    assert result.attempts == 2


# ---------------------------------------------------------------------------
# run_batch
# ---------------------------------------------------------------------------
def test_run_batch_single_failure_does_not_stop_others(tmp_path: Path) -> None:
    session = FakeSession(
        {
            "https://s.test/a.png": image_response(png_bytes(color=(1, 1, 1))),
            "https://s.test/b.png": FakeResponse(content=b"gone", headers={}, status_code=404),
            "https://s.test/c.png": image_response(png_bytes(color=(2, 2, 2))),
        }
    )
    options = make_options(tmp_path, concurrency=3)

    batch = run_batch(
        ["https://s.test/a.png", "https://s.test/b.png", "https://s.test/c.png"],
        options,
        session=session,
    )

    assert isinstance(batch, ImageBatchResult)
    assert len(batch.downloaded) == 2
    assert len(batch.failed) == 1
    assert batch.failed[0].error_code == ImageErrorCode.HTTP.value
    assert all(path.is_file() for path in batch.files)
    assert batch.primary_path() is not None


def test_run_batch_per_link_folder_names_files(tmp_path: Path) -> None:
    html = '<html><body><img src="a.png"><img src="b.png"></body></html>'
    session = FakeSession(
        {
            "https://site.test/gallery/index.html": html_response(html, "https://site.test/gallery/index.html"),
            "https://site.test/gallery/a.png": image_response(png_bytes(color=(3, 3, 3))),
            "https://site.test/gallery/b.png": image_response(png_bytes(color=(4, 4, 4))),
        }
    )
    options = make_options(tmp_path, per_link_folder=True)

    batch = run_batch(["https://site.test/gallery/index.html"], options, session=session)

    assert len(batch.directories) == 1
    folder = batch.directories[0]
    assert folder.name == "site.test_gallery"
    assert sorted(path.name for path in folder.iterdir()) == ["01.png", "02.png"]
    assert batch.primary_path() == folder


def test_run_batch_flat_naming_uses_title_prefix(tmp_path: Path) -> None:
    session = FakeSession({"https://s.test/pic.png": image_response(png_bytes())})
    options = make_options(tmp_path, per_link_folder=False)

    batch = run_batch(["https://s.test/pic.png"], options, session=session)

    assert [path.name for path in batch.files] == ["pic_01.png"]
    assert batch.directories == []


def test_run_batch_reports_progress(tmp_path: Path) -> None:
    session = FakeSession(
        {
            "https://s.test/a.png": image_response(png_bytes(color=(5, 5, 5))),
            "https://s.test/b.png": image_response(png_bytes(color=(6, 6, 6))),
        }
    )
    events: list[tuple[int, int, str]] = []

    run_batch(
        ["https://s.test/a.png", "https://s.test/b.png"],
        make_options(tmp_path, concurrency=2),
        lambda event: events.append((event.done, event.total, event.stage)),
        session=session,
    )

    assert events, "必须收到进度回调"
    assert any(stage == "resolving" for _done, _total, stage in events)
    assert (2, 2, "downloading") in events


def test_run_batch_survives_page_parse_failure(tmp_path: Path) -> None:
    session = FakeSession(
        {
            "https://s.test/empty": html_response("<html>没有图</html>", "https://s.test/empty"),
            "https://s.test/a.png": image_response(png_bytes()),
        }
    )

    batch = run_batch(["https://s.test/empty", "https://s.test/a.png"], make_options(tmp_path), session=session)

    assert len(batch.downloaded) == 1, "解析失败的链接不能拖垮其它链接"
    assert len(batch.failed) == 1
    assert batch.failed[0].error_code == ImageErrorCode.NO_IMAGE_FOUND.value
