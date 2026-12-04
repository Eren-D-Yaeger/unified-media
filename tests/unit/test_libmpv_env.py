"""单元测试：libmpv DLL 定位与 PATH 注入（app.bootstrap.libmpv_env）。

守的是 `docs/ENVIRONMENT.md §7-1` 那条风险：
**python-mpv 若在 PATH 注入前被 import 就抛 OSError**。
所以这里用纯路径/环境变量断言，不真的去 import mpv（那是 V2 的冒烟任务）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.bootstrap import libmpv_env
from app.bootstrap.libmpv_env import (
    DLL_NAME,
    ENV_LIBMPV_DIR,
    bundled_root,
    candidate_dirs,
    find_libmpv,
    prepare_libmpv,
    prepared_dir,
    project_root,
    reset_for_tests,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset() -> None:
    reset_for_tests()
    yield
    reset_for_tests()


def _fake_dll(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    dll = directory / DLL_NAME
    dll.write_bytes(b"not a real dll")
    return dll


def test_project_root_points_to_repo(tmp_path: Path) -> None:
    """源码模式下 project_root 应是包含 app/ 的仓库根。"""
    root = project_root()

    assert (root / "app" / "main.py").is_file()
    assert (root / "pyproject.toml").is_file()


def test_bundled_root_is_project_root_in_source_mode() -> None:
    assert bundled_root() == project_root()


def test_real_dll_is_present_in_repo() -> None:
    """项目里确实带着 libmpv（环境工程师已补齐）——缺了要在 CI 里立刻发现。"""
    dll = project_root() / "lib" / "mpv" / DLL_NAME

    assert dll.is_file(), f"缺少 {dll}"
    assert dll.stat().st_size > 100 * 1024 * 1024, "libmpv-2.dll 体积异常，可能是占位文件"


def test_env_override_takes_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom-mpv"
    expected = _fake_dll(custom)
    monkeypatch.setenv(ENV_LIBMPV_DIR, str(custom))

    assert candidate_dirs()[0] == custom
    assert find_libmpv() == expected.resolve()


def test_candidate_dirs_are_deduplicated(tmp_path: Path) -> None:
    dirs = candidate_dirs()
    keys = [os.path.normcase(str(path)) for path in dirs]

    assert len(keys) == len(set(keys)), "候选目录必须去重"
    assert project_root() / "lib" / "mpv" in dirs


def test_prepare_injects_path_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "libmvp dir"  # 故意带空格，验证不会被拼接坏
    dll = _fake_dll(custom)
    monkeypatch.setenv(ENV_LIBMPV_DIR, str(custom))
    monkeypatch.setenv("PATH", r"C:\Windows\system32")

    first = prepare_libmpv()
    assert first == dll.resolve()
    assert os.environ["PATH"].startswith(str(custom))
    assert os.environ["PATH"].endswith(r"C:\Windows\system32")

    path_after_first = os.environ["PATH"]
    second = prepare_libmpv()

    assert second == first
    assert os.environ["PATH"] == path_after_first, "重复调用不得叠加 PATH 项"
    assert prepared_dir() == custom


def test_prepare_returns_none_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """找不到 DLL 时不抛异常，返回 None（GUI 仍应能启动，只是不能播放）。"""
    monkeypatch.setenv(ENV_LIBMPV_DIR, str(tmp_path / "nowhere"))
    monkeypatch.setattr(libmpv_env, "candidate_dirs", lambda: (tmp_path / "nowhere",))
    monkeypatch.setenv("PATH", r"C:\Windows\system32")

    assert prepare_libmpv() is None
    assert os.environ["PATH"] == r"C:\Windows\system32", "失败时不得改动 PATH"
    assert prepared_dir() is None


def test_prepare_required_raises_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(libmpv_env, "candidate_dirs", lambda: (tmp_path / "nowhere",))

    with pytest.raises(FileNotFoundError) as excinfo:
        prepare_libmpv(required=True)

    assert DLL_NAME in str(excinfo.value)


def test_module_does_not_import_qt_or_mpv() -> None:
    """本模块必须能在 mpv/Qt 都不可用时导入（它负责让 mpv 可用）。"""
    source = Path(libmpv_env.__file__).read_text(encoding="utf-8")
    import_lines = [
        line.strip()
        for line in source.splitlines()
        if line.strip().startswith(("import ", "from ")) and not line.strip().startswith(("import os", "import sys", "import logging", "from pathlib", "from __future__"))
    ]

    assert all("mpv" not in line or "libmpv_env" in line or "UNIFIEDMEDIA" in line for line in import_lines), import_lines
    assert "PySide6" not in source
