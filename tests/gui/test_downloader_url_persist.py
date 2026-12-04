"""1.5.0 GUI：视频链接框草稿持久化（提交时写 / 关窗时写 / 启动时恢复）。

为什么要走 ``MainWindow`` 而不是单独造 ``DownloaderPage``：草稿的完整链路是
"页面 ``_persist`` → ``SettingsService.save`` → 新进程 ``create_context`` 读回 →
``configure(video_urls=...)`` 填回输入框"，只有真窗口才覆盖到注入与关窗两段。

不用 conftest 的 ``window`` 夹具：本文件需要在测试中途关窗（关窗才写盘），
而夹具会在 teardown 再关一次。这里只用它的 ``context``（同一个 ``tmp_path``
数据根 + 独立设置文件），窗口自己建、自己关。
"""

from __future__ import annotations

import pytest

from app.bootstrap.context import create_context
from app.ui.shell.main_window import MainWindow

pytestmark = pytest.mark.gui

LAYOUT_SETTLE_MS: int = 50
DRAFT: str = "https://example.com/a\nhttps://example.com/b"


def _open_window(qtbot, context) -> MainWindow:
    """在主线程建窗口并完成首次布局（offscreen 下布局是延迟执行的）。"""
    win = MainWindow(context=context)
    qtbot.addWidget(win)
    win.show()
    qtbot.wait(LAYOUT_SETTLE_MS)
    return win


def test_draft_survives_submit_and_restart(qtbot, context) -> None:
    """提交后关窗 → 同一数据根的新窗口里，链接框还是刚才那段文字。"""
    win = _open_window(qtbot, context)
    page = win.downloader_page
    submitted: list[list[str]] = []

    # 只验证"提交路径里写盘"这一段：真提交会拉 yt-dlp 进程，测试里必须挡掉。
    page._submit_with_douyin = lambda urls, kind, smart=False: submitted.append(list(urls))
    page.video_urls.setPlainText(DRAFT)

    page.start_video_downloads()
    assert submitted, "提交路径没走到（测试替身没生效）"
    win.close()

    # 全新 context：新的 SettingsService 只能从磁盘读，能挡住"只在内存里生效"。
    fresh = create_context(context.paths.home)
    win2 = _open_window(qtbot, fresh)
    try:
        assert win2.downloader_page.video_urls.toPlainText() == DRAFT
    finally:
        win2.close()


def test_close_event_persists_draft_without_submit(qtbot, context) -> None:
    """不点「开始下载」，只关窗 → 草稿也必须落盘（单独验证 closeEvent 这条路）。

    和上一个用例分开写是有意的：上一个用例的两次写盘叠在一起（提交时 + 关窗时），
    关窗那段就算坏掉也照样能过；这条只走关窗，坏掉必然红。
    """
    win = _open_window(qtbot, context)
    win.downloader_page.video_urls.setPlainText(DRAFT)
    win.close()

    fresh = create_context(context.paths.home)
    win2 = _open_window(qtbot, fresh)
    try:
        assert win2.downloader_page.video_urls.toPlainText() == DRAFT
    finally:
        win2.close()


def test_empty_draft_restores_empty_box(qtbot, context) -> None:
    """没有任何输入时重启 → 框内是空串，不是空白行/换行。"""
    win = _open_window(qtbot, context)
    assert win.downloader_page.video_urls.toPlainText() == ""
    win.close()

    fresh = create_context(context.paths.home)
    win2 = _open_window(qtbot, fresh)
    try:
        text = win2.downloader_page.video_urls.toPlainText()
        assert text == "", f"空草稿被恢复成了 {text!r}"
    finally:
        win2.close()


def test_restore_is_wrapped_in_signal_blocker(qtbot, context) -> None:
    """恢复草稿不得触发 ``textChanged``（``configure`` 用 ``QSignalBlocker`` 包住）。

    依据：``video_urls.textChanged`` 在本仓**没有任何其它槽连接**（整页只有
    ``configure`` 往这个框里写文字），所以这条断言只证明"阻塞器确实生效"，
    不牵连别的副作用。
    """
    win = _open_window(qtbot, context)
    page = win.downloader_page
    hits: list[str] = []
    page.video_urls.textChanged.connect(lambda: hits.append("changed"))

    page.configure(settings=win.settings, video_urls=DRAFT)

    assert page.video_urls.toPlainText() == DRAFT
    assert hits == [], "恢复草稿发出了 textChanged（QSignalBlocker 没生效）"
    win.close()
