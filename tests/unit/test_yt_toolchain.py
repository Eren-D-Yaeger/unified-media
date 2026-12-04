"""YouTube 外部组件（Deno / PO Token）检测与降级提示（缺口 3）单元测试。

全部离线：``which`` / ``find_spec`` 都是注入的假函数，**不查真实 PATH、不联网、
不起子进程**。覆盖：
1. 有/无 deno 的判定；
2. 缺失时错误文案里补提示；
3. 组件齐全时**不多嘴**（错误原文一字不动）；
4. 检测只用元数据查找 + 结果缓存（不阻塞）。
"""

from __future__ import annotations

from app.services.downloader import yt_toolchain
from app.services.downloader.yt_toolchain import (
    ToolchainStatus,
    augment_youtube_error,
    degradation_marker,
    detect_toolchain,
    explain_download_error,
    reset_toolchain_cache,
)


def _status(*, deno: str = "", pot: str = "") -> ToolchainStatus:
    return ToolchainStatus(deno=deno, pot_provider=pot)


def test_detect_finds_deno_in_bundled_bin(tmp_path) -> None:
    """随包 ``bin\\deno.exe`` 存在即认定有（不必依赖 PATH）。"""
    media_bin = tmp_path / "bin"
    media_bin.mkdir()
    (media_bin / yt_toolchain.DENO_NAME).write_bytes(b"")

    found = yt_toolchain.find_deno(str(media_bin), which=lambda name: None)

    assert found.endswith(yt_toolchain.DENO_NAME)
    status = detect_toolchain(str(media_bin), which=lambda name: None, spec_finder=lambda name: None)
    assert status.deno_ok is True


def test_detect_reports_missing_deno_when_absent(tmp_path) -> None:
    """bin 里没有、PATH 上也没有 → 缺失，且提示里点名缺什么。"""
    found = yt_toolchain.find_deno(str(tmp_path), which=lambda name: None)
    assert found == ""

    status = detect_toolchain(
        str(tmp_path), which=lambda name: None, spec_finder=lambda name: None
    )
    assert status.deno_ok is False
    assert "deno" in status.missing()
    assert "Deno/PO Token" in status.hint()


def test_error_gets_hint_when_components_missing() -> None:
    """YouTube + 格式不可用 + 组件缺失 → 错误里必须出现可操作提示。"""
    error = "ERROR: [youtube] abc: Requested format is not available"
    text = augment_youtube_error(
        error, url="https://www.youtube.com/watch?v=abc", status=_status()
    )

    assert text.startswith(error)  # 原文保留，不吞原始错误
    assert "提示：" in text
    assert "Deno/PO Token" in text
    assert "deno" in text and "bgutil-ytdlp-pot-provider" in text


def test_error_untouched_when_components_present() -> None:
    """组件齐全 → 一句话都不许加（否则用户被无意义提示反复骚扰）。"""
    error = "ERROR: [youtube] abc: Requested format is not available"
    text = augment_youtube_error(
        error,
        url="https://www.youtube.com/watch?v=abc",
        status=_status(deno="/usr/bin/deno", pot="bgutil_ytdlp_pot_provider"),
    )
    assert text == error


def test_error_untouched_for_non_youtube_or_unrelated_errors() -> None:
    """非 YouTube 站点、或与格式无关的错误，都不补 YouTube 的话。"""
    bili = "ERROR: [BiliBili] BV1xx: HTTP Error 412"
    assert augment_youtube_error(bili, url="https://www.bilibili.com/video/BV1xx", status=_status()) == bili

    youtube_other = "ERROR: [youtube] abc: Unable to download webpage: timeout"
    assert (
        augment_youtube_error(
            youtube_other, url="https://youtu.be/abc", status=_status()
        )
        == youtube_other
    )


def test_degradation_marker_distinguishes_observed_fallback() -> None:
    """按**观测**说人话：确认降级才说"已自动降级"，否则说"装上再试"。"""
    lines = ["[youtube] abc: Downloading 1 format(s): 18", "WARNING: Some formats may be missing"]
    marker = degradation_marker(lines)
    assert "Some formats may be missing" in marker

    degraded = explain_download_error(
        "ERROR: Requested format is not available",
        url="https://youtu.be/abc",
        lines=lines,
        status=_status(),
    )
    assert "已自动降级" in degraded

    not_degraded = explain_download_error(
        "ERROR: Requested format is not available",
        url="https://youtu.be/abc",
        lines=["[youtube] abc: Downloading 1 format(s): 18"],
        status=_status(),
    )
    assert "已自动降级" not in not_degraded
    assert "安装后" in not_degraded


def test_detection_is_cached_and_metadata_only(monkeypatch) -> None:
    """检测只用注入的元数据查找，且无参调用命中缓存（不重复查盘）。"""
    reset_toolchain_cache()
    calls: list[str] = []

    def fake_which(name: str):
        calls.append(name)
        return ""

    status = detect_toolchain(which=fake_which, spec_finder=lambda name: None)
    assert calls == ["deno"]
    assert status.deno_ok is False

    # 无参调用走缓存：不再调用 which（也就不会重复碰盘）
    reset_toolchain_cache()
    first = detect_toolchain()
    second = detect_toolchain()
    assert first is second
    reset_toolchain_cache()
