"""单元测试：数据目录解析（app.bootstrap.paths）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.bootstrap.paths import (
    ENV_HOME,
    AppPaths,
    default_home,
    resolve_paths,
    resolve_paths_ensured,
)

pytestmark = pytest.mark.unit


def test_resolve_paths_explicit_home(tmp_path: Path) -> None:
    """显式传入的 home 优先于一切默认值，并被规范化为绝对路径。"""
    paths = resolve_paths(tmp_path / "explicit")

    assert paths.home == (tmp_path / "explicit").resolve()
    assert paths.config_dir == paths.home / "config"
    assert paths.logs_dir == paths.home / "logs"
    assert paths.library_dir == paths.home / "library"
    assert paths.history_dir == paths.home / "history"
    assert paths.cache_dir == paths.home / "cache"


def test_resolve_paths_env_override(isolated_home: Path) -> None:
    """UNIFIEDMEDIA_HOME 覆盖默认位置。"""
    paths = resolve_paths()

    assert paths.home == isolated_home.resolve()
    assert paths.settings_file == isolated_home.resolve() / "config" / "settings.json"
    assert paths.log_file == isolated_home.resolve() / "logs" / "unifiedmedia.log"


def test_default_home_uses_localappdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """有 LOCALAPPDATA 时默认落在 %LOCALAPPDATA%\\UnifiedMedia。"""
    monkeypatch.delenv(ENV_HOME, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    assert default_home() == tmp_path / "localappdata" / "UnifiedMedia"


def test_default_home_falls_back_to_user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """LOCALAPPDATA 不可用时回落到用户目录。"""
    monkeypatch.delenv(ENV_HOME, raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert default_home() == Path.home() / ".unifiedmedia"


def test_ensure_creates_all_directories(tmp_path: Path) -> None:
    """ensure() 建出全部目录且幂等。"""
    paths = resolve_paths(tmp_path / "ensure")
    assert not paths.home.exists()

    paths.ensure()
    for directory in paths.directories():
        assert directory.is_dir(), directory

    paths.ensure()  # 幂等，不抛异常


def test_resolve_paths_ensured_returns_created_dirs(tmp_path: Path) -> None:
    paths = resolve_paths_ensured(tmp_path / "ensured")

    assert isinstance(paths, AppPaths)
    assert paths.config_dir.is_dir()
    assert paths.download_history_file.parent.is_dir()


def test_derived_files_live_under_expected_dirs(tmp_path: Path) -> None:
    """派生文件路径必须落在对应子目录内，不能散落到 home 根。"""
    paths = resolve_paths(tmp_path / "derived")

    assert paths.settings_file.parent == paths.config_dir
    assert paths.log_file.parent == paths.logs_dir
    assert paths.library_index_file.parent == paths.library_dir
    assert paths.download_history_file.parent == paths.history_dir
    assert paths.subs_cache_dir.parent == paths.cache_dir


def test_app_paths_is_frozen(tmp_path: Path) -> None:
    """AppPaths 不可变，避免"改了 home 却没改子路径"的错位。"""
    paths = resolve_paths(tmp_path)

    with pytest.raises(Exception):
        paths.home = tmp_path / "other"  # type: ignore[misc]


def test_as_summary_contains_all_roots(tmp_path: Path) -> None:
    summary = resolve_paths(tmp_path).as_summary()

    assert set(summary) == {"home", "config", "logs", "library", "history", "cache"}
    assert all(value for value in summary.values())
