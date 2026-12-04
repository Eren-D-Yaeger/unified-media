"""1.5.0 GUI：「打开所在目录」（文件→父目录 / 目录→它自己 / 空路径 / 已消失）。

假服务即可：这里只驱动 ``_on_submitted`` / ``_on_completed`` 两个回调与一个槽，
不碰线程、不碰磁盘（``DownloaderPage(None)`` 与既有 test_downloader_page 的
"无服务"用例一致）。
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
def page(qtbot) -> DownloaderPage:
    widget = DownloaderPage(None)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.wait(30)
    yield widget
    widget._refresh_timer.stop()


def _complete_task(page: DownloaderPage, task_id: str, final_path: str) -> None:
    """造一行任务 + 打进 COMPLETED 事件，然后选中该行。

    列号是既有测试锁死的（第 0 列挂 task_id，第 2/4 列是进度/状态），这里只用
    ``setCurrentCell(0, 0)`` 选中，不碰任何列的定义。
    """
    page._on_submitted({"task_id": task_id, "url": "https://example.com/a", "title": "a"})
    page._on_completed({"task_id": task_id, "state": "completed", "final_path": final_path})
    page.task_table.setCurrentCell(0, 0)


def test_file_path_opens_its_parent(page, tmp_path, monkeypatch) -> None:
    """``final_path`` 是文件 → 打开**父目录**。"""
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    _complete_task(page, "t1", str(video))

    page.open_task_folder()

    assert page.btn_open_folder.isEnabled() is True, "选中已完成任务后按钮仍禁用"
    assert probe.urls, "没有调用 QDesktopServices.openUrl"
    # QUrl.toLocalFile() 在 Windows 上返回正斜杠路径，按 Path 归一再比。
    assert Path(probe.urls[0].toLocalFile()) == tmp_path


def test_directory_path_opens_itself(page, tmp_path, monkeypatch) -> None:
    """``final_path`` 是目录（图片/课程任务）→ 直接打开该目录。"""
    folder = tmp_path / "images"
    folder.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    _complete_task(page, "t2", str(folder))

    page.open_task_folder()

    assert probe.urls, "没有调用 QDesktopServices.openUrl"
    assert Path(probe.urls[0].toLocalFile()) == folder


def test_empty_final_path_shows_hint(page, monkeypatch) -> None:
    """``final_path=""`` → 不抛异常，走可读提示，且不打开任何东西。"""
    probe = _OpenUrlProbe()
    messages: list[str] = []
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    monkeypatch.setattr(page, "show_inline_error", messages.append)
    _complete_task(page, "t3", "")

    page.open_task_folder()  # 不应抛异常

    assert messages, "空路径没有给提示"
    # 1.5.1 起没有可用目标时统一这条文案（"还没有已完成的下载，或该任务没有记录路径"）
    assert "没有记录路径" in messages[0]
    assert probe.urls == [], "空路径不该打开任何目录"


def test_missing_path_shows_hint(page, tmp_path, monkeypatch) -> None:
    """``final_path`` 指向不存在的路径 → 不抛异常，提示里带上那个路径。"""
    missing = tmp_path / "gone" / "b.mp4"
    probe = _OpenUrlProbe()
    messages: list[str] = []
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    monkeypatch.setattr(page, "show_inline_error", messages.append)
    _complete_task(page, "t4", str(missing))

    page.open_task_folder()  # 不应抛异常

    assert messages, "路径不存在没有给提示"
    assert str(missing) in messages[0]
    assert probe.urls == [], "路径不存在时不该打开任何目录"


# ---- 1.5.1：「没有选中行时作用于最近完成的任务」 -----------------------------
#
# 缺陷：批量下载 18 个全部完成后没有任何行被选中，按钮一直是灰的，用户以为
# 没有这个按钮。新判据集中在 ``_open_folder_target()``，按钮可用性与执行共用它。


def _add_task(
    page: DownloaderPage,
    task_id: str,
    final_path: str | None = None,
    *,
    select_row: int | None = None,
) -> None:
    """造一行任务；``final_path`` 给 None 表示"只提交、没完成"。"""
    page._on_submitted(
        {"task_id": task_id, "url": f"https://example.com/{task_id}", "title": task_id}
    )
    if final_path is not None:
        page._on_completed(
            {"task_id": task_id, "state": "completed", "final_path": final_path}
        )
    if select_row is not None:
        page.task_table.setCurrentCell(select_row, 0)


def _clear_selection(page: DownloaderPage) -> None:
    """清掉当前项与选区，模拟"批量下载完成后没有任何行被选中"。"""
    page.task_table.clearSelection()
    page.task_table.setCurrentItem(None)
    assert page.task_table.currentRow() == -1, "没有清掉当前行"


def _opened_paths(probe: _OpenUrlProbe) -> list[Path]:
    return [Path(url.toLocalFile()) for url in probe.urls]


def test_no_selection_uses_latest_completed(page, tmp_path, monkeypatch) -> None:
    """用例 1：无选中 + 有已完成任务 → 按钮可用，作用对象是**最近完成**那条。"""
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    last_dir = tmp_path / "last"
    last_dir.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _add_task(page, "t1", str(first_dir / "a.mp4"))
    _add_task(page, "t2", str(last_dir))
    _clear_selection(page)

    assert page._open_folder_target() == "t2", "无选中时没有回落到最近完成的任务"
    assert page.btn_open_folder.isEnabled() is True, "无选中但已有完成记录，按钮仍是灰的"

    page.btn_open_folder.click()  # 走真实的 clicked → open_task_folder 连线

    assert _opened_paths(probe) == [last_dir], "打开的不是最近完成任务的目录"


def test_no_selection_and_nothing_completed_disables_button(page, monkeypatch) -> None:
    """用例 2：无选中 + 没有任何已完成任务 → 按钮禁用，点也没有目标。"""
    probe = _OpenUrlProbe()
    messages: list[str] = []
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)
    monkeypatch.setattr(page, "show_inline_error", messages.append)

    _add_task(page, "t1")  # 有行，但从未完成
    _clear_selection(page)
    page._refresh_open_folder_button()

    assert page._open_folder_target() == "", "没有完成记录却给出了目标"
    assert page.btn_open_folder.isEnabled() is False

    page.open_task_folder()
    assert messages, "没有目标时没有给提示"
    assert probe.urls == [], "没有目标时不该打开任何目录"


def test_selected_row_wins_over_latest_completed(page, tmp_path, monkeypatch) -> None:
    """用例 3：有选中行且已完成 → 目标是选中行，不是最近完成那条。"""
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    last_dir = tmp_path / "last"
    last_dir.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _add_task(page, "t1", str(first_dir))
    _add_task(page, "t2", str(last_dir))  # t2 才是最近完成
    page.task_table.setCurrentCell(0, 0)  # 但用户选中的是 t1

    assert page._open_folder_target() == "t1", "选中行被最近完成的任务盖掉了"
    assert page.btn_open_folder.isEnabled() is True

    page.btn_open_folder.click()

    assert _opened_paths(probe) == [first_dir], "打开的不是选中行的目录"


def test_selected_unfinished_row_falls_back_to_latest_completed(
    page, tmp_path, monkeypatch
) -> None:
    """用例 4：选中行未完成/无路径 → 回落到最近完成那条（不是禁用）。"""
    done_dir = tmp_path / "done"
    done_dir.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _add_task(page, "t1", str(done_dir))
    _add_task(page, "t2")  # 只提交、没完成
    page.task_table.setCurrentCell(1, 0)  # 选中的是没完成的 t2

    assert page._open_folder_target() == "t1", "选中未完成行时没有回落"
    assert page.btn_open_folder.isEnabled() is True

    page.btn_open_folder.click()

    assert _opened_paths(probe) == [done_dir]


def test_empty_final_path_entry_is_skipped(page, tmp_path, monkeypatch) -> None:
    """用例 5：``_final_paths`` 里有空值条目（``final_path=""``）→ 不当目标。"""
    good_dir = tmp_path / "good"
    good_dir.mkdir()
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _add_task(page, "t1", str(good_dir))
    _add_task(page, "t2", "")  # 最近插入，但路径为空
    _clear_selection(page)

    assert page._final_paths["t2"] == "", "构造前提不成立：t2 应是空路径"
    assert page._open_folder_target() == "t1", "空路径条目被当成了目标"
    assert page.btn_open_folder.isEnabled() is True

    page.btn_open_folder.click()
    assert _opened_paths(probe) == [good_dir]

    # 选中这条空路径行也不该被当成目标（继续回落）
    page.task_table.setCurrentCell(1, 0)
    assert page._open_folder_target() == "t1", "选中空路径行时没有回落"
    assert page.btn_open_folder.isEnabled() is True


def test_retried_task_becomes_latest_completed(page, tmp_path, monkeypatch) -> None:
    """用例 6：**重试过的旧任务**再成功后必须回到「最近完成」的位置。

    缺陷：Python dict 在**已存在**的 key 上赋值不改变插入顺序。A 先完成、B 后
    完成，用户重试 A 并再次成功（同一 task_id 再打一次 COMPLETED）时，A 只被
    改了值、仍排在 B 前面；``_open_folder_target`` 从尾部回溯拿到 B，点「打开
    所在目录」打开的是**另一个视频**的目录。
    """
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    retried = dir_a / "a-retry.mp4"
    retried.write_bytes(b"x")
    (dir_b / "b.mp4").write_bytes(b"x")
    probe = _OpenUrlProbe()
    monkeypatch.setattr(downloader_page_module, "QDesktopServices", probe)

    _add_task(page, "ta", str(dir_a / "a.mp4"))
    _add_task(page, "tb", str(dir_b / "b.mp4"))
    _clear_selection(page)
    assert page._open_folder_target() == "tb", "构造前提不成立：重试前最近完成应是 tb"

    # 重试 A 并再次完成：同一 task_id 再打一次 COMPLETED（不新增表格行）。
    page._on_completed(
        {"task_id": "ta", "state": "completed", "final_path": str(retried)}
    )
    _clear_selection(page)

    assert page._open_folder_target() == "ta", "重试成功的任务没有回到「最近完成」的位置"
    assert list(page._final_paths) == ["tb", "ta"], "重试任务没有重新插入到 dict 末尾"
    assert page.btn_open_folder.isEnabled() is True

    page.btn_open_folder.click()  # 走真实的 clicked → open_task_folder 连线

    assert _opened_paths(probe) == [dir_a], "重试后被打开的是另一个任务的目录"

