"""下载服务（纯 Python，零 Qt 依赖，可脱离 GUI 独立运行）。

架构：

    submit() ─→ queue.Queue ─→ [worker 线程 × concurrency] ─→ ProcessRunner
                                    │                          └→ yt-dlp 子进程
                                    └→ 解析 stdout（进度/最终路径）→ 回调 + EventBus

三条硬约束（来自旧项目实战 + 交接包要求）：
1. **完成事件必须携带后处理之后的真实路径**，并做存在性校验（`verified`）；
2. 取消要终止**整棵进程树**（yt-dlp → ffmpeg），不留孤儿；
3. 路径安全：最终路径必须落在下载目录内（防 `..` / 绝对路径逃逸）。

最终路径的四重保险（照抄旧设计，多一层兜底更稳）：
① ``--print after_move:__DOWNLOADED_FILE__:%(filepath)s``
② ``[download] <path> has already been downloaded`` 正则
③ 后处理行里的 ``Destination:`` / ``Merging formats into``
④ 输出目录里"本次任务开始后最新出现的媒体文件"
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from app.services.downloader.image_models import ImageOptions
from app.services.downloader.image_pipeline import run_batch as run_image_batch
from app.services.downloader.image_pipeline import (
    run_prepared_posts as run_prepared_image_posts,
)
from app.services.downloader.instagram_images import (
    is_instagram_work_url,
    resolve_post_images,
)
from app.services.downloader.models import (
    assert_safe_output_dir,
    OUTPUT_TEMPLATE,
    QUALITY_FORMAT_SELECTORS,
    DownloadKind,
    DownloadOptions,
    DownloadProgress,
    DownloadResult,
    DownloadTask,
    TaskState,
)
from app.services.downloader.output_parser import parse_line
from app.services.downloader.process_runner import ProcessOutcome, ProcessRunner
from app.services.downloader import media_compat, proxy_routing, yt_toolchain
from app.services.downloader.url_classifier import (
    LinkGuess,
    guess_kind,
    is_unsupported_error,
)
from app.services.downloader.http_downloader import download_direct
from app.services.downloader.ytdlp_commands import (
    build_download_command,
    build_ffmpeg_convert_command,
    build_listing_command,
)
from app.services.events.event_bus import EventBus
from app.services.library.media_library import ORIGIN_COURSE, ORIGIN_IMAGE, ORIGIN_VIDEO

if TYPE_CHECKING:  # pragma: no cover - 只为类型标注，运行期不 import（避免环）
    from app.services.runlog.run_logger import RunLogger

# ---- 事件主题 --------------------------------------------------------------
TOPIC_DOWNLOAD_SUBMITTED: str = "download.submitted"
TOPIC_DOWNLOAD_STARTED: str = "download.started"
TOPIC_DOWNLOAD_PROGRESS: str = "download.progress"
TOPIC_DOWNLOAD_COMPLETED: str = "download.completed"
TOPIC_DOWNLOAD_FAILED: str = "download.failed"
TOPIC_DOWNLOAD_CANCELLED: str = "download.cancelled"

#: 认定为"下载产物"的扩展名（第四重兜底扫描用）
MEDIA_SUFFIXES: frozenset[str] = frozenset(
    {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".flac", ".wav", ".mov", ".avi", ".ts", ".jpg", ".png"}
)

#: yt-dlp 的中间态文件名：``x.temp.mp4``（下载中/合并中）、``x.f100026.mp4``
#: （单条音轨或视频轨，合并后应改名成最终文件）。两者都不是成品，扫目录时被
#: 认领就会把半截文件写进媒体库（1.5.1 事故里 6/18 条 final_path 指向这两种名字）。
INTERMEDIATE_NAME_RE: re.Pattern[str] = re.compile(r"\.temp\.|\.f\d+\.", re.IGNORECASE)

#: B 站 BV 号：``BV`` + 10 位 base58 字符（例：``BV1WyeG6hEnN``）。
_BV_ID_RE: re.Pattern[str] = re.compile(r"BV[0-9A-Za-z]{10}")

#: 老式 av 号：只用来**认出来**（进而走退化分支），不拿来匹配文件名（原因见
#: :func:`_video_id_of`）。
_AV_ID_RE: re.Pattern[str] = re.compile(r"(?<![0-9A-Za-z])av\d+", re.IGNORECASE)

#: 只有当地址确实是 B 站时才按 BV 号认领文件——别的站点碰巧出现的同形字符串
#: 不该把"退化兜底"改成"硬匹配失败"。
_BILIBILI_HOST_MARKERS: tuple[str, ...] = (
    "bilibili.com",
    "b23.tv",
    "bilibili.tv",
    "biliintl.com",
)


def _is_intermediate_media_name(name: str) -> bool:
    """文件名是否 yt-dlp 的中间态（``.temp.`` / ``.f<数字>.``）。"""
    return bool(INTERMEDIATE_NAME_RE.search(str(name or "")))


def _video_id_of(url: str) -> str:
    """从下载地址里取出**能用来校验文件归属**的 B 站视频 id；取不到返回 ``""``。

    只认 BV 号，三条理由：

    1. 落盘模板 ``"%(title).120s [%(id)s].%(ext)s"`` 里的 ``%(id)s`` 对 B 站
       单条视频**就是 BV 号**（yt-dlp ``BiliBiliIE`` 用 ``video_data['bvid']``
       当 id）；多 P 视频写成 ``BV1xx_p2``，用 substring 匹配照样命中。
    2. ``av`` 号**不能**直接拿去匹配：同一个提取器会把 ``av170001`` 规范化成
       ``BV...`` 再写进文件名，拿 ``av170001`` 去 ``in`` 文件名永远为假——那会把
       每一次 av 号下载都变成"找不到最终文件"，比错配更糟。所以 av 号只被识别
       （:data:`_AV_ID_RE`），随后走退化分支并落 WARNING。
    3. 非 B 站地址一律不猜：别的站点 id 在文件名里长什么样，这里没有依据。

    Args:
        url: 用户提交/扫描得到的下载地址（容忍没有 scheme 的写法）。

    Returns:
        命中的 ``BVxxxxxxxxxx``（大小写敏感，与文件名里的一致）；取不到是 ``""``。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    host = (parsed.netloc or parsed.path.split("/", 1)[0]).rsplit("@", 1)[-1]
    host = host.split(":", 1)[0].casefold()
    if not any(marker in host for marker in _BILIBILI_HOST_MARKERS):
        return ""
    match = _BV_ID_RE.search(text)
    return match.group(0) if match else ""


def _claimable_video_id(task: DownloadTask) -> tuple[str, str]:
    """这个任务能不能按 video id 认领文件；返回 ``(id, 不能时的原因)``。

    两道闸门，都是为了不让"更严格的匹配"把**正确**的行为变成失败：

    - 只有 :attr:`DownloadKind.VIDEO`（一条任务一个文件）才谈得上唯一归属。
      批量任务（主页 / 合集 / 课程）一次落多个文件，本来就没有"该任务的那个
      文件"，硬按 id 挑只会把成功的批量下载判成失败。
    - 落盘模板必须含 ``%(id)s``。课程会覆盖模板成「序号.标题.mp4」
      （``DownloadOptions.output_template``），文件名里根本没有 id。
    """
    if task.kind is not DownloadKind.VIDEO:
        return "", f"批量任务（kind={task.kind.value}）一个任务对应多个文件，无唯一归属"
    template = str(task.options.output_template or OUTPUT_TEMPLATE)
    if "%(id)" not in template:
        return "", f"落盘模板不含 %(id)s（{template}）"
    video_id = _video_id_of(task.url)
    if not video_id:
        if _AV_ID_RE.search(str(task.url or "")):
            return "", "地址是 av 号：yt-dlp 会把 aid 规范化成 BV 号，无法拿地址核对文件名"
        return "", "地址里没有可匹配的 B 站 BV 号"
    return video_id, ""


