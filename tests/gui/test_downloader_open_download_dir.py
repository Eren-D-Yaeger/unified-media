"""1.6.0 GUI：下载页新增「打开下载目录」（与任务状态无关的入口）。

被修的缺陷：任务工具条上的「打开所在目录」依赖 ``_final_paths``——一个纯内存
dict，只在下载完成回调里写入。所以**程序一重启那个按钮必然变灰**，跟下过多少
视频无关。新按钮的判据只有"``download_dir()`` 解析出的目录存不存在"，
重启后照样能点；旧按钮的语义（作用于**某条任务的产物**）一个字都不改。

用例里的 ``QDesktopServices`` 用探针替身，不真的弹文件管理器。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.ui.pages.downloader import downloader_page as downloader_page_module
from app.ui.pages.downloader.downloader_page import DownloaderPage

pytestmark = pytest.mark.gui


class _OpenUrlProbe:
    """``QDesktopServices`` 替身：只记录 openUrl 收到的 QUrl。"""

    def __init__(self) -> None:
        self.urls: list = []

    def openUrl(self, url) -> bool:  # noqa: N802 (模仿 Qt 命名)
        self.urls.append(url)
        return True


@pytest.fixture()
def page(qtbot):
    widget = DownloaderPage(None)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.wait(30)
    yield widget
    widget._refresh_timer.stop()


def _use_dir(page: DownloaderPage, folder: Path) -> None:
    """把下载目录换成 ``folder`` 并按真实文件系统重算按钮（走生产代码的出口）。"""
    page._download_dir = str(folder)
    page._refresh_open_download_dir_button()


def _opened_paths(probe: _OpenUrlProbe) -> list[Path]:
    return [Path(url.toLocalFile()) for url in probe.urls]


def test_button_enabled_and_opens_existing_dir(page, tmp_path, monkeypatch) -> None:
    """目录存在 → 按钮启用，点击真的打开它（不抛异常）。"""
    folder = tmp_path / "UnifiedMedia"
    folder.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _use_dir(page, folder)

    assert page.btn_open_download_dir.text() == "打开下载目录"
    assert page.btn_open_download_dir.isEnabled() is True, "目录存在，新按钮仍是灰的"

    page.btn_open_download_dir.click()  # 走真实的 clicked → open_download_dir 连线

    assert _opened_paths(probe) == [folder], "打开的不是下载目录"


def test_button_disabled_when_dir_missing(page, tmp_path, monkeypatch) -> None:
    """目录不存在 → 按钮禁用；即使被强行调用也只给提示、不打开任何东西。"""
    missing = tmp_path / "nope"
    probe = _OpenUrlProbe()
    messages: list[str] = []
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    monkeypatch.setattr(page, "show_inline_error", messages.append)

    _use_dir(page, missing)

    assert page.btn_open_download_dir.isEnabled() is False, "目录不存在却仍可点"

    page.open_download_dir()  # 不应抛异常

    assert probe.urls == [], "目录不存在时不该打开任何东西"
    assert messages and "下载目录还不存在" in messages[0]


def test_button_works_without_any_task(page, tmp_path, monkeypatch) -> None:
    """核心场景：**没有任何任务**（等价于刚重启）也能点——这是旧按钮做不到的。"""
    folder = tmp_path / "after-restart"
    folder.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    assert page.task_table.rowCount() == 0, "构造前提不成立：这里应当没有任何任务"
    assert page._final_paths == {}, "构造前提不成立：_final_paths 应当是空的"

    _use_dir(page, folder)

    assert page.btn_open_download_dir.isEnabled() is True
    page.btn_open_download_dir.click()
    assert _opened_paths(probe) == [folder]


def test_existing_open_folder_button_unchanged(page, tmp_path) -> None:
    """既有「打开所在目录」行为未变：无任务时仍禁用，判据仍是 ``_open_folder_target``。"""
    folder = tmp_path / "UnifiedMedia"
    folder.mkdir()

    _use_dir(page, folder)  # 下载目录存在，但**不能**影响旧按钮

    assert page.btn_open_folder.isEnabled() is False, (
        "新增按钮把既有「打开所在目录」的判据带偏了（无任务时应仍禁用）"
    )
    assert page._open_folder_target() == "", "旧按钮的判据被改动了"
    # 两个按钮是两个语义，文本也不能混
    assert page.btn_open_folder.text() == "打开所在目录"
    assert page.btn_open_download_dir.text() != page.btn_open_folder.text()


def test_default_download_dir_fallback_is_reused(page, monkeypatch) -> None:
    """没注入目录时沿用 ``download_dir()`` 的回退（``~/Downloads/UnifiedMedia``）。"""
    page._download_dir = ""
    expected = Path.home() / "Downloads" / "UnifiedMedia"
    page._refresh_open_download_dir_button()

    assert Path(page.download_dir()) == expected
    # 按钮可用性必须与这个回退值一致（不是另写一套目录解析）
    assert page.btn_open_download_dir.isEnabled() is expected.is_dir()
