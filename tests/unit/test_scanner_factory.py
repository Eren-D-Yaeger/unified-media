"""扫描器分派（``scanner_factory.make_profile_scanner``）独立单元测试。

为什么单独测这个函数：分派规则原本只写在 ``DownloaderPage._make_scanner`` 里，
命令行的 ``--scan-profile`` 直连 ``ProfileScanner``，于是粘 Instagram 主页时
GUI 能用、CLI 报"该链接不被下载引擎识别"——两套判断漂移。抽成服务层函数后，
这里锁住三件事：

1. 站点 → 扫描器的映射（Instagram 主页 / 子页 → gallery-dl；作品 / 其它站点 → yt-dlp）；
2. ``runner_factory`` 包装不会自调用（1.5.0 的 ``RecursionError`` 回归点）；
3. cookies / proxy 原样透传（不吞配置）。
"""

from __future__ import annotations

from app.services.downloader.instagram_scanner import InstagramProfileScanner
from app.services.downloader.profile_scanner import ProfileScanner
from app.services.downloader.scanner_factory import make_profile_scanner


# ---------------------------------------------------------------------------
# 1. 站点分派
# ---------------------------------------------------------------------------
def test_dispatches_instagram_profile_to_gallery_dl_scanner() -> None:
    """Instagram 主页 / 子页交给 ``InstagramProfileScanner``；作品不是主页。"""
    assert isinstance(
        make_profile_scanner("https://www.instagram.com/nasa/"), InstagramProfileScanner
    )
    assert isinstance(
        make_profile_scanner("https://www.instagram.com/nasa/reels/"), InstagramProfileScanner
    )
    assert isinstance(
        make_profile_scanner("https://www.instagram.com/p/Cabc123/"), ProfileScanner
    )


def test_dispatches_other_sites_to_yt_dlp_scanner() -> None:
    """其余站点（含 CLI 里最常用的 YouTube / B 站）一律走 yt-dlp 通用实现。"""
    for url in (
        "https://www.youtube.com/@NASA",
        "https://space.bilibili.com/96822050",
        "https://space.bilibili.com/96822050/lists/8416634?type=season",
        "https://www.douyin.com/user/MS4wLjABAAAA",
    ):
        assert isinstance(make_profile_scanner(url), ProfileScanner), url


# ---------------------------------------------------------------------------
# 2. runner 工厂包装：绝不自调用
# ---------------------------------------------------------------------------
class _FakeRunner:
    def run(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN002
        raise AssertionError("本用例不真的跑命令")

    def cancel(self) -> None:
        pass


def test_runner_factory_wrapper_does_not_recurse() -> None:
    """★ 1.5.0 回归点：包装后的工厂必须调**原来的**工厂，不能调回自己。"""
    created: list[_FakeRunner] = []

    def base_factory() -> _FakeRunner:
        runner = _FakeRunner()
        created.append(runner)
        return runner

    seen: list[object] = []
    scanner = make_profile_scanner(
        "https://www.youtube.com/@NASA",
        runner_factory=base_factory,
        on_runner=seen.append,
    )
    assert isinstance(scanner, ProfileScanner)

    runner = scanner._runner_factory()  # noqa: SLF001 - 就是要验这个注入点

    assert runner is created[0], "工厂没有调回原工厂（可能调回了包装函数）"
    assert seen == [runner], "on_runner 没收到建出来的 runner（取消扫描会失效）"


def test_runner_factory_is_forwarded_untouched_without_callback() -> None:
    """不传 ``on_runner`` 时不额外包装（CLI 就是这么用的）。"""

    def base_factory() -> _FakeRunner:
        return _FakeRunner()

    scanner = make_profile_scanner(
        "https://www.youtube.com/@NASA", runner_factory=base_factory
    )
    assert scanner._runner_factory is base_factory  # noqa: SLF001 - 验证未包装


# ---------------------------------------------------------------------------
# 3. cookies / proxy 透传
# ---------------------------------------------------------------------------
def test_cookie_and_proxy_are_forwarded() -> None:
    scanner = make_profile_scanner(
        "https://www.youtube.com/@NASA",
        cookie_file="C:/tmp/cookies.txt",
        proxy="socks5://127.0.0.1:7890",
    )
    assert scanner.cookie_file == "C:/tmp/cookies.txt"
    assert scanner.proxy == "socks5://127.0.0.1:7890"


def test_instagram_branch_only_uses_real_instagram_cookies(
    tmp_path, monkeypatch
) -> None:
    """显式 cookie 是别的站点的（很常见）时不许当 Instagram 登录态。"""
    from pathlib import Path

    from app.services.downloader import instagram_images

    # 默认导入路径指到临时目录：本机真的存在 instagram cookies 时，用例也不受干扰
    monkeypatch.setattr(
        instagram_images,
        "default_instagram_cookie_file",
        lambda: Path(tmp_path) / "instagram-cookies.txt",
    )
    bilibili_cookie = tmp_path / "bilibili-cookies.txt"
    bilibili_cookie.write_text(
        "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc\n",
        encoding="utf-8",
    )

    scanner = make_profile_scanner(
        "https://www.instagram.com/nasa/",
        cookie_file=str(bilibili_cookie),
    )
    assert isinstance(scanner, InstagramProfileScanner)
    assert scanner.cookie_file == "", "非 Instagram cookie 被误当成登录态"
