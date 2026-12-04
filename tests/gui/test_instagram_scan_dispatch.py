"""GUI 分派回归：``_make_scanner`` 必须按站点选引擎（Instagram → gallery-dl）。

为什么要 GUI 层用例：``_make_scanner`` 是**只存在于页面里的工厂**，
服务层单测和 CLI 都绕开它——1.5.0 的 RecursionError 就是这么漏到用户手上的
（见 P61）。这里直接构造页面并调用工厂，钉住"粘 Instagram 主页 → 用 Instagram 扫描器"。
"""

from __future__ import annotations

from app.services.downloader.profile_scanner import ProfileScanner
from app.services.downloader.instagram_scanner import InstagramProfileScanner
from app.ui.pages.downloader.downloader_page import DownloaderPage


def test_make_scanner_dispatches_instagram_profile(qtbot) -> None:
    page = DownloaderPage()
    qtbot.addWidget(page)

    instagram = page._make_scanner("https://www.instagram.com/nasa/")
    assert isinstance(instagram, InstagramProfileScanner)
    # 子页（/nasa/reels/）也归 Instagram 扫描器；作品链接不是主页
    assert isinstance(
        page._make_scanner("https://www.instagram.com/nasa/reels/"), InstagramProfileScanner
    )
    assert isinstance(
        page._make_scanner("https://www.instagram.com/p/Cabc123/"), ProfileScanner
    )
    # 其它站点完全不受影响
    assert isinstance(
        page._make_scanner("https://space.bilibili.com/96822050"), ProfileScanner
    )
    assert isinstance(page._make_scanner("https://www.youtube.com/@NASA"), ProfileScanner)


def test_injected_scanner_factory_still_wins(qtbot) -> None:
    """注入的假扫描器优先于站点分派（既有测试契约不能被新分支破坏）。"""
    sentinel = object()
    page = DownloaderPage(scanner_factory=lambda: sentinel)
    qtbot.addWidget(page)
    assert page._make_scanner("https://www.instagram.com/nasa/") is sentinel
