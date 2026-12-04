"""GUI 测试：``app.adapters.douyin_grabber.DouyinGrabber``。

现实约束（写在这里，避免后来者以为漏测）：``conftest.py`` 强制
``QT_QPA_PLATFORM=offscreen``，QtWebEngine 在 offscreen 平台下**无法可靠地
加载真实网页**（没有 GPU/合成器，渲染进程大概率起不来）。因此本文件**只**测：

1. ``is_douyin_url`` 的纯判定（必须全绿）；
2. 对象构造 / ``shutdown()`` / ``cancel()`` 这类不触碰 WebEngine 初始化的路径。

真正的「拦截到 aweme/v1/play」验证放在 ``.smoke/grabber_check.py``（真跑浏览器，
有真实输出），不塞进 pytest：那依赖登录态、抖音线上页面和网络，跑不了就是红，
属于假失败。URL 筛选逻辑的完整覆盖在 ``tests/unit/test_douyin_pick.py``。
"""

from __future__ import annotations

import pytest

from app.adapters.douyin_grabber import DouyinGrabber

pytestmark = pytest.mark.gui


# --------------------------------------------------------------------------
# is_douyin_url：纯逻辑，必须全绿
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://www.douyin.com/video/7703885697157041448",
        "https://douyin.com/video/7703885697157041448",
        "https://v.douyin.com/iAbCdEf/",
        "http://v.douyin.com/iAbCdEf/",
        "https://www.iesdouyin.com/share/video/7703885697157041448/",
        "https://iesdouyin.com/share/video/7703885697157041448/",
        "www.douyin.com/video/7703885697157041448",  # 没写 scheme 也算
        "HTTPS://WWW.DOUYIN.COM/VIDEO/1",  # 大小写无关
        "  https://www.douyin.com/video/1  ",  # 前后空白
    ],
)
def test_is_douyin_url_accepts(url: str) -> None:
    assert DouyinGrabber.is_douyin_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "   ",
        "https://www.douyin.com.evil.example/video/1",  # 后缀伪装
        "https://notdouyin.com/video/1",
        "https://douyin.com.cn/video/1",
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://example.com/?next=https://www.douyin.com/video/1",  # 参数里的不算
        "://坏掉的地址",
    ],
)
def test_is_douyin_url_rejects(url: str | None) -> None:
    assert DouyinGrabber.is_douyin_url(url) is False


# --------------------------------------------------------------------------
# 构造 / 生命周期（不启动浏览器）
# --------------------------------------------------------------------------
def test_construct_with_default_profile_dir(qtbot) -> None:
    """默认 profile 目录必须落在数据根下（可被 UNIFIEDMEDIA_HOME 覆盖）。"""
    grabber = DouyinGrabber()
    try:
        assert grabber.profile_dir.name == "douyin_profile"
        assert grabber.is_running is False
    finally:
        grabber.shutdown()


def test_construct_with_explicit_profile_dir(qtbot, tmp_path) -> None:
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    try:
        assert grabber.profile_dir == tmp_path / "profile"
        # 构造阶段不得在磁盘上创建任何东西（WebEngine 是懒创建的）
        assert not (tmp_path / "profile").exists()
    finally:
        grabber.shutdown()


def test_shutdown_is_idempotent(qtbot, tmp_path) -> None:
    """程序退出路径可能被重复调用，不能抛。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    grabber.shutdown()
    grabber.shutdown()


def test_cancel_without_running_grab_is_silent(qtbot, tmp_path) -> None:
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    try:
        with qtbot.assertNotEmitted(grabber.finished):
            grabber.cancel()
    finally:
        grabber.shutdown()


# --------------------------------------------------------------------------
# grab 的入口校验（在创建 WebEngine 之前就拒绝，offscreen 下安全）
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    ],
)
def test_grab_rejects_non_douyin_url(qtbot, tmp_path, url: str) -> None:
    """非抖音地址直接返回 False，且**不发** finished（没开始的抓取没有结束）。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    try:
        with qtbot.assertNotEmitted(grabber.finished):
            assert grabber.grab(url) is False
        assert grabber.is_running is False
        assert not (tmp_path / "profile").exists()  # 没碰 WebEngine
    finally:
        grabber.shutdown()


