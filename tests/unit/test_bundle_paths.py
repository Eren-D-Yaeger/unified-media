"""缺陷 1 的路径解析契约：随包模型目录 / AI 运行时的多级回退。

为什么单独锁住：打包态（PyInstaller onedir）里 ``project_root()`` 只能落到
``_internal``，而随包分发的 ``models`` 与 ``.venv_ai`` 是放在 **exe 同级** 的。
解析顺序一旦回归，打包版就会重新变成"找不到模型目录 / 把 exe 自己当解释器"。

这里不启动任何子进程，只验证 :func:`app.bootstrap.paths.models_dir` /
:func:`app.bootstrap.paths.ai_python` 的解析顺序与失败提示。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.bootstrap import paths as app_paths

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉会影响解析的环境变量，并把 LOCALAPPDATA 指到临时目录。"""
    for name in (
        app_paths.ENV_MODELS_DIR,
        app_paths.ENV_AI_PYTHON,
        app_paths.ENV_HOME,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))


@pytest.fixture()
def no_source_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把"源码态项目根"回退指向空目录。

    默认情况下最后一级回退是本仓库的 ``models`` / ``.venv_ai``（真实存在）；
    要验证"全都找不到"的提示就必须先把这一级摘掉。
    """
    empty = tmp_path / "no_source_root"
    empty.mkdir()
    monkeypatch.setattr(app_paths, "source_project_root", lambda: empty)
    return empty


def _make_models(root: Path) -> Path:
    models = root / "models"
    (models / "small").mkdir(parents=True)
    (models / "small" / "model.bin").write_bytes(b"x")
    (models / "translate" / "zh_en").mkdir(parents=True)
    return models


def _make_python(root: Path) -> Path:
    python = root / ".venv_ai" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"MZ")
    return python


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def test_models_dir_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = tmp_path / "install"
    install.mkdir()
    _make_models(install)  # exe 同级也有，但环境变量优先
    env_models = _make_models(tmp_path / "custom")
    monkeypatch.setenv(app_paths.ENV_MODELS_DIR, str(env_models))

    resolved = app_paths.models_dir(install=install)

    assert resolved.found is True
    assert resolved.path == env_models.resolve()
    assert resolved.source.startswith("env:")


def test_models_dir_uses_settings_value(tmp_path: Path) -> None:
    install = tmp_path / "install"
    install.mkdir()
    configured = _make_models(tmp_path / "configured")

    resolved = app_paths.models_dir({"ai_models_dir": str(configured)}, install=install)

    assert resolved.path == configured.resolve()
    assert resolved.source == "settings:ai_models_dir"


def test_models_dir_falls_back_to_exe_sibling(tmp_path: Path) -> None:
    """打包态真实形态：``<exe目录>\\models``。"""
    install = tmp_path / "dist" / "UnifiedMedia"
    install.mkdir(parents=True)
    models = _make_models(install)

    resolved = app_paths.models_dir(install=install)

    assert resolved.path == models.resolve()
    assert resolved.source == "exe目录/models"


def test_models_dir_falls_back_to_exe_parent(tmp_path: Path) -> None:
    """另一种分发形态：``<exe目录>\\..\\models``（exe 在子目录里）。"""
    bundle = tmp_path / "pkg"
    install = bundle / "UnifiedMedia"
    install.mkdir(parents=True)
    models = _make_models(bundle)

    resolved = app_paths.models_dir(install=install)

    assert resolved.path == models.resolve()
    assert resolved.source == "exe目录/../models"


def test_models_dir_missing_gives_actionable_hint(
    tmp_path: Path, no_source_fallback: Path
) -> None:
    install = tmp_path / "nowhere"
    install.mkdir()

    resolved = app_paths.models_dir(install=install)

    assert resolved.found is False
    assert resolved.path is None
    assert "models" in resolved.hint
    assert app_paths.ENV_MODELS_DIR in resolved.hint
    assert resolved.candidates, "必须保留全部候选，便于排查"
    assert "未找到" in resolved.describe()


# ---------------------------------------------------------------------------
# AI 运行时
# ---------------------------------------------------------------------------
def test_ai_python_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = tmp_path / "install"
    install.mkdir()
    _make_python(install)
    custom = tmp_path / "custom_venv" / "python.exe"
    custom.parent.mkdir(parents=True)
    custom.write_bytes(b"MZ")
    monkeypatch.setenv(app_paths.ENV_AI_PYTHON, str(custom))

    resolved = app_paths.ai_python(install=install)

    assert resolved.path == custom.resolve()
    assert resolved.source.startswith("env:")


def test_ai_python_falls_back_to_exe_sibling_venv_ai(tmp_path: Path) -> None:
    install = tmp_path / "dist" / "UnifiedMedia"
    install.mkdir(parents=True)
    expected = _make_python(install)

    resolved = app_paths.ai_python(install=install)

    assert resolved.path == expected.resolve()
    assert resolved.source == "exe目录/.venv_ai/Scripts/python.exe"


def test_ai_python_never_returns_current_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_source_fallback: Path
) -> None:
    """把当前解释器路径塞进环境变量也必须被拒绝（防"打包版启动自己"）。"""
    install = tmp_path / "install"
    install.mkdir()
    monkeypatch.setenv(app_paths.ENV_AI_PYTHON, sys.executable)

    resolved = app_paths.ai_python(install=install)

    assert resolved.found is False
    assert resolved.path is None
    assert ".venv_ai" in resolved.hint


def test_ai_python_reports_hint_when_missing(
    tmp_path: Path, no_source_fallback: Path
) -> None:
    install = tmp_path / "install"
    install.mkdir()

    resolved = app_paths.ai_python(install=install)

    assert resolved.found is False
    assert app_paths.ENV_AI_PYTHON in resolved.hint
    assert "python.exe" in resolved.hint


# ---------------------------------------------------------------------------
# 安装根 / 子进程根
# ---------------------------------------------------------------------------
def test_source_mode_install_root_is_repo_root() -> None:
    root = app_paths.install_root()

    assert (root / "app" / "bootstrap" / "paths.py").is_file()
    assert app_paths.is_frozen() is False
    assert app_paths.worker_root() == app_paths.source_project_root()