#: 单任务最多尝试次数（首次 + 1 次重试）
DEFAULT_MAX_ATTEMPTS: int = 2

#: 图片管线的哪些错误码意味着"这链接根本不是图片"——只有这些值得换成视频再试一次。
#: 网络 / HTTP / 限流 / 鉴权 / 写盘 / 太小 / 取消 这几类换类型也是白跑一轮网络。
_IMAGE_KIND_MISMATCH_CODES: tuple[str, ...] = (
    "IMAGE_NO_IMAGE_FOUND",    # 页面里找不到任何图片 → 很可能是视频页
    "IMAGE_NOT_AN_IMAGE",      # 拿到的字节不是有效图片 → 多半是视频直链
    "IMAGE_PAGE_PARSE_ERROR",  # 页面结构解析不出图 → 多半是播放器页
)


def _image_failure_suggests_wrong_kind(error: str) -> bool:
    """图片任务失败是否值得换成视频重试。

    为什么不能复用 :func:`is_unsupported_error`：图片管线（requests + PIL）抛的是
    ``ImagePipelineError``，文案是中文，只有 ``ImageBatchResult.error_summary`` 会把
    错误码写成 ``[IMAGE_xxx] 中文原因`` 前缀。拿英文关键词去匹配中文文案永远匹配不上，
    于是"图片猜错→换视频"这个方向会静默失效。这里按**错误码**判定，不依赖文案。

    白名单式（而不是黑名单排除）：未知错误码一律不兜底，宁可少试一次，
    也不要在一个网络故障上白打两轮。
    """
    text = (error or "").upper()
    if not text:
        return False
    return any(code in text for code in _IMAGE_KIND_MISMATCH_CODES)


#: yt-dlp 对「这个链接我根本认不出来」说的英文原文（出现在 ``ERROR:`` 行里）。
_UNSUPPORTED_URL_MARKER = "unsupported url"

#: 把它换成用户能照做的中文。
#: 为什么这两个模块**各写一份文案**而不是抽公共函数：``profile_scanner`` 是扫描
#: 通道、本模块是下载通道，两者只共享一句措辞、不共享任何状态；为了这一句去拉一条
#: 服务间依赖，会让"改个提示语"牵连两个模块的导入关系。允许重复这一句。
UNSUPPORTED_URL_HINT: str = (
    "该链接不被下载引擎识别。若这是主页/合集/播放列表，请用「主页批量」页签；"
    "若确认是单个视频，请检查链接是否完整（B 站可尝试去掉 /zh-Hans/ 这类语言前缀）。"
)


def _readable_error(raw: str) -> str:
    """把 yt-dlp 的英文报错换成用户能照做的中文；认不出来的**原样**返回。

    只翻译 ``Unsupported URL`` 这一类（用户误把合集/主页链接粘进「视频下载」时的
    主要出口）。翻译后的中文里有"不被下载引擎识别"，``url_classifier`` 的
    ``_UNSUPPORTED_KEYWORDS`` 认得它，所以「智能下载」的换类型兜底不受影响。
    """
    if not raw:
        return ""
    if _UNSUPPORTED_URL_MARKER in raw.casefold():
        return UNSUPPORTED_URL_HINT
    return raw


@dataclass
class _WorkerContext:
    """worker 线程共享状态。"""

    stop: threading.Event = field(default_factory=threading.Event)


