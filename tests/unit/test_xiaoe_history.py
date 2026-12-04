"""小鹅通下载历史：三态判重 / 原子写 / 损坏自愈（纯逻辑，无网络）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.downloader.xiaoe_history import (
    HISTORY_FILE_NAME,
    XiaoeHistory,
    default_history_path,
)

pytestmark = pytest.mark.unit


def test_default_path_is_under_history_dir(isolated_home: Path) -> None:
    path = default_history_path()
    assert path.name == HISTORY_FILE_NAME == "xiaoe_history.json"
    assert path.parent.name == "history"
    assert str(isolated_home) in str(path)


def test_record_and_lookup_three_states(tmp_path: Path) -> None:
    history = XiaoeHistory(tmp_path / "xiaoe_history.json")
    media = tmp_path / "课程" / "01.第1讲.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x" * 128)

    # ① 无记录
    assert history.lookup("v_9") is None
    # ② 记录存在且文件在
    history.record("v_9", media)
    assert history.has("v_9") is True
    assert history.lookup("v_9") == media
    # ③ 文件被手工删除 → 记录自愈失效
    media.unlink()
    assert history.lookup("v_9") is None
    assert len(history) == 0


def test_record_stores_expected_fields(tmp_path: Path) -> None:
    path = tmp_path / "xiaoe_history.json"
    history = XiaoeHistory(path)
    media = tmp_path / "a.mp4"
    media.write_bytes(b"0123456789")
    history.record("v_1", media)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    entry = payload["entries"]["v_1"]
    assert entry["file"] == "a.mp4"
    assert entry["folder"] == str(tmp_path)
    assert entry["size"] == 10                     # 自动补文件大小
    assert "at" in entry


def test_save_is_atomic_and_leaves_no_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "xiaoe_history.json"
    history = XiaoeHistory(path)
    media = tmp_path / "b.mp4"
    media.write_bytes(b"x")
    history.record("v_2", media)

    assert path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []
    reloaded = XiaoeHistory(path)
    assert reloaded.lookup("v_2") == media


def test_corrupt_file_is_treated_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "xiaoe_history.json"
    path.write_text("{not json", encoding="utf-8")
    history = XiaoeHistory(path)
    assert len(history) == 0
    media = tmp_path / "c.mp4"
    media.write_bytes(b"x")
    history.record("v_3", media)
    assert history.has("v_3")


def test_autosave_can_be_disabled(tmp_path: Path) -> None:
    path = tmp_path / "xiaoe_history.json"
    history = XiaoeHistory(path, autosave=False)
    media = tmp_path / "d.mp4"
    media.write_bytes(b"x")
    history.record("v_4", media)
    assert not path.exists()
    assert history.save() is True
    assert path.exists()


def test_empty_resource_id_is_ignored(tmp_path: Path) -> None:
    history = XiaoeHistory(tmp_path / "xiaoe_history.json")
    history.record("", tmp_path / "x.mp4")
    assert len(history) == 0
    assert history.lookup("") is None


def test_entries_export(tmp_path: Path) -> None:
    history = XiaoeHistory(tmp_path / "xiaoe_history.json")
    media = tmp_path / "e.mp4"
    media.write_bytes(b"x")
    history.record("v_5", media)
    entries = history.entries()
    assert entries and entries[0]["resource_id"] == "v_5"
