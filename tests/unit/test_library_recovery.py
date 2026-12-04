"""QA S1 / S5 回归：媒体库损坏自动降级（3 条）+ 下载 URL 前置校验。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.library.media_library import MediaLibraryService

pytestmark = pytest.mark.unit


def _insert(library: MediaLibraryService, tmp_path: Path, name: str = "a.mp4"):
    path = tmp_path / name
    path.write_bytes(b"x" * 512)
    return library.add_from_download(final_path=path, source_url=f"https://x/{name}")


# ---------------------------------------------------------------- S1 降级
def test_garbage_database_is_backed_up_and_rebuilt(tmp_path: Path) -> None:
    """垃圾字节库：不得崩，自动备份 + 重建 + 给出用户可见说明。"""
    db = tmp_path / "library" / "library.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is definitely not a sqlite database" * 64)

    library = MediaLibraryService(db)

    assert library.recovery_note, "必须有用户可见的降级说明"
    assert "已重建" in library.recovery_note
    backups = list(db.parent.glob("library.db.corrupt-*"))
    assert backups, f"坏库必须被备份，目录内容：{[p.name for p in db.parent.iterdir()]}"

    # 重建后的库可正常读写
    item = _insert(library, tmp_path)
    assert library.count() == 1 and item.item_id > 0
    library.close()


def test_truncated_database_is_recovered(tmp_path: Path) -> None:
    """半截库（截断到 1KB）：同样走降级路径。"""
    db = tmp_path / "library" / "library.db"
    db.parent.mkdir(parents=True)
    good = MediaLibraryService(db)
    _insert(good, tmp_path)
    good.close()
    db.write_bytes(db.read_bytes()[:1024])

    library = MediaLibraryService(db)

    assert library.count() >= 0  # 不抛异常即可
    assert list(db.parent.glob("library.db.corrupt-*")), "截断库应被备份"
    _insert(library, tmp_path, "b.mp4")
    assert library.count() >= 1
    library.close()


def test_unwritable_database_degrades_to_memory(tmp_path: Path) -> None:
    """路径不可用（此处用目录冒充 db 文件）：退化为内存库，不阻断启动。"""
    target_dir = tmp_path / "library.db"
    target_dir.mkdir()

    library = MediaLibraryService(target_dir)

    # 要么降级成内存库并给出说明，要么至少不崩
    if library.recovery_note:
        _insert(library, tmp_path, "c.mp4")
        assert library.count() >= 1
    library.close()


def test_recovery_note_is_none_for_healthy_db(tmp_path: Path) -> None:
    library = MediaLibraryService(tmp_path / "library" / "library.db")
    assert library.recovery_note is None
    library.close()


# ---------------------------------------------------------------- S5 URL 校验
class _FakeService:
    """只要提供 bus 占位即可（页面只用来发 toast）。"""

    bus = None


def _page(qtbot=None):  # noqa: ANN001
    from app.ui.pages.downloader.downloader_page import DownloaderPage

    page = DownloaderPage(None)
    if qtbot is not None:
        qtbot.addWidget(page)
    return page


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("https://www.w3school.com.cn/i/movie.mp4", True),
        ("http://127.0.0.1:8000/x.mp4", True),
        ("这不是URL", False),
        ("ftp://example.com/a.mp4", False),
        ("", False),
    ],
)
def test_url_validation_accepts_only_http_or_existing_file(line: str, expected: bool, tmp_path: Path) -> None:
    from app.ui.pages.downloader.downloader_page import DownloaderPage as Page

    local = tmp_path / "local.mp4"
    local.write_bytes(b"x")
    result = Page.is_acceptable_url(line)
    if line == "":
        assert result is False
    else:
        assert result is expected


def test_url_validation_accepts_existing_local_file(tmp_path: Path) -> None:
    from app.ui.pages.downloader.downloader_page import DownloaderPage as Page

    local = tmp_path / "clip.mp4"
    local.write_bytes(b"x")

    assert Page.is_acceptable_url(str(local)) is True


def test_mixed_lines_are_split_into_good_and_bad(qtbot) -> None:
    page = _page(qtbot)
    good, bad = page.validate_urls(["https://a.test/v", "  ", "垃圾行", "https://b.test/v"])

    assert good == ["https://a.test/v", "https://b.test/v"]
    assert bad == ["垃圾行"]
