"""主页扫描器分派：GUI 与 CLI **共用同一套判断**，避免两套规则漂移。

为什么需要这一层：yt-dlp 没有 Instagram 主页提取器，Instagram 主页必须换
gallery-dl 引擎（``InstagramProfileScanner``），其余站点继续走 yt-dlp 通用实现
（``ProfileScanner``）。这段判断原本只活在 ``DownloaderPage._make_scanner`` 里，
于是命令行的 ``--scan-profile`` 直接 ``ProfileScanner()``，粘 Instagram 主页必然
报"该链接不被下载引擎识别"——**同一个功能两种行为**，正是要避免的漂移。

★ 两个扫描器都在**函数内导入**，不是模块顶层导入。原因：
``tests/unit/test_cli_entry.py`` 用
``monkeypatch.setattr("app.services.downloader.profile_scanner.ProfileScanner", 假类)``
注入假扫描器——只有调用时按模块属性取类，补丁才会生效；模块顶层
``from ... import ProfileScanner`` 会把类提前绑定到本模块，补丁就落空（既有测试
契约不许改，而且这也让"换实现"更容易）。

分派规则（与 ``url_classifier.guess_profile_kind`` 的 instagram 分支一致）：

- Instagram 主页本体 / 子页（``/nasa/``、``/nasa/reels/``）→ ``InstagramProfileScanner``；
- Instagram 单条作品（``/p/`` ``/reel/``）→ ``ProfileScanner``（作品不是主页，
  下载单条作品走「视频下载」页签）；
- 其它一切站点 → ``ProfileScanner``。
"""

from __future__ import annotations

from typing import Any, Callable

__all__ = ["make_profile_scanner"]


def make_profile_scanner(
    url: str = "",
    *,
    cookie_file: str = "",
    proxy: str = "",
    runner_factory: Callable[[], Any] | None = None,
    on_runner: Callable[[Any], None] | None = None,
) -> Any:
    """按站点返回一个扫描器（两个实现返回**同形状**的 ``list[MediaEntry]``）。

    Args:
        url: 待扫描的主页 / 频道 / 合集链接（决定用哪个引擎）。
        cookie_file: 站点 cookies.txt 路径。Instagram 分支内部还会过一遍
            :func:`~app.services.downloader.instagram_images.pick_instagram_cookie_file`
            （只认真的含 instagram 登录态的 cookie，别的站点的 cookie 不会被误当登录态）。
        proxy: 代理串（扫描器内部延迟解析：真正探测发生在扫描线程里）。
        runner_factory: 进程运行器工厂（GUI 传服务层的工厂，CLI 传 ``None`` 用默认）。
        on_runner: 每次建出 runner 时的回调（GUI 用它记住当前 runner 以便取消扫描）。
            只有同时传了 ``runner_factory`` 才会包装。

    Returns:
        ``InstagramProfileScanner`` 或 ``ProfileScanner`` 实例。
    """
    from app.services.downloader.instagram_images import pick_instagram_cookie_file
    from app.services.downloader.instagram_scanner import (
        InstagramProfileScanner,
        is_instagram_scan_target,
    )
    from app.services.downloader.profile_scanner import ProfileScanner

    if is_instagram_scan_target(url):
        return InstagramProfileScanner(
            cookie_file=pick_instagram_cookie_file(cookie_file),
            proxy=proxy,
        )

    if runner_factory is not None and on_runner is not None:
        # ★ 先把原工厂绑到**另一个名字**再包装：闭包按名字查变量，若闭包里调
        #   `runner_factory`（下面会被重新赋值成包装函数），就会调回自己 →
        #   RecursionError（1.5.0 主页批量全挂的真凶，见 P61）。
        inner_factory = runner_factory

        def recording_factory() -> Any:
            runner = inner_factory()
            on_runner(runner)
            return runner

        runner_factory = recording_factory
    return ProfileScanner(
        runner_factory=runner_factory,
        cookie_file=cookie_file,
        proxy=proxy,
    )
