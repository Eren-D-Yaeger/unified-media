"""1.6.0：spec 必须真的带上新依赖（打包版可用性，不是"装没装都能过"）。

为什么用静态断言而不是跑一遍 PyInstaller：``Analysis`` 依赖 PyInstaller 注入的
全局（``SPECPATH`` / ``Analysis`` / ``PYZ`` …），在 pytest 里执行整个 spec 等于
跑一次构建。这里只锁两件事：

1. spec 源码里确实调了 ``collect_submodules("gallery_dl")`` 并把结果并进
   ``hiddenimports``，同时 ``socks`` 也在里面；
2. ``collect_submodules("gallery_dl")`` 在当前环境里能列出 Instagram 提取器
   ——否则"加了 collect_submodules"只是一句空话（子模块名拼错/包没装都会空）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SPEC = Path(__file__).resolve().parents[2] / "build" / "UnifiedMedia.spec"


def _spec_source() -> str:
    return SPEC.read_text(encoding="utf-8")


def test_spec_collects_gallery_dl_submodules() -> None:
    """spec 里必须出现 ``collect_submodules("gallery_dl")``，且结果并入 hiddenimports。"""
    source = _spec_source()
    tree = ast.parse(source)

    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "collect_submodules"
    ]
    assert calls, "spec 里没有 collect_submodules(...)：gallery_dl 的动态 extractor 收不进来"
    targets = [
        arg.value
        for call in calls
        for arg in call.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    ]
    assert "gallery_dl" in targets, f"collect_submodules 的目标不是 gallery_dl：{targets}"
    assert "hiddenimports += gallery_modules" in source, "collect_submodules 的结果没有并进 hiddenimports"


def test_spec_adds_pysocks() -> None:
    """``socks``（PySocks）必须在 hiddenimports 里（yt-dlp 走 socks5:// 需要）。"""
    source = _spec_source()

    assert 'hiddenimports += ["socks"]' in source, "spec 没把 socks 加进 hiddenimports"


def test_gallery_dl_instagram_extractor_is_discoverable() -> None:
    """``collect_submodules`` 真的能列出 Instagram 提取器（不是空列表/拼错名字）。"""
    hooks = pytest.importorskip(
        "PyInstaller.utils.hooks", reason="只有打包环境装了 PyInstaller"
    )

    modules = hooks.collect_submodules("gallery_dl")

    assert modules, "collect_submodules('gallery_dl') 返回空列表"
    assert "gallery_dl.extractor.instagram" in modules, (
        "gallery-dl 的 Instagram 提取器不在收集结果里，打包版扫 Instagram 会报 extractor 不存在"
    )
