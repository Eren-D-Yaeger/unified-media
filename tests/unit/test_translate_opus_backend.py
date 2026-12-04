"""本地 opus-mt 后端（``OpusMtBackend`` / ``SubprocessOpusBackend``）单测。

**全程离线、不加载模型**：只用空文件搭出目录结构，依赖模块用假模块顶替
（``ctranslate2`` / ``sentencepiece`` 真的加载会引入几十秒启动与真实权重）。

重点验证"缺什么就说什么"：opus 与 Argos 的目录命名 / 必需文件完全不同，
报错清单必须按 opus 的口径给（``opus_en_zh``），不能拿 Argos 的 ``en_zh`` 糊弄。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from app.services.player import translate_backend as tb
from app.services.player import translation_service as ts
from app.services.player.translate_backend import (
    BACKEND_OPUS,
    OPUS_REQUIRED_FILES,
    OpusMtBackend,
    SubprocessOpusBackend,
    TranslateUnavailable,
    opus_pair_dir,
    select_backend,
)

PAIR = "opus_zh_en"


def _make_pair(root: Path, name: str = PAIR, *, skip: str | None = None) -> Path:
    """搭一个 opus 语言对目录（空文件即可，**不加载模型**）。"""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    for filename in OPUS_REQUIRED_FILES:
        if filename == skip:
            continue
        (directory / filename).write_bytes(b"")
    return directory


@pytest.fixture
def stub_ml_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """顶替 ctranslate2 / sentencepiece，避免真的 import 与加载。"""
    for name in ("ctranslate2", "sentencepiece"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))


# ---------------------------------------------------------------------------
# 目录命名
# ---------------------------------------------------------------------------
def test_opus_pair_dir_naming() -> None:
    """``opus_en_zh`` 形式（与 Argos 的 ``en_zh`` 并存、互不覆盖）。"""
    assert opus_pair_dir(Path("models"), "en", "zh").name == "opus_en_zh"
    assert opus_pair_dir(Path("models"), "zh", "en").name == "opus_zh_en"


def test_opus_pair_dir_normalizes_language_codes() -> None:
    """``zh-CN`` / ``zh-hans`` 归一成 ``zh``（否则找不到目录）。"""
    assert opus_pair_dir(Path("models"), "zh-CN", "en").name == "opus_zh_en"


# ---------------------------------------------------------------------------
# 缺目录 → 可读原因（含期望路径 + 已装清单）
# ---------------------------------------------------------------------------
def test_probe_missing_directory_reports_path(tmp_path: Path) -> None:
    availability = OpusMtBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert "opus_zh_en" in availability.reason
    assert str(tmp_path / "opus_zh_en") in availability.reason  # 期望路径
    assert "还没有安装任何 opus 模型" in availability.reason


def test_probe_missing_directory_lists_installed_pairs(tmp_path: Path) -> None:
    """已装别的方向时必须列出来，否则用户以为"一个都没装"。"""
    _make_pair(tmp_path, "opus_en_zh")

    availability = OpusMtBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert "已安装的 opus 模型" in availability.reason
    assert "opus_en_zh" in availability.reason


def test_installed_opus_pairs_ignores_argos_and_incomplete_dirs(tmp_path: Path) -> None:
    _make_pair(tmp_path, "opus_en_zh")
    # 半截目录不算可用
    (tmp_path / "opus_ja_zh").mkdir()
    (tmp_path / "opus_ja_zh" / "model.bin").write_bytes(b"")
    # Argos 布局不该被算成 opus
    argos = tmp_path / "zh_en"
    (argos / "model").mkdir(parents=True)
    (argos / "model" / "model.bin").write_bytes(b"")
    (argos / "sentencepiece.model").write_bytes(b"")

    assert tb.installed_opus_pairs(tmp_path) == ("opus_en_zh",)


def test_subprocess_opus_probe_missing_directory(tmp_path: Path) -> None:
    """子进程版同样要按 opus 口径报错（它不 import ctranslate2，所以能直接测）。"""
    availability = SubprocessOpusBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert "opus_zh_en" in availability.reason
    assert "还没有安装任何 opus 模型" in availability.reason


# ---------------------------------------------------------------------------
# 目录存在但缺文件 → 说清缺哪个
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("missing", ["model.bin", "source.spm", "target.spm", "config.json"])
def test_probe_reports_missing_file(
    tmp_path: Path, stub_ml_deps: None, missing: str
) -> None:
    _make_pair(tmp_path, skip=missing)

    availability = OpusMtBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert missing in availability.reason
    assert "不完整" in availability.reason


def test_subprocess_probe_reports_missing_file(tmp_path: Path) -> None:
    _make_pair(tmp_path, skip="source.spm")

    availability = SubprocessOpusBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert "source.spm" in availability.reason


# ---------------------------------------------------------------------------
# 文件齐全 → available=True（**不加载模型**）
# ---------------------------------------------------------------------------
def test_probe_available_when_all_files_present(tmp_path: Path, stub_ml_deps: None) -> None:
    _make_pair(tmp_path)

    availability = OpusMtBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is True
    assert availability.model_dir == tmp_path / PAIR


def test_probe_reports_missing_dependency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """文件齐全但主进程没有 ctranslate2 → 说"缺依赖"并指向 opus-subprocess。"""
    _make_pair(tmp_path)
    for name in ("ctranslate2", "sentencepiece"):
        monkeypatch.setitem(sys.modules, name, None)

    availability = OpusMtBackend(models_root=tmp_path).probe("zh", "en")

    assert availability.available is False
    assert "依赖" in availability.reason
    assert "opus-subprocess" in availability.reason


def test_probe_honours_requested_direction(tmp_path: Path, stub_ml_deps: None) -> None:
    """装的是 zh→en，问 en→zh 必须说没有（绝不拿反方向顶替）。"""
    _make_pair(tmp_path, "opus_zh_en")

    availability = OpusMtBackend(models_root=tmp_path).probe("en", "zh")

    assert availability.available is False
    assert "opus_en_zh" in availability.reason


# ---------------------------------------------------------------------------
# 接进选择链
# ---------------------------------------------------------------------------
def test_select_backend_opus_reports_readable_error(tmp_path: Path) -> None:
    selection = select_backend("opus", models_root=tmp_path)

    assert selection.backend == BACKEND_OPUS
    assert selection.availability.available is False
    assert "opus_zh_en" in selection.availability.reason
    assert "还没有安装任何 opus 模型" in selection.availability.reason
    # 两种执行方式都试过，回退链留痕
    assert any("opus" in note for note in selection.notes)


def test_require_opus_pair_lists_installed_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """语言对校验：装的是 zh→en，要 en→zh 时**一次说清**缺什么、已装什么。"""
    monkeypatch.setattr(ts, "installed_opus_pairs", lambda *a, **k: ("opus_zh_en",))

    with pytest.raises(TranslateUnavailable) as excinfo:
        ts._require_opus_pair(OpusMtBackend(models_root=tmp_path), "en", "zh")

    message = str(excinfo.value)
    assert "opus_en_zh" in message
    assert "opus_zh_en" in message  # 已装清单
    assert "探测详情" in message


def test_translation_service_create_rejects_unavailable_opus(tmp_path: Path) -> None:
    """opus 没装好时，create() 直接抛可读错误，而不是跑完再报"每条都失败"。"""
    with pytest.raises(TranslateUnavailable) as excinfo:
        ts.TranslationService.create(backend="opus", models_root=tmp_path)

    message = str(excinfo.value)
    assert "opus" in message
    assert "opus_zh_en" in message


def test_translation_service_create_builds_opus_backend(
    tmp_path: Path, stub_ml_deps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件齐全时应能建出 opus 服务（**不加载模型**，只探测文件）。"""
    _make_pair(tmp_path)
    # 强制走进程内路径：子进程版需要 AI 解释器，这里不依赖环境
    monkeypatch.setattr(
        tb,
        "_subprocess_opus_available",
        lambda root, src="zh", dst="en": tb.TranslateAvailability(
            tb.BACKEND_OPUS_SUBPROCESS, False, "测试中不启用子进程"
        ),
    )

    service = ts.TranslationService.create(backend="opus", models_root=tmp_path)

    assert service.backend_name == BACKEND_OPUS
    assert isinstance(service.backend, OpusMtBackend)
