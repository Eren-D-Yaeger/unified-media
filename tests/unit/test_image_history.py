"""单元测试：图片下载历史（JSON 原子写 + 去重索引）。

覆盖：写入/重载 · 原子写不留临时文件 · 文件被删后自愈 · hash 反查 ·
损坏 JSON 不抛异常 · 默认路径跟随 ``UNIFIEDMEDIA_HOME``。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.image_history import (
    HISTORY_VERSION,
    ImageHistory,
    default_history_path,
)

pytestmark = pytest.mark.unit


def _png(tmp_path: Path, name: str = "a.png") -> Path:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return path


def test_record_save_and_reload(tmp_path: Path) -> None:
    archive = tmp_path / "history" / "images.json"
    image = _png(tmp_path)

    history = ImageHistory(archive)
    history.record("https://s.test/a.png", image, size=image.stat().st_size, sha256="a" * 64)
    assert history.save() is True

    reloaded = ImageHistory(archive)

    assert reloaded.has_url("https://s.test/a.png") is True
    assert reloaded.path_for("https://s.test/a.png") == image
    assert reloaded.has_hash("a" * 64) is True
    assert reloaded.path_for_hash("a" * 64) == image
    assert len(reloaded) == 1


def test_saved_payload_has_version_and_no_temp_file(tmp_path: Path) -> None:
    import json

    archive = tmp_path / "history" / "images.json"
    image = _png(tmp_path)
    history = ImageHistory(archive)
    history.record("https://s.test/a.png", image, 12, "b" * 64)
    assert history.save() is True

    data = json.loads(archive.read_text(encoding="utf-8"))
    assert data["version"] == HISTORY_VERSION
    assert "https://s.test/a.png" in data["entries"]
    assert data["entries"]["https://s.test/a.png"]["bytes"] == 12
    assert not list(archive.parent.glob("*.tmp")), "原子写不能留下临时文件"


def test_deleted_file_self_heals(tmp_path: Path) -> None:
    archive = tmp_path / "history" / "images.json"
    image = _png(tmp_path)
    history = ImageHistory(archive)
    history.record("https://s.test/a.png", image, 1, "c" * 64)

    image.unlink()

    assert history.has_url("https://s.test/a.png") is False
    assert history.path_for("https://s.test/a.png") is None
    assert history.has_hash("c" * 64) is False, "文件没了，hash 索引也必须失效"


def test_corrupt_json_is_tolerated(tmp_path: Path) -> None:
    archive = tmp_path / "images.json"
    archive.write_text("{ 这不是 JSON", encoding="utf-8")

    history = ImageHistory(archive)

    assert len(history) == 0
    assert history.has_url("https://s.test/a.png") is False


def test_missing_file_is_empty_history(tmp_path: Path) -> None:
    assert len(ImageHistory(tmp_path / "nope" / "images.json")) == 0


def test_default_path_follows_env_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNIFIEDMEDIA_HOME", str(tmp_path / "envhome"))

    resolved = default_history_path()

    assert resolved.name == "images.json"
    assert resolved.parent.name == "history"
    assert str(tmp_path) in str(resolved)