class DownloaderService:
    """下载队列 + 执行器。

    Args:
        event_bus: 事件总线（可选；V4 的表格与 V5 的入库都订阅它）。
        runner_factory: 生成 ``ProcessRunner`` 的工厂（测试注入 fake）。
        max_attempts: 失败重试次数上限（含首次）。
    """

    def __init__(
        self,
        *,
        event_bus: EventBus | None = None,
        runner_factory: Callable[[], ProcessRunner] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        run_logger: "RunLogger | None" = None,
        proxy_resolver: Callable[[str], str] | None = None,
        compat_prober: "Callable[[str], Any] | None" = None,
    ) -> None:
        self._logger = logging.getLogger("unifiedmedia.downloader.service")
        self.bus = event_bus
        self._runner_factory = runner_factory or ProcessRunner
        self._max_attempts = max(1, int(max_attempts))
        # 运行日志落盘（默认 None＝一行都不写，1.5.2 的行为不变）
        self._run_log: "RunLogger | None" = run_logger
        #: 运行日志「预期条数」：并发提交时先完成的任务会把计数推到一半，
        #: 只有达到预期条数且没有未终态任务才写结论（见 ``_maybe_end_run_log``）。
        self._run_log_expected: int | None = None
        #: 是否由服务层自动收尾（GUI 走 True；CLI 走 False，自己决定停止原因）。
        self._run_log_auto_finish: bool = False
        # 代理解析（socks5 → 同端口 HTTP 降级 + 探测失败回落原始串）。
        # 传 ``None`` 用默认实现；显式传一个恒等函数即可完全关闭（1.5.2 等价）。
        self._proxy_resolver: Callable[[str], str] | None = (
            proxy_resolver if proxy_resolver is not None else proxy_routing.resolve_proxy_text
        )
        #: 产物兼容性探测（``Callable[[str], ProbeOutcome]``）。
        #: **默认 None = 不探测**：库层不替调用方起 ffprobe 子进程（离线测试、无
        #: 媒体产物的场景都不该被拖进来）；真实应用在入口注入 ``media_compat.probe_media``
        #: 后才默认开启"检查 + 日志"。注入与否都不改变下载结果本身。
        self._compat_prober: "Callable[[str], Any] | None" = compat_prober
        #: "没装 ffprobe" 只提示一次（每条任务刷一遍会把日志面板淹掉）
        self._compat_unknown_warned: bool = False

        self._queue: "queue.Queue[DownloadTask | None]" = queue.Queue()
        self._tasks: dict[str, DownloadTask] = {}
        self._task_order: list[str] = []
        self._runners: dict[str, ProcessRunner] = {}
        self._workers: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._concurrency = 1
        self._idle = threading.Event()
        self._idle.set()

        # 回调（UI 桥接 Qt 信号用；服务层不认识 Qt）
        self.on_progress: Callable[[DownloadTask, DownloadProgress], None] | None = None
        self.on_completed: Callable[[DownloadTask, DownloadResult], None] | None = None
        self.on_failed: Callable[[DownloadTask, str], None] | None = None
        self.on_log: Callable[[DownloadTask, str], None] | None = None

    # ---- 提交 -----------------------------------------------------------
    def submit(
        self,
        url: str,
        options: DownloadOptions,
        *,
        kind: DownloadKind | None = None,
        title: str = "",
        smart: bool = False,
    ) -> DownloadTask:
        """提交一个下载任务并唤醒 worker。

        ``smart=True`` 时**忽略** ``kind``，改用 :func:`guess_kind` 的离线初判决定
        先试哪种下载器（猜错由 :meth:`_apply_fallback` 在失败后换一次）。
        其余行为（加锁、入队、publish SUBMITTED）与 ``smart=False`` 完全一致。
        """
        effective_kind = kind or options.kind
        if smart:
            effective_kind = self._kind_from_guess(url)
        # ★ 代理解析只改「怎么用代理」，不改「用不用」：没配代理时这一步返回空串，
        #   ``options`` 对象与 tokens 全部原样（1.5.2 行为不变）。
        # ★ 这里只做**零成本格式判定**（空串 / 明显非法格式立刻可判）；真正的
        #   DNS+TCP 探测（最坏 2×1.5s）推迟到 worker 线程（见 ``_apply_task_proxy``），
        #   否则配了黑洞 socks5 时用户一点「开始下载」界面就冻住。
        normalized = options.normalized()
        decision = proxy_routing.prefilter_proxy_text(normalized.proxy)
        if decision.text != normalized.proxy:
            normalized = replace(normalized, proxy=decision.text)
        task = DownloadTask(
            url=str(url),
            options=normalized,
            kind=effective_kind,
            title=title,
            smart=bool(smart),
        )
        # 非 dataclass 字段：只给 worker 一个"还需不需要探测"的标记（不进 as_dict）
        task._proxy_needs_probe = bool(decision.needs_probe)  # type: ignore[attr-defined]
        with self._lock:
            self._tasks[task.task_id] = task
            self._task_order.append(task.task_id)
            self._ensure_workers(task.options.concurrency)
            self._idle.clear()
        self._queue.put(task)
        self._publish(TOPIC_DOWNLOAD_SUBMITTED, task)
        if smart:
            self._logger.info(
                "提交智能任务 %s：%s → 先按 %s 下载", task.task_id, url, task.kind.value
            )
        else:
            self._logger.info("提交任务 %s：%s", task.task_id, url)
        return task

    @staticmethod
    def _kind_from_guess(url: str) -> DownloadKind:
        """``LinkGuess`` → ``DownloadKind``（只映射 VIDEO / IMAGE 两种）。"""
        return DownloadKind.IMAGE if guess_kind(url) == LinkGuess.IMAGE else DownloadKind.VIDEO

    def _resolve_proxy(self, raw: str) -> str:
        """把代理串定型（降级后的串 / 探测失败时的原始串）。

        ★ **只在 worker / 扫描线程调用**：这一步会 DNS + TCP（最坏 2×1.5s），
        放在 GUI 线程会让界面冻结。提交侧走
        :func:`~app.services.downloader.proxy_routing.prefilter_proxy_text`。

        - 空串 → 立即返回空串（**不探测**，行为与 1.5.2 一致）；
        - 解析异常 → 回落原始串，绝不让"代理探测"这一层把任务拦死。
        """
        resolver = self._proxy_resolver
        if resolver is None:
            return raw
        try:
            return resolver(str(raw or ""))
        except Exception:  # noqa: BLE001 - 解析层出问题也要能继续下载
            self._logger.warning("代理解析失败（已回落到原始代理串）", exc_info=True)
            return str(raw or "")

    def _apply_task_proxy(self, task: DownloadTask) -> None:
        """worker 线程里做真正的代理解析（探测 + SOCKS5→同端口 HTTP 降级）。

        为什么必须在 worker 里做：:func:`proxy_routing.resolve_proxy_text` 会
        DNS + TCP，超时 1.5s、socks5 还可能多探一次（合计 ≤3s）。这个等待放在
        提交路径上就是"点开始下载界面卡三秒"。

        语义保持不变：
        - 没配代理 → ``prefilter`` 已经定成空串，这里直接跳过（零探测）；
        - 格式明显非法 → 同样跳过探测，原串交给下载器报错；
        - 探测失败/超时/异常 → 回落原始串 + WARNING（**不阻断下载**）。
        """
        if not bool(getattr(task, "_proxy_needs_probe", False)):
            return
        # 标记先清掉：即使下面抛异常，同一任务也不会在兜底重试里再探一遍
        try:
            task._proxy_needs_probe = False  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 标记清不掉不影响下载
            pass
        raw = str(task.options.proxy or "")
        resolved = self._resolve_proxy(raw)
        if resolved != raw:
            task.options = replace(task.options, proxy=resolved)

    def submit_many(self, urls: Iterable[str], options: DownloadOptions, *, kind: DownloadKind | None = None) -> list[DownloadTask]:
        return [self.submit(url, options, kind=kind) for url in urls]

    # ---- 运行日志（可选；未接入时全部是空操作，1.5.2 行为不变）----------
    @property
    def run_log_path(self) -> str:
        """当前运行日志文件路径（未接入时为空串）。"""
        run_log = self._run_log
        return str(run_log.path) if run_log is not None else ""

    def attach_run_log(self, run_logger: "RunLogger | None") -> None:
        """接入 / 摘除运行日志（传 ``None`` 等于关闭，不会关闭原 logger）。"""
        with self._lock:
            self._run_log = run_logger

    def begin_run_log(
        self,
        log_dir: Path | str | None = None,
        *,
        prefix: str = "run",
        title: str = "",
        total: int | None = None,
        extra: Mapping[str, Any] | None = None,
        auto_finish: bool = False,
    ) -> str:
        """开一个新的运行日志并接入；返回文件路径。

        默认目录是 ``AppPaths.logs_dir``（``%LOCALAPPDATA%\\UnifiedMedia\\logs``）。
        任何失败都只记一条 warning 并返回空串——运行日志不能挡住下载。

        Args:
            auto_finish: ``True`` 时，**服务层自己**在"全部任务终态且结果条数
                达到 ``total``"后写结论并关闭（GUI 走这条：GUI 只订阅了
                completed/failed 两路信号，数不出"真的全结束了"）。
                ``False``（默认）时由调用方显式 :meth:`end_run_log`
                （CLI 要自己决定停止原因，行为与 1.5.2 一致）。

        ★ 已经有一份活跃运行时**复用**它（把新批次并入同一次运行），而不是另开
        一个文件：另开会把"上一批还没结束的任务"的记录留在旧文件里，而旧文件
        已经被写上结论，等于把一次运行劈成两半、两边都不完整。
        """
        with self._lock:
            active = self._run_log
        if active is not None and not active.closed:
            if total is not None:
                self._run_log_expected = int(self._run_log_expected or 0) + max(0, int(total))
            if auto_finish:
                self._run_log_auto_finish = True
            try:
                active.info(f"【并入新任务】{title}".rstrip() + (f"（新增 {int(total)} 条）" if total else ""))
            except Exception:  # noqa: BLE001 - 写日志失败不影响提交
                pass
            self._backfill_run_log()
            self._maybe_end_run_log()
            return str(active.path)
        try:
            from app.services.runlog.run_logger import open_run_log

            run_log = open_run_log(
                Path(log_dir) if log_dir is not None else None,
                prefix=prefix,
                title=title,
                batch_size=total,
                extra=extra,
            )
        except Exception:  # noqa: BLE001 - 初始化失败不影响下载
            self._logger.warning("运行日志初始化失败（已忽略）", exc_info=True)
            return ""
        self.attach_run_log(run_log)
        self._run_log_expected = None if total is None else max(0, int(total))
        self._run_log_auto_finish = bool(auto_finish)
        # 日志开起来之前就已经终态的任务（极快任务 / 先提交后开日志）补记一条
        self._backfill_run_log()
        self._maybe_end_run_log()
        return str(run_log.path)

    def end_run_log(self, *, reason: str = "completed") -> None:
        """写批次结束结论并关闭运行日志（重复调用安全）。"""
        with self._lock:
            run_log = self._run_log
            self._run_log = None
            self._run_log_expected = None
            self._run_log_auto_finish = False
        if run_log is None:
            return
        try:
            run_log.finish(reason=reason)
        except Exception:  # noqa: BLE001 - 收尾失败不影响退出
            self._logger.warning("运行日志收尾失败（已忽略）", exc_info=True)
            try:
                run_log.close()
            except Exception:  # noqa: BLE001
                pass

    def _backfill_run_log(self) -> None:
        """把"日志开起来之前就已经终态"的任务补记进当前运行日志。

        没有这一步，``begin_run_log`` 必须在**提交之前**调用，否则极快任务的
        结果会落在"日志还不存在"的窗口里，结论计数永远达不到预期、日志不收盘。
        """
        if self._run_log is None:
            return
        for task in self.tasks():
            if not task.state.is_terminal:
                continue
            if getattr(task, "_run_log_recorded", False):
                continue
            self._log_task_result(task)

    def _maybe_end_run_log(self) -> None:
        """``auto_finish`` 模式下：全部终态且条数达标时自动写结论并关闭。

        为什么放在服务层而不是 GUI：终态有成功/失败/取消三种来源（取消还可能
        是 PENDING 被标、或运行中被 kill 后由 worker 收尾），GUI 只订阅了
        completed/failed 两路信号，靠它数不出"真的全结束了"。
        """
        if not self._run_log_auto_finish:
            return
        run_log = self._run_log
        if run_log is None:
            return
        expected = self._run_log_expected
        try:
            recorded = sum(run_log.counts.values())
        except Exception:  # noqa: BLE001
            return
        if expected is not None and recorded < expected:
            return
        with self._lock:
            pending = [t for t in self._tasks.values() if not t.state.is_terminal]
        if pending:
            return
        self.end_run_log(reason="completed")

    def _log_task_result(self, task: DownloadTask) -> None:
        """每条结果：任务进入终态后写一行（未接入运行日志时立即返回）。"""
        run_log = self._run_log
        if run_log is None or not task.state.is_terminal:
            return
        if getattr(task, "_run_log_recorded", False):
            return
        detail: dict[str, Any] = {"task": task.task_id, "attempts": task.attempts}
        if task.kind is not None:
            detail["kind"] = task.kind.value
        try:
            run_log.record_result(
                task.title or task.url or task.task_id,
                state=task.state.value,
                url=task.url,
                error=task.error or "",
                detail=detail,
                final_path=task.final_path or "",
            )
            task._run_log_recorded = True  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 写日志绝不打断下载
            pass

    # ---- 查询 -----------------------------------------------------------
    @property
    def runner_factory(self) -> Callable[[], ProcessRunner]:
        """暴露 runner 工厂：主页扫描等旁路功能复用它。

        这样测试注入的 ``FakeRunner`` 对扫描同样生效（扫描与下载共用一套
        子进程执行器），也让扫描不必自己再解析一次启动器。
        """
        return self._runner_factory

    def tasks(self) -> list[DownloadTask]:
        with self._lock:
            return [self._tasks[task_id] for task_id in self._task_order]

    def task(self, task_id: str) -> DownloadTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def active_count(self) -> int:
        return sum(1 for task in self.tasks() if not task.state.is_terminal)

    def results(self) -> dict[str, DownloadResult]:
        """已完成任务的结果（CLI 用）。"""
        out: dict[str, DownloadResult] = {}
        for task in self.tasks():
            if task.state is TaskState.COMPLETED:
                out[task.task_id] = DownloadResult(
                    ok=True, final_path=task.final_path,
                    verified=bool(task.final_path) and Path(task.final_path).is_file(),
                    attempts=task.attempts,
                    files=list(task.files),
                )
            elif task.state is TaskState.FAILED:
                out[task.task_id] = DownloadResult(ok=False, error=task.error, attempts=task.attempts)
            elif task.state is TaskState.CANCELLED:
                out[task.task_id] = DownloadResult(ok=False, error="已取消", attempts=task.attempts)
        return out

    # ---- 取消 -----------------------------------------------------------
    def cancel(self, task_id: str) -> bool:
        """取消任务：排队中的直接标记，运行中的终止进程树。"""
        task = self.task(task_id)
        if task is None or task.state.is_terminal:
            return False
        task.cancel_requested = True
        runner = self._runners.get(task_id)
        if runner is not None:
            runner.cancel()
        if task.state is TaskState.PENDING:
            task.mark_cancelled()
            self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
        return True

    def cancel_all(self) -> int:
        count = 0
        for task in self.tasks():
            if not task.state.is_terminal and self.cancel(task.task_id):
                count += 1
        return count

    def shutdown(self, timeout: float = 5.0) -> None:
        """停止队列：取消所有任务并结束 worker 线程。"""
        self.cancel_all()
        with self._lock:
            workers = list(self._workers)
        for _ in workers:
            self._queue.put(None)
        deadline = time.time() + timeout
        for worker in workers:
            remaining = max(0.05, deadline - time.time())
            worker.join(timeout=remaining)
        with self._lock:
            self._workers.clear()
        # 批次结束结论：进程/任务都收尾了再写，计数才是最终的
        self.end_run_log(reason="shutdown")

    def wait(self, timeout: float | None = None) -> bool:
        """等待全部任务进入终态（CLI/测试用）。返回是否全部完成。"""
        return self._idle.wait(timeout)

    # ---- worker ---------------------------------------------------------
    def _ensure_workers(self, concurrency: int) -> None:
        with self._lock:
            self._concurrency = max(1, min(8, int(concurrency or 1)))
            while len(self._workers) < self._concurrency:
                thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"dl-worker-{len(self._workers) + 1}",
                    daemon=True,
                )
                self._workers.append(thread)
                thread.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            task = item
            try:
                if task.cancel_requested:
                    task.mark_cancelled()
                    self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
                else:
                    self._run_task(task)
            except Exception as exc:  # noqa: BLE001 - worker 绝不因单任务异常退出
                self._logger.exception("任务执行异常：%s", task.task_id)
                task.mark_failed(str(exc))
                self._publish(TOPIC_DOWNLOAD_FAILED, task)
            finally:
                # 每条结果：任务已进入终态（成功/失败/取消），落一行运行日志
                try:
                    self._log_task_result(task)
                except Exception:  # noqa: BLE001 - 日志问题绝不拖垮 worker
                    self._logger.warning("运行日志记录失败（已忽略）", exc_info=True)
                # 全部任务都终态后自动写结论（未接入运行日志时是空操作）
                try:
                    self._maybe_end_run_log()
                except Exception:  # noqa: BLE001
                    self._logger.warning("运行日志收尾失败（已忽略）", exc_info=True)
                self._queue.task_done()
                if self.active_count() == 0:
                    self._idle.set()

    def _run_task(self, task: DownloadTask) -> None:
        """执行任务；smart 任务失败且属"不支持该链接"时换另一种 kind 重试一次。

        两个分支各自负责自己的收尾（成功 / 失败 / 取消都已在内部 publish 并 return），
        所以这里只需要在它们返回后判断"要不要换类型再跑一遍"。

        ★ 代理解析在这里（worker 线程）做一次：探测的 DNS/TCP 等待绝不能落在
        GUI 线程上（见 :meth:`_apply_task_proxy`）。放在 ``while`` 之前，兜底
        重试沿用同一份解析结果，不会因为换 kind 再探一遍。
        """
        self._apply_task_proxy(task)
        while True:
            if task.kind is DownloadKind.IMAGE:
                self._run_image_task(task)
            elif task.kind is DownloadKind.DIRECT:
                self._run_direct_task(task)
            else:
                self._run_video_task(task)
            if not self._should_fallback(task):
                return
            self._apply_fallback(task)

    # ---- 智能兜底（smart=True 专用；非 smart 任务永不进入这里）----------
    def _should_fallback(self, task: DownloadTask) -> bool:
        """只有 smart 任务、还没用掉兜底、且失败原因是"这链接处理不了"才换类型。

        ``is_unsupported_error`` 已排除画质不可用 / 网络超时 / 需要登录 /
        HTTP 403/404/429 / DRM —— 那些换 kind 只会再失败一次，白耗一轮网络。
        """
        if not task.smart or task.fallback_used:
            return False
        # 防御：PROFILE / PLAYLIST / COURSE / CONVERT 是批量或转码入口，
        # 猜类型没有意义；猜类型本身也只产出 VIDEO / IMAGE 两种。
        if task.kind not in (DownloadKind.VIDEO, DownloadKind.IMAGE):
            return False
        if task.state is not TaskState.FAILED or task.cancel_requested:
            return False
        if task.kind is DownloadKind.IMAGE:
            # ★ 图片管线走 requests + PIL，报错是中文 + ``[IMAGE_xxx]`` 码，
            #   **命中不了** is_unsupported_error 的英文关键词白名单。
            #   若这里也走那条判定，"图片猜错→换视频"这个方向永远不生效
            #   （实测：真实失败文案是"[IMAGE_NO_IMAGE_FOUND] 没找到图片"）。
            return _image_failure_suggests_wrong_kind(task.error or "")
        return is_unsupported_error(task.error or "")

    def _apply_fallback(self, task: DownloadTask) -> None:
        """换一种 kind 重新跑**同一个任务**（task_id 不变，UI 表格那一行不换）。

        线程安全：沿用现有"worker 线程直接改 task 字段"的模式（``mark_running`` /
        ``mark_progress`` 同样如此），未引入新的共享状态，因此不加额外锁。
        唯一跨线程的可见性依赖 ``self._lock`` 保护的 ``_tasks`` 注册与事件总线。
        """
        previous = task.kind
        # 失败原因要在 ③ 清空之前抓下来，否则日志里只剩"换成什么"、没有"为什么换"
        reason = task.error or ""
        # ① 标记兜底已用掉：切换后再失败，_should_fallback 直接返回 False（只兜一次）
        task.fallback_used = True
        # ② VIDEO ↔ IMAGE（其它 kind 在 _should_fallback 里已被挡掉）
        task.kind = (
            DownloadKind.IMAGE if previous is DownloadKind.VIDEO else DownloadKind.VIDEO
        )
        # ③ 状态回到"等待中"，清掉上一轮的失败痕迹
        task.state = TaskState.PENDING
        task.error = ""
        task.message = ""
        # ④ 尝试次数归零：否则 _run_video_task 的
        #    `while task.attempts < self._max_attempts` 直接不进循环，兜底变空操作
        task.attempts = 0
        # ⑤ 进度字段重置：否则 UI 会看到"100% 之后又从 0 开始下"
        task.progress = 0.0
        task.speed = ""
        task.eta = ""
        task.stage = ""
        # ⑤b 进度日志的分档游标（_execute 里按 10% 打一条）也要归零，
        #     否则换了下载器后前 90% 的进度日志会被静默丢掉
        task._last_logged_bucket = -1  # type: ignore[attr-defined]
        # ⑥ 让 UI 知道"同一个任务重新开始了"
        self._logger.info(
            "智能兜底 %s：按 %s 失败（%s）→ 改用 %s 重试一次",
            task.task_id,
            previous.value,
            reason or "未给出原因",
            task.kind.value,
        )
        # ⑦ finished_at 必须清空：否则 duration 会把上一轮失败的耗时算进去
        task.finished_at = None
        self._publish(TOPIC_DOWNLOAD_STARTED, task)

    # ---- 直链下载（DownloadKind.DIRECT 专用，不走 yt-dlp）----------------
    def _run_direct_task(self, task: DownloadTask) -> None:
        """已知直链（抖音等）：地址自带签名，用 requests 流式搬运，无需任何认证。

        为什么单独一条管线：yt-dlp 的 Douyin 提取器缺接口签名参数（实测即使给
        完整登录 cookie 仍报 "Fresh cookies ... are needed"）。真实地址由 UI 层的
        内嵌浏览器换出来后，服务层只剩"把字节搬到磁盘"这件事。
        """
        task.mark_running()
        self._publish(TOPIC_DOWNLOAD_STARTED, task)
        if task.cancel_requested:
            task.mark_cancelled()
            self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
            return

        def on_progress(percent: float, done: int, total: int) -> None:
            progress = DownloadProgress(
                percent=float(percent),
                downloaded=str(done),
                total=str(total) if total else "",
                stage="downloading",
            )
            task.mark_progress(progress)
            self._publish(TOPIC_DOWNLOAD_PROGRESS, task)
            if self.on_progress is not None:
                self._safe(self.on_progress, task, progress)

        result = download_direct(
            task.url,
            Path(task.options.output_dir),
            filename_hint=task.title,
            proxy=str(task.options.proxy or ""),
            referer=str(task.options.referer or ""),
            on_progress=on_progress,
            should_stop=lambda: task.cancel_requested,
        )

        if task.cancel_requested:
            task.mark_cancelled()
            self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
            return
        if result.ok:
            task.files = [result.final_path] if result.final_path else []
            task.mark_completed(result.final_path)
            payload = DownloadResult(
                ok=True,
                final_path=result.final_path,
                verified=bool(result.final_path) and Path(result.final_path).is_file(),
                attempts=1,
                files=list(task.files),
            )
            self._publish(TOPIC_DOWNLOAD_COMPLETED, task)
            if self.on_completed is not None:
                self._safe(self.on_completed, task, payload)
            return
        task.mark_failed(result.error)
        self._publish(TOPIC_DOWNLOAD_FAILED, task)
        if self.on_failed is not None:
            self._safe(self.on_failed, task, result.error)

    def _run_video_task(self, task: DownloadTask) -> None:
        """yt-dlp 路径（原有逻辑，逐字未改，只是从 ``_run_task`` 搬出来）。"""
        while task.attempts < self._max_attempts and not task.cancel_requested:
            task.mark_running()
            self._publish(TOPIC_DOWNLOAD_STARTED, task)
            outcome = self._execute(task)
            if task.cancel_requested or outcome.cancelled:
                task.mark_cancelled()
                self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
                return
            if outcome.exit_code == 0:
                final_path = self._resolve_final_path(task, outcome)
                if final_path is None:
                    task.mark_failed("下载进程成功但未找到最终文件")
                    self._publish(TOPIC_DOWNLOAD_FAILED, task)
                    return
                task.mark_completed(final_path)
                # 产物兼容性检查（PR 能否直接导入）。默认只落中文提示，不转换；
                # 内部自己兜住异常，检查失败绝不影响"已完成"这个结论。
                self._report_compatibility(task, final_path)
                # 成功也值得看一眼：YouTube 缺 Deno/PO Token 时会"降级成功"，
                # 用户拿到的是低画质文件却没被告知——这里落一条 WARNING。
                self._note_youtube_degradation(task, outcome)
                result = DownloadResult(
                    ok=True, final_path=final_path,
                    verified=Path(final_path).is_file(),
                    attempts=task.attempts, exit_code=outcome.exit_code,
                )
                self._publish(TOPIC_DOWNLOAD_COMPLETED, task)
                if self.on_completed is not None:
                    self._safe(self.on_completed, task, result)
                return
            # 失败：还有剩余尝试次数就重试
            if task.attempts < self._max_attempts:
                self._logger.warning("任务 %s 第 %d 次失败，准备重试", task.task_id, task.attempts)
                continue
            error = self._explain_failure(task, self._error_from_outcome(outcome), outcome)
            task.mark_failed(error)
            self._publish(TOPIC_DOWNLOAD_FAILED, task)
            if self.on_failed is not None:
                self._safe(self.on_failed, task, error)
            return

    # ---- YouTube 外部组件（Deno / PO Token）：只检测 + 提示，不改下载参数 ----
    def _explain_failure(self, task: DownloadTask, error: str, outcome: ProcessOutcome) -> str:
        """失败错误里补可操作提示（YouTube 组件 / Instagram 视频），其余原样返回。

        不注入任何 yt-dlp 参数、不改默认画质：组件齐不齐，命令逐字相同。
        """
        url = str(getattr(task, "url", "") or "")
        text = error
        if "instagram." in url.casefold():
            try:
                # 局部 import：只有 Instagram 的失败才需要这份翻译，下载主路径
                # 不该为了它把 gallery-dl / 图片管线拖进模块导入期。
                from app.services.downloader.instagram_scanner import (
                    friendly_instagram_media_error,
                )

                text = friendly_instagram_media_error(text)
            except Exception as exc:  # noqa: BLE001 - 翻译失败必须退回原文
                self._logger.warning(
                    "Instagram 错误翻译失败（已退回原文）：%s", type(exc).__name__
                )
        try:
            return yt_toolchain.explain_download_error(
                text,
                url=url,
                lines=getattr(outcome, "lines", None),
            )
        except Exception as exc:  # noqa: BLE001 - 解释失败必须退回原文
            self._logger.warning("错误解释失败（已退回原文）：%s", type(exc).__name__)
            return text

    def _note_youtube_degradation(self, task: DownloadTask, outcome: ProcessOutcome) -> None:
        """下载**成功**但观测到降级特征时落 WARNING（组件齐全就只记 info）。"""
        try:
            marker = yt_toolchain.degradation_marker(getattr(outcome, "lines", ()) or ())
        except Exception:  # noqa: BLE001
            return
        if not marker:
            return
        status = yt_toolchain.detect_toolchain()
        if status.complete:
            self._logger.info("yt-dlp 提示格式可能不全（组件齐全，原因待查）：%s", marker)
            return
        self._logger.warning(
            "YouTube 已降级到可用格式：%s（缺少 %s；%s）",
            marker,
            "、".join(status.missing()),
            str(getattr(task, "url", "") or ""),
        )

    # ---- 产物兼容性检查（缺口：下载完成即结束，没有任何 PR 兼容性判断）----
    def _report_compatibility(self, task: DownloadTask, final_path: str) -> None:
        """检查产物能否被 PR 直接打开，不兼容时给中文提示 + 建议动作。

        **默认行为**：只检查 + 写日志，用户的文件一个字节都不动。自动修复必须由
        ``DownloadOptions.auto_convert_incompatible`` 显式开启（默认 False）。

        未注入 ``compat_prober``（库层默认）时直接返回：不在测试 / 无 ffprobe 的
        环境里替调用方起子进程。
        """
        prober = self._compat_prober
        if prober is None or not final_path:
            return
        try:
            outcome = prober(final_path)
        except Exception as exc:  # noqa: BLE001 - 探测失败不许影响下载结论
            self._logger.warning(
                "产物兼容性探测失败（已忽略）：%s: %s", type(exc).__name__, exc
            )
            return

        report = media_compat.assess_compatibility(
            getattr(outcome, "probe", None), error=str(getattr(outcome, "error", "") or "")
        )
        auto_convert = bool(getattr(task.options, "auto_convert_incompatible", False))
        action = media_compat.compat_action(report, auto_convert=auto_convert)

        if action == "none":
            if report.unknown and not self._compat_unknown_warned:
                # 只提示一次：ffprobe 缺失是环境问题，每条任务刷一遍没有信息量
                self._compat_unknown_warned = True
                message = media_compat.format_compat_report(report, source=final_path)
                self._emit_task_log(task, message)
                self._logger.warning("产物兼容性未检查：%s", report.error or "原因未知")
            return

        message = media_compat.format_compat_report(report, source=final_path)
        self._emit_task_log(task, message)
        self._logger.warning(
            "产物兼容性不通过：%s（方案 %s：%s）",
            Path(final_path).name,
            report.plan,
            "、".join(report.issue_fields()),
        )
        if action == "convert":
            self._auto_convert_product(task, report, final_path)

    def _emit_task_log(self, task: DownloadTask, message: str) -> None:
        """写进任务日志（UI 经 ``on_log`` 桥到日志面板 + 运行日志文件）。"""
        if self.on_log is not None:
            self._safe(self.on_log, task, message)
            return
        self._logger.info("[%s] %s", task.task_id, message)

    def _auto_convert_product(self, task: DownloadTask, report: Any, source: str) -> None:
        """显式开启自动修复后的执行（产物另存 ``<stem>_pr.mp4``，原文件保留）。"""
        target = media_compat.default_fix_target(source)
        try:
            command = media_compat.build_fix_command(source, target, report.plan)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("自动修复命令构造失败：%s", exc)
            return
        if not command:
            return
        runner = self._runner_factory()
        try:
            outcome = runner.run(command)
        except Exception as exc:  # noqa: BLE001
            self._emit_task_log(task, f"自动修复失败：{type(exc).__name__}: {exc}")
            return
        if outcome.exit_code == 0 and Path(target).is_file():
            task.files = [*task.files, str(target)]
            self._emit_task_log(task, f"已自动修复并另存：{target}")
            self._logger.info("自动修复完成：%s", target)
            return
        self._emit_task_log(
            task, f"自动修复失败：{self._error_from_outcome(outcome)}（原文件保留）"
        )

    # ---- 图片管线（DownloadKind.IMAGE 专用，不走 yt-dlp）----------------
    @staticmethod
    def _image_options(task: DownloadTask) -> ImageOptions:
        """`DownloadOptions` → `ImageOptions`（唯一一处映射，UI 接口保持不变）。"""
        edge = int(task.options.min_image_size or 0)
        return ImageOptions(
            output_dir=Path(task.options.output_dir),
            concurrency=int(task.options.image_concurrency or 4),
            per_link_folder=bool(task.options.per_link_folder),
            min_width=edge,
            min_height=edge,
            retries=max(1, int(task.options.retries or 1)),
            proxy=str(task.options.proxy or ""),
        ).normalized()

    def _run_image_task(self, task: DownloadTask) -> None:
        """图片任务：调 :func:`image_pipeline.run_batch`，结果折算成 `DownloadResult`。

        - ``final_path``：``per_link_folder`` 时给**子目录**，否则给首张文件；
        - ``files``：本次落地的全部文件（UI 用它显示"结果 N 张"）；
        - 单张失败只减少 ``files`` 的数量，不会让整个任务失败（除非一张都没成）。
        """
        task.mark_running()
        self._publish(TOPIC_DOWNLOAD_STARTED, task)
        if task.cancel_requested:
            task.mark_cancelled()
            self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
            return
        try:
            safe_dir = assert_safe_output_dir(task.options.output_dir)
            safe_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001 - 目录不合法要变成可读的任务失败
            task.mark_failed(str(exc))
            self._publish(TOPIC_DOWNLOAD_FAILED, task)
            if self.on_failed is not None:
                self._safe(self.on_failed, task, str(exc))
            return

        options = self._image_options(task)
        # Instagram 作品：页面解析改由 gallery-dl 完成（登录墙后面的直链 HTML 里没有），
        # 且每个作品必须有独立子目录（目录名 = shortcode，同名不覆盖、便于按作品去重），
        # 所以即使 UI 没勾「每链接一个子目录」也强制打开。
        instagram_work = is_instagram_work_url(task.url)
        if instagram_work:
            options.per_link_folder = True
        last_bucket = -1

        def on_image_progress(event: Any) -> None:
            nonlocal last_bucket
            progress = DownloadProgress(
                percent=float(event.percent),
                downloaded=str(event.done),
                total=str(event.total),
                stage=event.stage,
            )
            task.mark_progress(progress)
            bucket = int(progress.percent // 10)
            if bucket > last_bucket:
                last_bucket = bucket
                self._logger.info(
                    "图片进度 %s：%.1f%%（%s）", task.task_id, progress.percent, event.message
                )
            self._publish(TOPIC_DOWNLOAD_PROGRESS, task)
            if self.on_progress is not None:
                self._safe(self.on_progress, task, progress)
            if event.message and self.on_log is not None:
                self._safe(self.on_log, task, event.message)

        try:
            if instagram_work:
                post = resolve_post_images(
                    task.url,
                    cookie_file=str(task.options.cookie_file or ""),
                    proxy=str(task.options.proxy or ""),
                    timeout=options.timeout,
                )
                batch = run_prepared_image_posts(
                    [post.post],
                    options,
                    on_image_progress,
                    should_stop=lambda: task.cancel_requested,
                )
            else:
                batch = run_image_batch(
                    [task.url],
                    options,
                    on_image_progress,
                    should_stop=lambda: task.cancel_requested,
                )
        except Exception as exc:  # noqa: BLE001 - 管线异常必须落到任务状态上
            self._logger.exception("图片任务异常：%s", task.task_id)
            # ★ 带错误码：``[IMAGE_xxx]`` 前缀是 smart 兜底判断"要不要换视频"的唯一依据
            #   （``ImagePipelineError.code_value``；普通异常没有该属性，退化为原文）。
            code = str(getattr(exc, "code_value", "") or "")
            error = f"[{code}] {exc}" if code else str(exc)
            task.mark_failed(error)
            self._publish(TOPIC_DOWNLOAD_FAILED, task)
            if self.on_failed is not None:
                self._safe(self.on_failed, task, error)
            return

        if task.cancel_requested or batch.cancelled:
            task.mark_cancelled()
            self._publish(TOPIC_DOWNLOAD_CANCELLED, task)
            return

        files = [str(path) for path in batch.all_files]
        primary = batch.primary_path()
        if primary is None or not files:
            error = batch.error_summary or "没有下载到任何图片"
            task.mark_failed(error)
            self._publish(TOPIC_DOWNLOAD_FAILED, task)
            if self.on_failed is not None:
                self._safe(self.on_failed, task, error)
            return

        task.files = files
        final_path = str(primary)
        task.mark_completed(final_path)
        result = DownloadResult(
            ok=True,
            final_path=final_path,
            verified=Path(final_path).exists(),
            attempts=1,
            files=files,
        )
        self._publish(TOPIC_DOWNLOAD_COMPLETED, task)
        if self.on_completed is not None:
            self._safe(self.on_completed, task, result)

    def _execute(self, task: DownloadTask) -> ProcessOutcome:
        # 下载目录必须先存在：否则 Popen(cwd=...) 会抛 WinError 267（真机踩到）
        # QA S2：建目录前先过系统目录黑名单，命中就抛可读异常（任务标 FAILED）
        safe_dir = assert_safe_output_dir(task.options.output_dir)
        safe_dir.mkdir(parents=True, exist_ok=True)
        command = build_download_command(task.url, task.options)
        runner = self._runner_factory()
        self._runners[task.task_id] = runner
        self._logger.debug("命令：%s", " ".join(command))

        def handle_line(line: str) -> None:
            parsed = parse_line(line)
            if parsed.progress is not None:
                task.mark_progress(parsed.progress)
                # 进度留痕（打包版验证要能证明"正则解析在冻结态真的工作"）：
                # 每 10% 打一条，避免刷爆日志。
                bucket = int(parsed.progress.percent // 10)
                if bucket > getattr(task, "_last_logged_bucket", -1):
                    task._last_logged_bucket = bucket  # type: ignore[attr-defined]
                    self._logger.info(
                        "进度解析 %s：%.1f%% speed=%s eta=%s",
                        task.task_id, parsed.progress.percent,
                        parsed.progress.speed or "-", parsed.progress.eta or "-",
                    )
                self._publish(TOPIC_DOWNLOAD_PROGRESS, task)
                if self.on_progress is not None:
                    self._safe(self.on_progress, task, parsed.progress)
            elif parsed.postprocessing:
                task.stage = "postprocessing"
                task.state = TaskState.POSTPROCESSING
                self._publish(TOPIC_DOWNLOAD_PROGRESS, task)
            if len(task.raw_log) < 2000:
                task.raw_log.append(line)
            if self.on_log is not None:
                self._safe(self.on_log, task, line)

        try:
            return runner.run(command, on_line=handle_line, cwd=task.options.output_dir)
        finally:
            self._runners.pop(task.task_id, None)

    # ---- 最终路径 -------------------------------------------------------
    def _resolve_final_path(self, task: DownloadTask, outcome: ProcessOutcome) -> str | None:
        """四重保险依次尝试，最后做存在性与路径安全校验。

        第四重**按 video id 认领**（见 :meth:`_newest_media_in_output`），
        不再是"谁 mtime 新谁赢"——并发下载时那会把别人的文件记成本任务的产物。
        """
        candidate: str | None = None
        already: str | None = None
        destination: str | None = None

        for line in outcome.lines:
            parsed = parse_line(line)
            if parsed.final_path:
                candidate = parsed.final_path
            elif parsed.already_path:
                already = parsed.already_path
            elif parsed.destination:
                destination = parsed.destination

        misses: list[str] = []
        for value, source in ((candidate, "marker"), (already, "already"), (destination, "destination")):
            path = self._existing_media_path(task, value)
            if path is not None:
                self._logger.info("最终路径（%s）：%s", source, path)
                return path
            # 记下"前三重为什么没接住"，兜底的 WARNING 要靠它回答"为什么走到这里"
            misses.append(f"{source}:{'未出现' if not value else '出现但无效'}")

        fallback = self._newest_media_in_output(task, misses=tuple(misses))
        if fallback is not None:
            self._logger.info("最终路径（目录扫描兜底）：%s", fallback)
        return fallback

    def _existing_media_path(self, task: DownloadTask, value: str | None) -> str | None:
        if not value:
            return None
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = Path(task.options.output_dir) / path
        try:
            resolved = path.resolve()
            output_root = Path(task.options.output_dir).resolve()
        except OSError:
            return None
        if not self._is_within(resolved, output_root):
            self._logger.warning("拒绝越界路径：%s", resolved)
            return None
        if not resolved.is_file():
            return None
        if resolved.suffix.lower() != ".mp3" and resolved.suffix.lower() not in MEDIA_SUFFIXES:
            return None
        return str(resolved)

    def _newest_media_in_output(
        self, task: DownloadTask, *, misses: tuple[str, ...] = ()
    ) -> str | None:
        """第四重兜底：在输出目录里认领**属于本任务**的产物。

        过滤顺序（顺序即安全边界，见 1.5.1 的 final_path 错配事故）：

        ① 顶层文件 + 扩展名在 :data:`MEDIA_SUFFIXES`；
        ② 排除 yt-dlp 中间态（``.temp.`` / ``.f100026.``，见
           :func:`_is_intermediate_media_name`）；
        ③ 能确定 video id 时**文件名必须含该 id**——不匹配直接跳过，
           不再"谁 mtime 新谁赢"；归属已由文件名确认，因此不再用
           ``started_at`` 时间窗（重下同一个视频时文件可能早于本任务开始）；
        ④ 同档候选里取 mtime 最大。

        确定不了 id（非 B 站 / av 号 / 批量任务 / 模板没带 id）时**退化**为原来的
        "任务开始后最新的那个"，此时仍叠加 ② 的中间产物过滤。

        找不到就返回 ``None``：宁可这次不记账（任务按"未找到最终文件"失败），
        也不许把别人的文件记成自己的。

        Args:
            task: 当前任务（提供 url / kind / 输出目录 / 时间锚点）。
            misses: 前三重为什么没接住（进 WARNING，便于下次查 marker 失效）。
        """
        output_root = Path(task.options.output_dir)
        if not output_root.is_dir():
            return None
        started = task.started_at or task.created_at
        video_id, no_id_reason = _claimable_video_id(task)

        candidates: list[tuple[float, Path]] = []
        seen = 0  # 目录里"看起来是媒体"的文件数（含中间态），日志里用来对账
        for path in output_root.iterdir():
            if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
                continue
            seen += 1
            if _is_intermediate_media_name(path.name):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, path))

        if video_id:
            pool = [(m, p) for m, p in candidates if video_id in p.name]
            rule = f"文件名含 {video_id}"
        else:
            pool = [(m, p) for m, p in candidates if m + 1 >= started]
            rule = f"退化 mtime 最大（{no_id_reason}）"
        chosen = max(pool, key=lambda pair: pair[0])[1] if pool else None
        upstream = "、".join(misses) if misses else "无"

        if chosen is None:
            self._logger.warning(
                "目录扫描兜底未命中：task=%s url=%s id=%s 候选=%d（去中间产物 %d）可用=%d "
                "依据=%s 前三重=%s",
                task.task_id, task.url, video_id or "无", seen, len(candidates), len(pool),
                rule, upstream,
            )
            # 只有这里才看 raw_log，而且只取末 20 行、只在 DEBUG 级别落盘：
            # 整份 raw_log 动辄上千行，进 WARNING 会把日志文件刷爆。
            tail = list(task.raw_log)[-20:]
            if tail:
                self._logger.debug(
                    "目录扫描兜底未命中，raw_log 末 %d 行：\n%s", len(tail), "\n".join(tail)
                )
            return None

        resolved = chosen.resolve()
        if not self._is_within(resolved, output_root.resolve()):
            self._logger.warning("目录扫描兜底命中的文件不在下载目录内，已拒绝：%s", resolved)
            return None
        self._logger.warning(
            "目录扫描兜底命中：task=%s url=%s id=%s 候选=%d（去中间产物 %d）可用=%d "
            "选中=%s 依据=%s 前三重=%s",
            task.task_id, task.url, video_id or "无", seen, len(candidates), len(pool),
            resolved.name, rule, upstream,
        )
        return str(resolved)

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        """路径安全：必须位于下载目录内。"""
        try:
            return path == root or root in path.parents
        except OSError:  # pragma: no cover
            return False

    @staticmethod
    def _error_from_outcome(outcome: ProcessOutcome) -> str:
        for line in reversed(outcome.lines):
            if "ERROR:" in line:
                return _readable_error(line.split("ERROR:", 1)[1].strip())
        if outcome.stderr_tail:
            return _readable_error(outcome.stderr_tail.strip().splitlines()[-1][:300])
        return f"yt-dlp 退出码 {outcome.exit_code}"

    # ---- 其它入口 -------------------------------------------------------
    def list_entries(self, url: str, *, limit: int = 20) -> list[dict[str, str]]:
        """列出播放列表/频道条目（V4 扫描用，不下载）。"""
        runner = self._runner_factory()
        command = build_listing_command(url, limit=limit)
        collected: list[dict[str, str]] = []

        def handle(line: str) -> None:
            parts = line.split("\t")
            if len(parts) == 3:
                collected.append({"id": parts[0], "title": parts[1], "url": parts[2]})

        outcome = runner.run(command)
        if outcome.exit_code != 0:
            self._logger.warning("列举失败：%s", self._error_from_outcome(outcome))
            return []
        return collected

    def convert(self, source: str | Path, target: str | Path, **kwargs: Any) -> DownloadResult:
        """格式转换（ffmpeg）：产出 H.264 8bit + AAC-LC。"""
        source_path = Path(source)
        target_path = Path(target)
        if not source_path.is_file():
            return DownloadResult(ok=False, error=f"源文件不存在：{source_path}")
        target_path.parent.mkdir(parents=True, exist_ok=True)

        runner = self._runner_factory()
        command = build_ffmpeg_convert_command(source_path, target_path, **kwargs)
        outcome = runner.run(command)
        if outcome.exit_code != 0:
            return DownloadResult(ok=False, error=self._error_from_outcome(outcome), exit_code=outcome.exit_code)
        ok = target_path.is_file()
        return DownloadResult(
            ok=ok,
            final_path=str(target_path) if ok else "",
            verified=ok,
            exit_code=outcome.exit_code,
        )

    # ---- 内部 -----------------------------------------------------------
    @staticmethod
    def origin_for_kind(kind: DownloadKind | None) -> str:
        """任务类型 → 媒体库 ``origin``（图片 / 课程 / 视频必须可区分）。

        ★ G1：以前只区分 IMAGE 与"其它"，导致课程产物被记成 ``video``、
        ``ORIGIN_COURSE`` 定义了却永远用不上。
        """
        if kind is DownloadKind.IMAGE:
            return ORIGIN_IMAGE
        if kind is DownloadKind.COURSE:
            return ORIGIN_COURSE
        return ORIGIN_VIDEO

    def _publish(self, topic: str, task: DownloadTask) -> None:
        if self.bus is None:
            return
        self.bus.publish(
            topic,
            {
                "task_id": task.task_id,
                "url": task.url,
                "title": task.title,
                "state": task.state.value,
                "progress": task.progress,
                "speed": task.speed,
                "eta": task.eta,
                "stage": task.stage,
                "final_path": task.final_path,
                "error": task.error,
                # 入库用：图片任务不能记成 'video'（默认值缺陷）
                "origin": self.origin_for_kind(task.kind),
                "files": list(task.files or []),
                # 智能下载：UI 用它显示"已自动换类型重试过"，测试也按它断言
                "smart": task.smart,
                "fallback_used": task.fallback_used,
            },
        )

    def _safe(self, callback: Callable[..., Any], *args: Any) -> None:
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - 回调异常不能中断下载
            self._logger.exception("下载回调失败：%r", callback)


def supported_qualities() -> tuple[str, ...]:
    return tuple(QUALITY_FORMAT_SELECTORS.keys())