# --------------------------------------------------------------------------
# 收尾语义（不启动浏览器：直接喂状态，验证「只发一次」与「二等候选兜底」）
# --------------------------------------------------------------------------
def test_finished_is_emitted_exactly_once(qtbot, tmp_path) -> None:
    """契约里的硬要求：成功/失败/超时/取消都只发一次 finished。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._done = False  # 模拟「有抓取在进行中」（不启动 WebEngine）
        grabber._emit_finished(ok=False, error="已取消")
        grabber._emit_finished(ok=True, media_url="https://x.example/y.mp4")

        assert len(received) == 1
        payload = received[0]
        assert set(payload) == {"ok", "media_url", "title", "aweme_id", "error"}
        assert payload["ok"] is False
        assert payload["error"] == "已取消"
        assert payload["media_url"] == ""
    finally:
        grabber.shutdown()


def test_finished_payload_on_success(qtbot, tmp_path) -> None:
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._done = False
        grabber._title = "今天吃点啥"
        grabber._aweme_id = "7703885697157041448"
        grabber._emit_finished(ok=True, media_url="https://www.douyin.com/aweme/v1/play/?aid=6383")

        assert received == [
            {
                "ok": True,
                "media_url": "https://www.douyin.com/aweme/v1/play/?aid=6383",
                "title": "今天吃点啥",
                "aweme_id": "7703885697157041448",
                "error": "",
            }
        ]
    finally:
        grabber.shutdown()


def test_timeout_with_only_second_tier_candidate_succeeds(qtbot, tmp_path) -> None:
    """超时但没有一等候选：只要拦到 douyinvod 直链，仍然 ok=True（任务书要求 7）。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    direct = "https://v26-web-prime.douyinvod.com/video/tos/cn/tos-cn-ve-15/abc/?a=6383"
    try:
        grabber.finished.connect(received.append)
        grabber._done = False
        grabber._candidates = [direct]
        grabber._finish_from_state("超时未拦截到视频地址（可能未登录或页面改版）")

        assert len(received) == 1
        assert received[0]["ok"] is True
        assert received[0]["media_url"] == direct
        assert received[0]["error"] == ""
    finally:
        grabber.shutdown()


def test_timeout_with_nothing_keeps_coarse_error(qtbot, tmp_path) -> None:
    """一条候选都没有时，必须把粗粒度失败原因原样传出去（调用方直接展示给用户）。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._done = False
        grabber._candidates = [
            "https://v11-weba.douyinvod.com/x/video/tos/cn/y/media-audio-und-mp4a/?a=1"
        ]
        grabber._finish_from_state("超时未拦截到视频地址（可能未登录或页面改版）")

        assert len(received) == 1
        assert received[0]["ok"] is False
        assert received[0]["media_url"] == ""
        assert received[0]["error"] == "超时未拦截到视频地址（可能未登录或页面改版）"
    finally:
        grabber.shutdown()


def test_cancel_reports_cancelled(qtbot, tmp_path) -> None:
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._done = False
        grabber.cancel()

        assert len(received) == 1
        assert received[0]["ok"] is False
        assert received[0]["error"] == "已取消"
        assert grabber.is_running is False
    finally:
        grabber.shutdown()


def test_stale_hit_signal_is_ignored(qtbot, tmp_path) -> None:
    """排队投递的命中信号可能晚于取消/超时到达，不能收掉**下一次**抓取。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._reset_state()  # 第 1 代
        grabber._done = False
        stale_generation = grabber._generation
        grabber.cancel()  # 第 1 代已收尾

        grabber._reset_state()  # 第 2 代（模拟立刻又 grab 了一次）
        grabber._done = False
        grabber._on_play_hit(stale_generation, "https://www.douyin.com/aweme/v1/play/?aid=6383")
        assert received[0]["error"] == "已取消"
        assert len(received) == 1  # 过期信号没有触发第二次 finished

        grabber._on_play_hit(grabber._generation, "https://www.douyin.com/aweme/v1/play/?aid=6383")
        assert len(received) == 2
        assert received[1]["ok"] is True
    finally:
        grabber.shutdown()


# --------------------------------------------------------------------------
# 跨作品串台防护（实测：连续抓取时上一页播放器的重试请求 10ms 内就到）
# --------------------------------------------------------------------------
PLAY = "https://www.douyin.com/aweme/v1/play/?aid=6383&biz_sign=x"


def test_play_hit_from_another_aweme_is_ignored(qtbot, tmp_path) -> None:
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._reset_state()
        grabber._done = False
        grabber._requested_url = "https://www.douyin.com/video/7703885697157041448"
        grabber._aweme_id = "7703885697157041448"

        # 上一页（别的作品）残留的请求：必须丢掉
        grabber._on_network_request(PLAY, "https://www.douyin.com/video/7000000000000000000")
        assert grabber._play_url == ""
        assert received == []

        # 当前作品页面发出的请求：接受，并且只发一次 finished
        grabber._on_network_request(PLAY, "https://www.douyin.com/video/7703885697157041448")
        assert grabber._play_url == PLAY
        qtbot.waitUntil(lambda: len(received) == 1, timeout=2000)
        assert received[0]["media_url"] == PLAY
        assert received[0]["aweme_id"] == "7703885697157041448"
    finally:
        grabber.shutdown()


def test_unknown_target_id_does_not_over_filter(qtbot, tmp_path) -> None:
    """短链（目标 id 未知）不能因为比对不了就一律拒绝——那会把正常抓取也挡死。"""
    grabber = DouyinGrabber(profile_dir=tmp_path / "profile")
    received: list[dict] = []
    try:
        grabber.finished.connect(received.append)
        grabber._reset_state()
        grabber._done = False
        grabber._requested_url = "https://v.douyin.com/iAbCdEf/"
        grabber._aweme_id = ""

        grabber._on_network_request(PLAY, "https://www.douyin.com/video/7703885697157041448")
        qtbot.waitUntil(lambda: len(received) == 1, timeout=2000)
        assert received[0]["ok"] is True
    finally:
        grabber.shutdown()
