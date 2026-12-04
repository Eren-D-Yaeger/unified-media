"""QA 审计必修项（S2/S3/S4/S5/S6）的回归用例。

- S2 输出目录越界与系统目录拦截（3 条）
- S3/S4 迁移版 player_config 的根目录/ vendor 层级（**不调用 prepare_libmpv()**）
- S5 进度 >100% 必须夹到 100
- S6 完成行 `... in 00:00:00 at 1MiB/s` 的速度不能丢
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.services.downloader.models import (
    DownloadOptions,
    TaskState,
    UnsafeOutputDirectory,
    assert_safe_output_dir,
)
from app.services.downloader.output_parser import parse_line

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------- S2 路径安全
def test_relative_traversal_is_absolutized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`..\\..\\Windows\\System32` 这类相对值必须先被消成绝对路径。"""
    monkeypatch.chdir(tmp_path)
    options = DownloadOptions(output_dir=r"..\..\Windows\System32").normalized()

    assert ".." not in str(options.output_dir)
    assert Path(options.output_dir).is_absolute()


def test_system_root_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """%SystemRoot% 及其子目录一律拒绝自动建目录（QA S2）。"""
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    monkeypatch.setenv("SystemRoot", system_root)

    with pytest.raises(UnsafeOutputDirectory) as excinfo:
        assert_safe_output_dir(Path(system_root) / "Temp" / "um_download")
    assert "系统受保护目录" in str(excinfo.value)


def test_system_drive_root_is_rejected() -> None:
    """盘根**自身**必须拒绝；但盘下的用户目录（C:\\Users\\...\\Downloads）必须放行。

    口径说明：把"整块 C: 盘"都禁掉会连 `C:\\Users\\me\\Downloads` 一起禁，与
    "用户本来就能自选下载位置"矛盾（QA S2 的原意是拦住"自动创建到系统位置"）。
    因此实现为：系统目录树（Windows / Program Files / ProgramData）→ 子树全拒；
    系统盘根 → 仅拒根本身。详见 docs/KNOWN_ISSUES.md K28。
    """
    drive = os.environ.get("SystemDrive") or "C:"
    with pytest.raises(UnsafeOutputDirectory):
        assert_safe_output_dir(drive + os.sep)

    # 盘下的普通用户路径必须通过
    assert_safe_output_dir(Path(drive + os.sep) / "Users" / "Public" / "um_download")


def test_normal_download_dir_is_allowed(tmp_path: Path) -> None:
    """普通用户目录必须放行（不能把用户锁死在某个根里）。"""
    target = tmp_path / "Downloads" / "um"
    assert assert_safe_output_dir(target) == Path(os.path.abspath(str(target)))


def test_download_task_fails_with_readable_error_on_forbidden_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实链路：提交到系统目录的任务必须 FAILED，且错误可读（不会真的建目录）。"""
    from app.services.downloader.download_service import DownloaderService

    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    monkeypatch.setenv("SystemRoot", system_root)
    service = DownloaderService()
    options = DownloadOptions(output_dir=Path(system_root) / "Temp" / "um_should_not_exist").normalized()

    task = service.submit("https://example.com/x", options)
    assert service.wait(timeout=10) is True
    assert task.state is TaskState.FAILED
    assert "系统受保护目录" in task.error
    assert not (Path(system_root) / "Temp" / "um_should_not_exist").exists()


# ---------------------------------------------------------------- S3/S4 层级
def test_migrated_config_resolves_project_root() -> None:
    """迁移后的 player_config.app_root() 必须指向**项目根**（而不是 app/）。"""
    from app.adapters.localspeedplayer import player_config

    root = player_config.app_root()

    assert (root / "app").is_dir(), f"app_root 应指向项目根，实际 {root}"
    assert (root / "pyproject.toml").is_file()


def test_migrated_vendor_dir_points_to_lib_mpv() -> None:
    from app.adapters.localspeedplayer import player_config

    vendor = player_config.vendor_dir()

    assert vendor.name == "mpv" and vendor.parent.name == "lib", f"应指向 lib/mpv，实际 {vendor}"
    assert (vendor / "libmpv-2.dll").is_file()


def test_migrated_locator_finds_dll_without_prepare_libmpv(monkeypatch: pytest.MonkeyPatch) -> None:
    """**不调用** prepare_libmpv()，纯迁移路径也必须能定位真实 DLL。

    （QA 指出：集成测试里自己调了 prepare_libmpv()，把层级错误掩盖掉了。）
    """
    from app.adapters.localspeedplayer import mpv_locator

    monkeypatch.delenv("PYMPV_DLL", raising=False)
    found = mpv_locator.find_libmpv()

    assert found is not None, f"迁移层未找到 DLL，候选目录：{mpv_locator.candidate_dirs()}"
    assert Path(found).name == "libmpv-2.dll"
    assert Path(found).stat().st_size > 100 * 1024 * 1024


# ---------------------------------------------------------------- S5 进度夹取
def test_progress_over_100_is_clamped() -> None:
    parsed = parse_line("[download]  150% of 10MiB")

    assert parsed.progress is not None
    assert parsed.progress.percent == 100.0


def test_task_progress_never_exceeds_100() -> None:
    from app.services.downloader.models import DownloadProgress, DownloadTask

    task = DownloadTask(url="u", options=DownloadOptions(output_dir=Path(".")).normalized())
    task.mark_progress(DownloadProgress(percent=250.0))

    assert task.progress == 100.0


# ---------------------------------------------------------------- S6 速度解析
def test_finished_line_keeps_speed() -> None:
    """QA S6：`100% of 10MiB in 00:00:00 at 1.23MiB/s` 的 speed 不能丢。"""
    parsed = parse_line("[download] 100% of 10MiB in 00:00:00 at 1.23MiB/s")

    assert parsed.progress is not None
    assert parsed.progress.percent == 100.0
    assert parsed.progress.speed == "1.23MiB/s", f"speed 丢了：{parsed.progress.speed!r}"


def test_progress_line_with_eta_and_speed_still_works() -> None:
    parsed = parse_line("[download]  42.3% of  120.5MiB at  3.20MiB/s ETA 00:25")

    assert parsed.progress is not None
    assert parsed.progress.percent == pytest.approx(42.3)
    assert parsed.progress.speed == "3.20MiB/s"
    assert parsed.progress.eta == "00:25"
