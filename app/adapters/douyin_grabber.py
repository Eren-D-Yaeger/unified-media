"""抖音媒体地址抓取（Qt WebEngine，异步）。

为什么这么做：yt-dlp 的 Douyin 提取器需要接口签名参数（未实现，报
"Fresh cookies ... are needed"，实测即使给完整登录 cookie 仍失败）；
而浏览器自己会算签名，我们只读它发出的请求，绕开整个风控问题。

实测链路（已手工验证，本模块只是把它固化下来）::

    https://www.douyin.com/aweme/v1/play/?aid=6383&biz_sign=...   ← 一等候选（自带签名）
    https://v11-weba.douyinvod.com/.../media-video-avc1/...        ← 视频轨（无音轨）
    https://v11-weba.douyinvod.com/.../media-audio-und-mp4a/...    ← 纯音频轨，**不选**
    https://v26-web-prime.douyinvod.com/video/tos/cn/...           ← 直接媒体（完整 mp4）

``aweme/v1/play`` 自带签名，带不带 cookie / UA 都返回 206 + ``video/mp4``，
302 到 ``v26-web-prime.douyinvod.com`` 得到完整 mp4（含音视频）。
所以拦截到它就是成功；没有它再退回 ``douyinvod.com`` 的直链。

分层约定（见 ``app/__init__.py``）：本文件在 ``app.adapters``，是**允许**桥接 Qt
的层，因此 QtWebEngine 的导入写在本模块顶层。

线程注意：``QWebEngineUrlRequestInterceptor.interceptRequest()`` 不一定在 UI
线程被调用，因此拦截路径只做「加锁记录 + 发 Qt 信号」，真正的收尾一律由
``_hit`` 信号的排队投递切回 UI 线程执行（见 :meth:`DouyinGrabber._on_network_request`）。
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, QUrl, Signal

# WebEngine 必须在 QApplication 创建之前导入（Qt 官方要求，否则 qWarning 且可能
# 拿不到 GPU 上下文）；同时它自己需要 AA_ShareOpenGLContexts 在 app 创建前设置好。
if QCoreApplication.instance() is None:  # pragma: no cover - 依赖进程启动顺序
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)

from PySide6.QtWebEngineCore import (  # noqa: E402
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineUrlRequestInfo,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: E402

from app.bootstrap.paths import resolve_paths  # noqa: E402

logger = logging.getLogger(__name__)

__all__ = [
    "DouyinGrabber",
    "classify_media_url",
    "default_profile_dir",
    "extract_aweme_id",
    "is_douyin_url",
    "normalize_title",
    "pick_media_url",
]

# ---------------------------------------------------------------------------
# 常量（全部来自实测，改动前请先跑 .smoke/grabber_check.py 验证）
# ---------------------------------------------------------------------------

#: 一等候选：抖音播放接口（自带签名，重定向后是完整 mp4）。
PLAY_API_MARKER: str = "aweme/v1/play"

#: 二等候选：字节 CDN 域名。
VOD_HOST_MARKER: str = "douyinvod.com"

#: 二等候选必须带这个路径段，否则只是封面/静态资源。
TOS_PATH_MARKER: str = "video/tos"

#: 纯音频轨（media-audio-und-mp4a）：**不是**可用视频，必须排除。
AUDIO_TRACK_MARKER: str = "media-audio"

#: 视频轨（media-video-avc1）：能播但没声音，只在没有完整媒体时兜底。
VIDEO_TRACK_MARKER: str = "media-video"

#: 候选上限（去重后最多留这么多条，防止页面无限发请求把内存吃满）。
MAX_CANDIDATES: int = 50

#: 默认抓取超时（毫秒）。
DEFAULT_TIMEOUT_MS: int = 25000

#: 页面加载失败后再等这么久收网（拦截发生在请求发出时，可能比 loadFinished 早）。
LOAD_FAILED_GRACE_MS: int = 3000

#: 标题轮询间隔（毫秒）。抖音标题在 DOM 就绪后才有，不等 loadFinished 才取，
#: 因为一等候选往往在 loadFinished 之前就被拦到（那时要立刻收尾）。
TITLE_POLL_INTERVAL_MS: int = 500

#: profile 目录名（放在数据根下，见 :func:`default_profile_dir`）。
PROFILE_DIR_NAME: str = "douyin_profile"

#: 持久 profile 的名字（有名字 = 持久化，cookie 落盘，「记住登录态」靠它）。
PROFILE_NAME: str = "douyin"

#: 判定为抖音的域名后缀。
DOUYIN_DOMAIN_SUFFIXES: tuple[str, ...] = ("douyin.com", "iesdouyin.com")

#: 失败文案（调用方可能直接展示给用户，别随意改）。
TIMEOUT_ERROR: str = "超时未拦截到视频地址（可能未登录或页面改版）"
CANCEL_ERROR: str = "已取消"
LOAD_FAILED_ERROR: str = "页面加载失败（可能未登录或网络不可达）"

_VIDEO_ID_RE = re.compile(r"/video/(\d+)")
_MODAL_ID_RE = re.compile(r"[?&]modal_id=(\d+)")
_TITLE_SUFFIX_RE = re.compile(r"\s*[-–—|]\s*抖音\s*$")


# ---------------------------------------------------------------------------
# 纯函数（无 Qt 依赖，可在 tests/unit 直接测）
# ---------------------------------------------------------------------------
def default_profile_dir() -> Path:
    """默认 profile 目录：``<数据根>/douyin_profile``。

    数据根由 :func:`app.bootstrap.paths.resolve_paths` 解析，因此
    ``UNIFIEDMEDIA_HOME`` 覆盖会自动生效（**不硬编码** ``%LOCALAPPDATA%``）。
    """
    return resolve_paths().home / PROFILE_DIR_NAME


def is_douyin_url(url: str | None) -> bool:
    """``douyin.com`` / ``v.douyin.com`` / ``iesdouyin.com`` 都算抖音。"""
    host = _host_of(url)
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in DOUYIN_DOMAIN_SUFFIXES)


def _host_of(url: str | None) -> str:
    """取主机名（容忍没写 scheme 的裸域名；解析失败返回空串）。"""
    if not url or not isinstance(url, str):
        return ""
    text = url.strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        return (urlsplit(text).hostname or "").lower()
    except ValueError:
        return ""


def classify_media_url(url: str | None) -> str:
    """把一条请求 URL 归类。

    Returns:
        ``"play"`` —— 一等候选（``aweme/v1/play``，自带签名，优先用）；
        ``"direct"`` —— 二等候选（``douyinvod.com`` + ``video/tos``）；
        ``""`` —— 不是候选（含纯音频轨，**明确排除**）。
    """
    if not url or not isinstance(url, str):
        return ""
    low = url.lower()
    # 纯音频轨先排除：它同样含 video/tos，不先拦就会被当成可下载视频。
    if AUDIO_TRACK_MARKER in low:
        return ""
    if PLAY_API_MARKER in low:
        return "play"
    if VOD_HOST_MARKER in low and TOS_PATH_MARKER in low:
        return "direct"
    return ""


def pick_media_url(urls: list[str] | tuple[str, ...] | None) -> str:
    """从一堆拦截到的 URL 里挑出最该用的那条。

    优先级：``aweme/v1/play`` > ``douyinvod`` 直链（优先完整媒体，
    其次视频轨）> 空串。
    """
    play: list[str] = []
    direct: list[str] = []
    for url in urls or ():
        kind = classify_media_url(url)
        if kind == "play":
            play.append(url)
        elif kind == "direct":
            direct.append(url)
    if play:
        return play[0]
    if direct:
        for url in direct:
            # 视频轨没有音轨，只在没有完整媒体时才用。
            if VIDEO_TRACK_MARKER not in url.lower():
                return url
        return direct[0]
    return ""


#: 任务书里建议的内部名，保持兼容。
_pick_media_url = pick_media_url


def extract_aweme_id(url: str | None) -> str:
    """从 URL 里抽作品 id（``/video/<id>``，兼容 ``?modal_id=<id>``）。"""
    if not url or not isinstance(url, str):
        return ""
    for pattern in (_VIDEO_ID_RE, _MODAL_ID_RE):
        match = pattern.search(url)
        if match:
            return match.group(1)
    return ""


def normalize_title(raw: str | None) -> str:
    """去掉抖音标题末尾的 `` - 抖音``（各种破折号都认）。"""
    if not raw or not isinstance(raw, str):
        return ""
    return _TITLE_SUFFIX_RE.sub("", raw.strip()).strip()


# ---------------------------------------------------------------------------
# Qt 辅助对象
# ---------------------------------------------------------------------------
class _MediaRequestInterceptor(QWebEngineUrlRequestInterceptor):
    """把每个网络请求交给 :class:`DouyinGrabber` 归类（可能跑在 IO 线程）。"""

    def __init__(self, grabber: "DouyinGrabber") -> None:
        super().__init__()
        self._grabber = grabber

    def interceptRequest(self, info: QWebEngineUrlRequestInfo) -> None:  # noqa: N802 - Qt 命名
        try:
            url = info.requestUrl().toString()
            if classify_media_url(url):
                # 只给候选打 debug 日志（first_party 用来追「这条请求是谁发的」）。
                logger.debug(
                    "候选请求 first_party=%s url=%s",
                    info.firstPartyUrl().toString()[:100],
                    url[:100],
                )
            self._grabber._on_network_request(url, info.firstPartyUrl().toString())
        except Exception:  # pragma: no cover - 拦截器里绝不向外抛
            logger.debug("处理网络请求失败", exc_info=True)


class _QuietPage(QWebEnginePage):
    """把页面 JS 控制台噪音降到 debug（抖音页面会刷大量日志）。"""

    def javaScriptConsoleMessage(  # noqa: N802 - Qt 命名
        self,
        level: QWebEnginePage.JavaScriptConsoleMessageLevel,
        message: str,
        line_number: int,
        source_id: str,
    ) -> None:
        logger.debug("js[%s] %s:%s %s", level, source_id, line_number, message)


# ---------------------------------------------------------------------------
# 主类
# ---------------------------------------------------------------------------
class DouyinGrabber(QObject):
    """用已登录的内嵌浏览器打开抖音视频页，拦截真实媒体地址。

    为什么这么做：yt-dlp 的 Douyin 提取器需要接口签名参数（未实现，报
    "Fresh cookies ... are needed"，实测即使给完整登录 cookie 仍失败）；
    而浏览器自己会算签名，我们只读它发出的请求，绕开整个风控问题。
    """

    #: 抓取结束（成功或失败都会发一次，绝不多发）
    #: payload: {"ok": bool, "media_url": str, "title": str, "aweme_id": str, "error": str}
    finished = Signal(dict)

    #: 内部信号：拦截到一等候选时从拦截器线程切回 UI 线程（排队投递）。
    #: 第一个参数是「抓取代次」：排队投递可能晚于 cancel/超时到达，
    #: 带上代次才能保证迟到的信号不会收掉**下一次**抓取。
    _hit = Signal(int, str)

    def __init__(self, profile_dir: Path | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._profile_dir: Path = Path(profile_dir) if profile_dir is not None else default_profile_dir()

        # WebEngine 对象一律懒创建：构造 DouyinGrabber 不需要 QApplication，
        # 也不会碰 QtWebEngine 初始化（offscreen 下构造是安全的）。
        self._profile: QWebEngineProfile | None = None
        self._interceptor: _MediaRequestInterceptor | None = None
        self._page: QWebEnginePage | None = None
        self._view: QWebEngineView | None = None

        self._lock = threading.Lock()
        self._done = True  # True = 当前没有进行中的抓取
        self._generation = 0
        self._play_url = ""
        self._candidates: list[str] = []
        self._title = ""
        self._aweme_id = ""
        self._requested_url = ""
        self._final_url = ""

        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._on_timeout)

        self._title_timer = QTimer(self)
        self._title_timer.setInterval(TITLE_POLL_INTERVAL_MS)
        self._title_timer.timeout.connect(self._poll_title)

        self._hit.connect(self._on_play_hit, Qt.ConnectionType.QueuedConnection)

    # ------------------------------------------------------------------ 对外
    @property
    def profile_dir(self) -> Path:
        """持久 profile 目录（登录态的载体）。"""
        return self._profile_dir

    @property
    def is_running(self) -> bool:
        """是否正在抓取。"""
        with self._lock:
            return not self._done

    def grab(self, url: str, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> bool:
        """开始抓取。返回 False 表示已有任务在跑或 URL 不是抖音。"""
        with self._lock:
            if not self._done:
                logger.debug("已有抓取在跑，忽略新请求：%r", url)
                return False
        if not is_douyin_url(url):
            logger.debug("不是抖音地址，拒绝抓取：%r", url)
            return False

        try:
            self._begin(url.strip(), timeout_ms)
        except Exception as exc:  # 启动阶段任何异常都转成一次失败回报
            logger.exception("抓取启动失败")
            self._emit_finished(ok=False, error=f"启动失败：{exc}")
            return False
        return True

    def cancel(self) -> None:
        """中止当前抓取，finished 会发 ok=False, error="已取消"。"""
        with self._lock:
            running = not self._done
        if not running:
            return
        self._emit_finished(ok=False, error=CANCEL_ERROR)

    def shutdown(self) -> None:
        """清理页面与 profile（程序退出时调用）。

        **销毁顺序有讲究**：必须先把 page（以及 view）真正删掉，再释放 profile。
        否则 QtWebEngine 会往 stderr 喷
        ``Release of profile requested but WebEnginePage still not deleted``
        —— 实测过，不是猜测。
        """
        with self._lock:
            running = not self._done
        if running:  # 先把在跑的抓取收尾，调用方不会永远等信号
            self._emit_finished(ok=False, error=CANCEL_ERROR)

        self._stop_timers()
        view, page, profile = self._view, self._page, self._profile
        self._view = None
        self._page = None
        self._profile = None
        self._interceptor = None

        for obj in (view, page):
            self._destroy(obj)
        self._flush_deferred_deletes()

        if profile is not None:
            try:
                profile.setUrlRequestInterceptor(None)  # type: ignore[arg-type]
            except Exception:  # pragma: no cover
                logger.debug("解除拦截器失败", exc_info=True)
            self._destroy(profile)
            self._flush_deferred_deletes()

    @staticmethod
    def _destroy(obj: QObject | None) -> None:
        """解除父子关系后排队删除（避免父对象析构时按创建顺序误删 profile）。"""
        if obj is None:
            return
        try:
            obj.setParent(None)
        except Exception:  # pragma: no cover - 已销毁时忽略
            logger.debug("解除父子关系失败", exc_info=True)
        try:
            obj.deleteLater()
        except Exception:  # pragma: no cover - 关闭阶段不再抛
            logger.debug("清理 WebEngine 对象失败", exc_info=True)

    @staticmethod
    def _flush_deferred_deletes() -> None:
        """立刻处理 DeferredDelete（退出路径上事件循环可能已经停了）。"""
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        except Exception:  # pragma: no cover
            logger.debug("清理延迟删除事件失败", exc_info=True)

    @staticmethod
    def is_douyin_url(url: str) -> bool:
        """douyin.com / v.douyin.com / iesdouyin.com 都算。"""
        return is_douyin_url(url)

    # ------------------------------------------------------------------ 启动
    def _begin(self, url: str, timeout_ms: int) -> None:
        self._reset_state()
        self._done = False
        self._requested_url = url
        self._aweme_id = extract_aweme_id(url)

        profile = self._ensure_profile()
        page = self._ensure_page(profile)
        view = self._ensure_view(page)

        logger.info("开始抓取抖音媒体地址：%s（超时 %s ms）", url, timeout_ms)
        view.load(QUrl(url))
        self._timeout_timer.start(max(1000, int(timeout_ms)))
        self._title_timer.start()

    def _reset_state(self) -> None:
        with self._lock:
            self._generation += 1  # 新一代抓取：上一代排队未投递的信号全部作废
            self._play_url = ""
            self._candidates = []
            self._title = ""
            self._final_url = ""

    def _ensure_profile(self) -> QWebEngineProfile:
        if self._profile is not None:
            return self._profile
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        cache_dir = self._profile_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        profile = QWebEngineProfile(PROFILE_NAME, self)
        profile.setPersistentStoragePath(str(self._profile_dir))
        profile.setCachePath(str(cache_dir))
        # 记住登录态：cookie 必须强制落盘（默认策略在会话结束时可能丢）。
        profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
        )
        self._interceptor = _MediaRequestInterceptor(self)
        profile.setUrlRequestInterceptor(self._interceptor)
        self._profile = profile
        logger.debug("抖音 profile 就绪：%s", self._profile_dir)
        return profile

    def _ensure_page(self, profile: QWebEngineProfile) -> QWebEnginePage:
        if self._page is not None:
            return self._page
        # 刻意**不给** QObject 父对象：页面的销毁顺序必须由 shutdown() 控制
        # （父对象析构会按创建顺序删子对象，profile 会比 page 先死）。
        page = _QuietPage(profile)
        # 只取网络请求，不需要声音：静音避免真的在用户机器上放出声。
        page.setAudioMuted(True)
        page.loadFinished.connect(self._on_load_finished)
        page.urlChanged.connect(self._on_url_changed)
        self._page = page
        return page

    def _ensure_view(self, page: QWebEnginePage) -> QWebEngineView:
        if self._view is not None:
            return self._view
        view = QWebEngineView()
        # WA_DontShowOnScreen：让 WebEngine 认为窗口可见（渲染/媒体管线正常跑），
        # 但**不会**在桌面上弹出任何窗口，不打扰用户。
        view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        view.setPage(page)
        view.resize(2, 2)
        view.show()
        self._view = view
        return view

    # ------------------------------------------------------------------ 拦截
    def _on_network_request(self, url: str, first_party: str = "") -> None:
        """拦截器回调（可能不在 UI 线程）：只记录 + 发信号，不碰 QWidget。"""
        kind = classify_media_url(url)
        if not kind:
            return
        hit = ""
        with self._lock:
            if self._done:
                return
            if kind == "play" and not self._request_matches_target(first_party):
                # 上一页播放器的重试请求会晚到（实测连续抓取时 10ms 内到），
                # 不挡掉就会把**别的作品**的地址当成这一次的结果。
                logger.debug("忽略不属于当前作品的一等候选：first_party=%s", first_party[:100])
                return
            generation = self._generation
            if kind == "play":
                if self._play_url:
                    return
                self._play_url = url
                hit = url
            else:
                if url in self._candidates or len(self._candidates) >= MAX_CANDIDATES:
                    return
                self._candidates.append(url)
        if hit:
            logger.info("拦截到一等候选（aweme/v1/play），立即收尾")
            self._hit.emit(generation, hit)  # 排队投递回 UI 线程

    def _request_matches_target(self, first_party: str) -> bool:
        """这条请求是不是"当前这个作品"的页面发出的（调用方持有 ``_lock``）。

        判定用作品 id：目标 id 未知（短链/非视频页）时一律放行，宁可宽松也不
        误杀；已知时要求 ``first_party`` 里的 id 与目标一致，取不到 id 再用
        页面当前地址兜底。
        """
        target_id = self._aweme_id or extract_aweme_id(self._requested_url)
        if not target_id:
            return True
        request_id = extract_aweme_id(first_party)
        if request_id:
            return request_id == target_id
        page_id = extract_aweme_id(self._final_url)
        return not page_id or page_id == target_id

    def _on_play_hit(self, generation: int, url: str) -> None:
        if generation != self._generation:
            # 迟到的排队信号：属于上一次（已被取消/超时收尾）的抓取，丢弃。
            logger.debug("忽略过期的命中信号（代次 %s ≠ %s）", generation, self._generation)
            return
        self._emit_finished(ok=True, media_url=url)

    # ------------------------------------------------------------------ 页面信号
    def _on_url_changed(self, url: QUrl) -> None:
        self._final_url = url.toString()
        found = extract_aweme_id(self._final_url)
        if found:
            self._aweme_id = found

    def _on_load_finished(self, ok: bool) -> None:
        if self._view is not None:
            self._final_url = self._view.url().toString()
            found = extract_aweme_id(self._final_url)
            if found:
                self._aweme_id = found
        self._poll_title()
        if not ok:
            # 请求拦截发生在响应之前，loadFinished=False 不代表没抓到候选：
            # 给一个短暂的宽限期再收网，避免把已经拦到的地址丢掉。
            logger.debug("页面加载未成功，%s ms 后按现有候选收网", LOAD_FAILED_GRACE_MS)
            QTimer.singleShot(LOAD_FAILED_GRACE_MS, lambda: self._finish_from_state(LOAD_FAILED_ERROR))

    def _poll_title(self) -> None:
        page = self._page
        with self._lock:
            if self._done or page is None:
                return
        try:
            page.runJavaScript("document.title", self._store_title)
        except Exception:  # pragma: no cover - 页面已销毁时忽略
            logger.debug("读取标题失败", exc_info=True)

    def _store_title(self, result: object) -> None:
        title = normalize_title(str(result) if result is not None else "")
        if title and not self._title:
            self._title = title
            logger.debug("拿到标题：%s", title[:60])

    # ------------------------------------------------------------------ 收尾
    def _on_timeout(self) -> None:
        self._finish_from_state(TIMEOUT_ERROR)

    def _finish_from_state(self, empty_error: str) -> None:
        """按当前已拦截到的候选收尾（超时 / 加载失败 / 宽限期到点共用）。"""
        with self._lock:
            if self._done:
                return
            play = self._play_url
            candidates = list(self._candidates)
        if play:
            self._emit_finished(ok=True, media_url=play)
            return
        media = pick_media_url(candidates)
        if media:
            logger.info("没有 aweme/v1/play，退回 douyinvod 直链（二等候选）")
            self._emit_finished(ok=True, media_url=media)
            return
        self._emit_finished(ok=False, error=empty_error)

    def _emit_finished(self, *, ok: bool, media_url: str = "", error: str = "") -> None:
        """唯一出口：保证 ``finished`` 只发一次。"""
        with self._lock:
            if self._done:
                return
            self._done = True
            title = self._title
            aweme_id = self._aweme_id or extract_aweme_id(self._final_url)
        self._stop_timers()
        self._stop_loading()
        payload: dict[str, object] = {
            "ok": bool(ok),
            "media_url": media_url if ok else "",
            "title": title,
            "aweme_id": aweme_id,
            "error": "" if ok else (error or "抓取失败"),
        }
        logger.info(
            "抓取结束 ok=%s aweme_id=%s media=%s%s",
            payload["ok"],
            aweme_id or "-",
            (media_url[:110] + "…") if len(media_url) > 110 else media_url,
            "" if ok else f" error={payload['error']}",
        )
        self.finished.emit(payload)

    def _stop_loading(self) -> None:
        page = self._page
        if page is None:
            return
        try:
            page.triggerAction(QWebEnginePage.WebAction.Stop)
        except Exception:  # pragma: no cover
            logger.debug("停止页面加载失败", exc_info=True)
        try:
            # 导航到空白页销毁文档与媒体管线。不这么做的话，上一页的播放器会继续
            # 重试播放地址，**下一次** grab 可能在几十毫秒内就拿到上一页的 URL
            # （实测：连续抓两次时第二次 0.02s 命中，拿的是旧页面的请求）。
            page.setUrl(QUrl("about:blank"))
        except Exception:  # pragma: no cover - 页面已销毁时忽略
            logger.debug("清空页面失败", exc_info=True)

    def _stop_timers(self) -> None:
        for timer in (self._timeout_timer, self._title_timer):
            try:
                timer.stop()
            except Exception:  # pragma: no cover
                logger.debug("停止定时器失败", exc_info=True)
