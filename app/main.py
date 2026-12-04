"""应用入口。

职责：
1. 解析命令行（``--version`` / ``--smoke``）；
2. **保证进程内只有一个 QApplication**（重复创建会导致崩溃或界面错乱）；
3. 初始化路径、日志、异常钩子；
4. 创建主窗口并进入事件循环。

命令行：
    python -m app.main            正常启动
    python -m app.main --version  打印版本后退出（不启动 Qt）
    python -m app.main --smoke    创建窗口后 300ms 自动退出（CI/离屏验证）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from app import APP_DISPLAY_NAME, __version__
from app.bootstrap.resources import app_icon_path
from app.services.downloader.ytdlp_commands import (
    CONVERT_PROFILE_PR,
    CONVERT_PROFILE_SHORTVIDEO,
)
from app.services.downloader.media_compat import probe_media

SMOKE_EXIT_DELAY_MS: int = 300

#: Windows 任务栏分组用的 AppUserModelID（**默认不启用**，实际开关见下一条）。
#:
#: 设它的初衷：Windows 默认按"进程可执行文件"认人，源码态跑的是 ``python.exe``，
#: 任务栏上会显示 Python 的图标、并和所有 python 进程挤进同一个按钮里。
#:
#: 打包版不能靠它：设了自定义 AUMID 而**没有任何快捷方式**在
#: ``PKEY_AppUserModel_ID`` 上认领它时，任务栏的图标解析会走「AUMID → 快捷方式
#: → 图标」这条路，认领不到时本机实测出现过 **Windows 通用占位图标**（同一时刻
#: 标题栏图标是正常的）。本程序是便携 onedir 包，用户多半直接双击 exe、不一定
#: 有桌面快捷方式，所以默认关掉：不设 AUMID 时 Windows 按 exe 路径归组并直接
#: 用窗口图标（``setWindowIcon`` 已经生效）。
#: 注意症状不唯一：图标缓存（IconCache）脏掉时任务栏也是同一个占位图标，两者
#: 都要排除；缓存那条改代码没用，见发布说明里的 ``ie4uinit.exe -show``。
#:
#: 版本号进 ID 是刻意的：它决定"1.5.2 与 1.6.0 的任务栏按钮算不算同一组"。
#: 升级后想让新旧版本合并成一组就把版本号去掉（改成 ``UnifiedMedia``）；
#: 现在跟着包版本走，便于区分"用户开的到底是哪个版本"。
APP_USER_MODEL_ID: str = "UnifiedMedia.1.6.0"

#: 是否真的把 :data:`APP_USER_MODEL_ID` 设到**进程**上。默认 ``False``，理由见上。
#:
#: 打开它的前提是：发布出去的快捷方式也写入同名 AUMID（用 Shell 的
#: ``PKEY_AppUserModel_ID``），否则又会回到"设了但没被认领"的状态。
#: 本地源码态想摆脱 Python 图标时，可以临时把它改成 ``True``。
ENABLE_CUSTOM_APP_USER_MODEL_ID: bool = False

#: ``--download`` 的硬超时（秒）。打包版必须"可判定地退出"：
#: 之前用 ``service.wait(timeout=600)``，一旦任务没进终态就静默阻塞 10 分钟。
CLI_DOWNLOAD_TIMEOUT_S: float = 60.0

#: ``--download`` 轮询间隔（秒）
CLI_DOWNLOAD_POLL_S: float = 0.2

#: ``--download`` 期间写日志的节流间隔（秒）——每秒一条状态，便于事后定位
CLI_DOWNLOAD_LOG_EVERY_S: float = 1.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unifiedmedia",
        description=f"{APP_DISPLAY_NAME} —— 统一媒体工作站",
    )
    parser.add_argument("--version", action="store_true", help="打印版本号后退出")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="冒烟模式：创建主窗口后 300ms 自动退出（用于 CI/离屏验证）",
    )
    parser.add_argument("--log-level", default=None, help="覆盖日志级别（DEBUG/INFO/WARNING/ERROR）")
    parser.add_argument("--open", default="", help="启动后立即打开该媒体文件")
    parser.add_argument("--page", default="", help="启动后跳到指定页面（workbench/player/downloader/library/settings）")
    parser.add_argument("--download", default="", help="无界面下载：直接下载该 URL（打包版验证用）")
    parser.add_argument("--out", default="", help="配合 --download 的输出目录")
    parser.add_argument(
        "--result-json",
        default="",
        help=(
            "配合 --download：把结果写成 JSON 文件"
            "（windowed 打包版没有可靠 stdout，文件 + 退出码才是可判定结果）"
        ),
    )
    parser.add_argument("--frame-out", default="", help="配合 --open：播放 2 秒后把 mpv 原始帧存成 PNG")
    # ---- V6 Stage 5 新增：图片通路 / 主页扫描 / 翻译探测 ------------------
    # 这三项都是"打包版验收必须能命令行取证"的功能，UI 通路不变。
    parser.add_argument(
        "--kind",
        default="video",
        choices=("video", "image"),
        help="配合 --download：video=yt-dlp 通路，image=图片专用管线（requests+PIL，不走 yt-dlp）",
    )
    parser.add_argument(
        "--scan-profile",
        default="",
        help="无界面扫描主页/频道：--scan-profile <url> --limit N --result-json r.json（只列条目，不下载）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=3,
        help="配合 --scan-profile 的条数上限（0 表示不限）",
    )
    parser.add_argument(
        "--order",
        default="newest",
        choices=("newest", "oldest"),
        help="配合 --scan-profile 的排序（oldest 会反转站点取数方向）",
    )
    parser.add_argument(
        "--probe-translate",
        action="store_true",
        help="探测离线翻译后端（argos/whisper）与 AI 运行时，结果写入 --result-json",
    )
    # ---- 缺陷 1 新增：无界面 AI 字幕（打包版"能不能转写"的唯一取证通道）----
    parser.add_argument(
        "--ai-subtitle",
        default="",
        help="无界面跑一次 AI 字幕：把该音视频转写成 SRT（与 GUI「AI 生成」同一后端）",
    )
    parser.add_argument("--subtitle-out", default="", help="配合 --ai-subtitle：输出 SRT 路径")
    parser.add_argument(
        "--ai-model", default="small", choices=("tiny", "base", "small", "medium"),
        help="配合 --ai-subtitle：模型档位",
    )
    parser.add_argument(
        "--ai-language", default="zh", choices=("zh", "en", "auto"),
        help="配合 --ai-subtitle：识别语言",
    )
    parser.add_argument(
        "--ai-task", default="transcribe", choices=("transcribe", "translate"),
        help="配合 --ai-subtitle：transcribe=原语言转写 / translate=翻成英文",
    )
    # ---- 1.1.0 新增：上下文翻译服务的可判定入口（打包版取证通道）----
    parser.add_argument(
        "--translate-srt", default="",
        help=(
            "无界面翻译：读入 SRT，走上下文+术语+校验流水线，写出目标语言 SRT。"
            "与 --ai-subtitle 的语音级 translate 不同，这条走 Argos 文本神经翻译。"
        ),
    )
    parser.add_argument(
        "--translate-out", default="", help="配合 --translate-srt：输出 SRT 路径（留空则打印到 stdout）",
    )
    parser.add_argument(
        "--translate-glossary", default="",
        help="配合 --translate-srt：术语词典 JSON 路径（可选）",
    )
    parser.add_argument(
        "--translate-window", type=int, default=8,
        help="配合 --translate-srt：上下文窗口条数（4~16，默认 8）",
    )
    parser.add_argument(
        "--translate-src", default="zh", help="配合 --translate-srt：源语言（默认 zh）",
    )
    # ---- 1.1.0 新增：格式转换的可判定入口（1.0.0 能力，此前只能 GUI 验）----
    parser.add_argument(
        "--convert", default="", help="无界面格式转换：源媒体文件路径",
    )
    parser.add_argument(
        "--convert-out", default="", help="配合 --convert：输出文件路径（必须给）",
    )
    # ★ 转换目标：默认 pr（与旧版命令逐字节一致）；shortvideo 才加 bt709 SDR 标签。
    # 以前 CLI 只能产出 PR 兼容版，shortvideo 分支从入口就传不出去。
    parser.add_argument(
        "--convert-profile",
        default=CONVERT_PROFILE_PR,
        choices=(CONVERT_PROFILE_PR, CONVERT_PROFILE_SHORTVIDEO),
        help=(
            "配合 --convert：转换目标。pr=PR 兼容版（默认，命令与旧版相同）；"
            "shortvideo=短视频上传（额外标 bt709 SDR，源带 HDR 元数据时用）"
        ),
    )
    parser.add_argument(
        "--translate-dst", default="en", help="配合 --translate-srt：目标语言（默认 en）",
    )
    # ---- 缺陷 4 新增：几何诊断（打包版"窗口放不放得下"的取证通道）----
    parser.add_argument(
        "--dump-geometry",
        action="store_true",
        help="诊断：创建真实窗口并导出几何报告（最小高度 / 屏幕工作区 / 控件裁切）",
    )
    parser.add_argument(
        "--geometry-page", default="downloader",
        help="配合 --dump-geometry：先导航到该页面（默认 downloader）",
    )
    parser.add_argument(
        "--geometry-size", default="1040x660",
        help="配合 --dump-geometry：窗口尺寸 WxH（默认 1040x660）",
    )
    # ---- 播放器真全屏：打包版可判定的自检通道（本轮新增，不改既有行为）----
    parser.add_argument(
        "--fullscreen-selftest",
        default="",
        help=(
            "真全屏自检：打开该视频 → 进入全屏 → 断言视频几何 → 退出 → 断言布局恢复，"
            "判定结果写入 --result-json（windowed 打包版没有可靠 stdout）"
        ),
    )
    # ---- 文件关联 / 拖拽：裸路径等价于 --open（只取第一个，多余忽略）----
    parser.add_argument(
        "files", nargs="*",
        help="要打开的文件路径（等价于 --open，供文件关联/拖拽使用）",
    )
    return parser


def _set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """设置 Windows 任务栏分组 ID（必须在 ``QApplication`` 创建**之前**调用）。

    为什么不设不行：Windows 默认按进程的可执行文件认人。源码态跑的是
    ``python.exe``，任务栏上显示的就是 **Python 的图标**，而且所有 python
    进程会被并进同一个任务栏按钮。设了这个 ID 之后，任务栏用应用自己的
    图标，窗口也归到自己的按钮下。

    只在 Windows 上调（``ctypes.windll`` 在别的平台根本不存在）；
    整段包在 ``try/except`` 里——任务栏分组是外观，失败绝不影响启动。
    返回是否真的设置成功（仅供测试/诊断用，调用方不看它也能正常工作）。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
        return True
    except Exception:  # noqa: BLE001 - 任务栏分组失败不是启动错误
        return False


def _install_app_icon(app: Any) -> bool:
    """给 ``QApplication`` 设窗口图标：所有窗口（含任务栏）默认继承它。

    图标路径为空（打包漏了资源 / 源码树里没有 app.ico）时**直接跳过**，
    不报错也不抛异常：没有图标也要能启动。返回是否真的设上了。
    """
    path = app_icon_path()
    if not path:
        return False
    try:
        from PySide6.QtGui import QIcon

        icon = QIcon(path)
        if icon.isNull():
            # 文件在但 Qt 读不出来（坏 ico / 缺 imageformats 插件）：
            # 保持系统默认图标，不要塞一个空 QIcon 把窗口图标清掉
            return False
        app.setWindowIcon(icon)
        return True
    except Exception:  # noqa: BLE001 - 图标是外观，不许影响启动
        return False


def _apply_window_icon(window: Any, app: Any = None) -> bool:
    """主窗口自己也设一次窗口图标（防某些环境不继承 application 图标）。

    ``QApplication.setWindowIcon`` 已经能让窗口继承，但个别环境（部分 Windows
    主题 / 自绘标题栏 / 在 application 图标设置之前就建好的子窗口）不跟随，
    代价只是重复一次赋值，所以主窗口显式再设一次。

    取不到图标或没有 application 时静默返回 ``False``。
    """
    try:
        if app is None:
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance()
        if app is None:
            return False
        icon = app.windowIcon()
        if icon is None or icon.isNull():
            return False
        window.setWindowIcon(icon)
        return True
    except Exception:  # noqa: BLE001 - 同上：外观不许影响启动
        return False


def create_application(argv: Sequence[str] | None = None) -> "object":
    """创建（或复用）进程内唯一的 QApplication。

    高 DPI 舍入策略必须在 QApplication 实例化**之前**设置，否则无效。
    AppUserModelID（默认不设，见 :data:`ENABLE_CUSTOM_APP_USER_MODEL_ID`）同理：
    它作用于**进程**，真要用必须在创建任何窗口之前设好。
    应用图标在 QApplication 建好后设一次，所有窗口继承。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    # 任务栏分组：默认**不设**自定义 AUMID（设了却没人认领时任务栏会退回通用
    # 占位图标，见 ENABLE_CUSTOM_APP_USER_MODEL_ID 的注释）。真要设必须在这里，
    # 它作用于进程，晚于 QApplication 就没意义了。
    if ENABLE_CUSTOM_APP_USER_MODEL_ID:
        _set_app_user_model_id()

    existing = QApplication.instance()
    if existing is not None:
        return existing

    args = list(argv) if argv is not None else sys.argv
    app = QApplication(args)
    app.setApplicationName(APP_DISPLAY_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    app.setOrganizationName(APP_DISPLAY_NAME)
    app.setApplicationVersion(__version__)
    # 图标：所有窗口（含任务栏）都继承它；取不到就跳过
    _install_app_icon(app)
    # 冒烟/测试模式下不落任何用户级状态
    app.setQuitOnLastWindowClosed(True)
    return app


def _run_ytdlp_passthrough(args: list[str]) -> int:
    """冻结态下作为 yt-dlp 的子进程宿主：直接把参数交给 yt_dlp 的 CLI。"""
    try:
        import yt_dlp  # noqa: PLC0415

        return int(yt_dlp.main(args) or 0)
    except SystemExit as exc:  # yt_dlp 用 SystemExit 表达退出码
        return int(exc.code or 0)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"yt-dlp passthrough failed: {exc}\n")
        return 1


def _safe_write(stream: Any, text: str) -> bool:
    """向可能为 ``None`` 的标准流写文本；失败一律吞掉。

    windowed（``console=False``）打包后，从资源管理器/无控制台上下文启动时
    ``sys.stdout`` 就是 ``None``；此时 ``sys.stdout.write(...)`` 会抛
    ``AttributeError``（日志里 15:59:35 那条就是它）。结论：**不能把结果只放在
    stdout 上**，调用方要用 ``--result-json`` + 退出码表达结果。
    """
    if stream is None:
        return False
    try:
        stream.write(text)
        stream.flush()
        return True
    except Exception:  # noqa: BLE001 - 标准流不可用不是业务错误
        return False


def _write_json_file(path: Path, payload: dict[str, Any]) -> bool:
    """原子写 JSON（先写 ``.tmp`` 再 ``os.replace``），失败返回 ``False``。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001 - 写结果失败只记日志，不再抛
        return False


def _tail_log(task: Any, lines: int = 20) -> str:
    """取任务 raw_log 的最后 N 行（runner 的原始输出），用于超时/失败诊断。"""
    raw = list(getattr(task, "raw_log", []) or [])
    if not raw:
        return ""
    return "\n".join(raw[-lines:])


def _library_add_from_download(
    context: Any,
    logger: Any,
    *,
    final_path: str,
    url: str,
    task_id: str,
    origin: str = "video",
) -> tuple[int, int, bool]:
    """下载完成后显式入库，返回 ``(入库前总数, 入库后总数, 是否新增)``。

    ``origin`` 必须由调用方按任务类型给出（``image`` / ``video``）——
    否则图片和视频在媒体库里无法区分（打包版验收暴露的真实缺陷）。
    """
    from app.services.library.media_library import MediaLibraryService

    library = None
    try:
        library = MediaLibraryService(context.paths.library_dir / "library.db")
        before = library.count()
        item = library.add_from_download(
            final_path=final_path, source_url=url, task_id=task_id, origin=origin
        )
        after = library.count()
        logger.info(
            "命令行下载入库：before=%d after=%d origin=%s path=%s",
            before, after, origin, final_path,
        )
        return before, after, item is not None
    except Exception:  # noqa: BLE001 - 入库失败不影响"下载成功"的判定
        logger.exception("命令行下载入库失败")
        return -1, -1, False
    finally:
        if library is not None:
            try:
                library.close()
            except Exception:  # noqa: BLE001
                pass


def _make_cli_downloader_service(context: Any) -> Any:
    """构造 CLI 用的下载服务，并顺带注入"产物兼容性检查"。

    为什么不是一行 ``DownloaderService(event_bus=..., compat_prober=probe_media)``：
    CLI 测试会 monkeypatch ``DownloaderService`` 成只实现 ``submit/wait/shutdown``
    的假类，它的构造函数**不认识**新 kwarg。这里先带 compat_prober 试一次，
    ``TypeError`` 就退回老签名——与同文件里 ``getattr(service, "begin_run_log", None)``
    那类守卫是同一种处理：多一个可选能力不许把入口搞挂。
    """
    from app.services.downloader.download_service import DownloaderService

    try:
        return DownloaderService(event_bus=context.event_bus, compat_prober=probe_media)
    except TypeError:
        return DownloaderService(event_bus=context.event_bus)


def _run_cli_download(
    url: str,
    out_dir: str,
    result_json: str,
    *,
    context: Any,
    logger: Any,
    kind: str = "video",
) -> int:
    """无界面下载：有界轮询 + 结果 JSON 文件 + 退出码。

    ``kind="image"`` 时走 :class:`DownloaderService` 的图片专用管线
    （requests + PIL，**不走 yt-dlp**），结果里额外给出 ``files`` / ``image_count``。

    退出码：``0`` 成功 / ``1`` 下载失败或超时 / ``2`` 内部异常。
    结果 JSON：``{ok, url, out_dir, kind, final_path, bytes, files, image_count,
    library_count, library_count_before, library_added, error, elapsed_s}``。
    """
    from app.services.downloader.download_service import DownloaderService
    from app.services.downloader.models import DownloadKind, DownloadOptions, TaskState
    from app.services.downloader.ytdlp_commands import describe_launcher
    from app.services.library.media_library import ORIGIN_IMAGE, ORIGIN_VIDEO

    task_kind = DownloadKind.IMAGE if str(kind).lower() == "image" else DownloadKind.VIDEO
    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "url": url,
        "out_dir": str(out_dir),
        "kind": task_kind.value,
        "origin": ORIGIN_IMAGE if task_kind is DownloadKind.IMAGE else ORIGIN_VIDEO,
        "final_path": "",
        "bytes": 0,
        "files": [],
        "image_count": 0,
        "library_count": -1,
        "library_count_before": -1,
        "library_added": False,
        "error": "",
        "elapsed_s": 0.0,
    }
    service = _make_cli_downloader_service(context)
    # 运行日志落盘（可选能力）：批次开始 → 每条结果 → 批次结束结论。
    # 用 getattr 守卫：测试会注入只实现 submit/wait/shutdown 的假服务，
    # 缺这个方法时静默跳过，绝不因为"多写一个日志"让下载本身失败。
    _begin_run_log = getattr(service, "begin_run_log", None)
    if callable(_begin_run_log):
        try:
            run_log_path = _begin_run_log(
                getattr(getattr(context, "paths", None), "logs_dir", None),
                prefix="download",
                title=f"命令行下载（kind={task_kind.value}）",
                total=1,
                extra={"url": url, "out_dir": str(out_dir)},
            )
            if run_log_path:
                logger.info("运行日志：%s", run_log_path)
        except Exception:  # noqa: BLE001 - 运行日志初始化失败不影响下载
            logger.warning("运行日志初始化失败（已忽略）", exc_info=True)
    stop_reason = "completed"
    exit_code = 1
    task = None
    try:
        options = DownloadOptions(output_dir=out_dir, kind=task_kind).normalized()
        payload["out_dir"] = str(options.output_dir)
        # 冻结态启动器解析结果的绝对路径必须留痕（否则"到底调了谁"无从判断）
        logger.info("yt-dlp 启动器：%s", describe_launcher())
        logger.info("命令行下载 kind=%s url=%s", task_kind.value, url)
        task = service.submit(url, options, kind=task_kind)
        logger.info(
            "命令行下载开始：task=%s out=%s timeout=%.0fs",
            task.task_id, options.output_dir, CLI_DOWNLOAD_TIMEOUT_S,
        )

        deadline = time.monotonic() + CLI_DOWNLOAD_TIMEOUT_S
        next_log = 0.0
        while not task.state.is_terminal:
            now = time.monotonic()
            if now >= deadline:
                logger.error(
                    "命令行下载超时（%.0fs）：state=%s progress=%.1f%%",
                    CLI_DOWNLOAD_TIMEOUT_S, task.state.value, task.progress,
                )
                service.cancel(task.task_id)
                stop_reason = "timeout"
                payload["error"] = (
                    f"超时：{CLI_DOWNLOAD_TIMEOUT_S:.0f}s 内未进入终态"
                    f"（state={task.state.value}, error={task.error or '-'}）"
                )
                tail = _tail_log(task)
                if tail:
                    payload["error"] += "\n--- runner 最后 20 行 ---\n" + tail
                break
            if now >= next_log:
                # 每秒一条状态：stdout 不可用时，日志是唯一的过程证据
                logger.info(
                    "下载中 task=%s state=%s progress=%.1f%% speed=%s eta=%s error=%s",
                    task.task_id, task.state.value, task.progress,
                    task.speed or "-", task.eta or "-", task.error or "-",
                )
                next_log = now + CLI_DOWNLOAD_LOG_EVERY_S
            time.sleep(CLI_DOWNLOAD_POLL_S)

        if task.state is TaskState.COMPLETED and task.final_path:
            final = Path(task.final_path)
            exists = final.is_file()
            payload["final_path"] = str(final)
            payload["bytes"] = final.stat().st_size if exists else 0
            if task_kind is DownloadKind.IMAGE:
                # 图片任务：一次可能落地多张（图集/作品页），逐张列出 + 汇总字节
                files = [str(p) for p in (task.files or [])]
                payload["files"] = files
                payload["image_count"] = len(files)
                payload["total_bytes"] = sum(
                    Path(p).stat().st_size for p in files if Path(p).is_file()
                )
            before, after, added = _library_add_from_download(
                context, logger,
                final_path=str(final), url=url, task_id=task.task_id,
                origin=(
                    ORIGIN_IMAGE if task_kind is DownloadKind.IMAGE else ORIGIN_VIDEO
                ),
            )
            payload["origin"] = (
                ORIGIN_IMAGE if task_kind is DownloadKind.IMAGE else ORIGIN_VIDEO
            )
            payload["library_count_before"] = before
            payload["library_count"] = after
            payload["library_added"] = added
            if task_kind is DownloadKind.IMAGE:
                payload["ok"] = bool(payload["image_count"]) and payload["total_bytes"] > 0
            else:
                payload["ok"] = bool(exists and payload["bytes"] > 0)
            if not payload["ok"]:
                payload["error"] = (
                    f"任务报告完成但没有可用产物：{final}"
                    if task_kind is not DownloadKind.IMAGE
                    else f"任务报告完成但没有落地图片：{final}"
                )
        elif not payload["error"]:
            payload["error"] = (
                f"任务未完成：state={task.state.value}, error={task.error or '-'}"
            )
            tail = _tail_log(task)
            if tail:
                payload["error"] += "\n--- runner 最后 20 行 ---\n" + tail
        exit_code = 0 if payload["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - 绝不把异常留给 windowed 的崩溃对话框
        logger.exception("命令行下载异常")
        stop_reason = "error"
        payload["ok"] = False
        payload["error"] = payload["error"] or f"内部异常：{type(exc).__name__}: {exc}"
        exit_code = 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if not payload["ok"] and stop_reason == "completed":
            stop_reason = (
                "cancelled"
                if task is not None and getattr(task.state, "value", "") == "cancelled"
                else "error"
            )
        # 批次结束结论：在 shutdown 之前写，计数才是最终的
        _end_run_log = getattr(service, "end_run_log", None)
        if callable(_end_run_log):
            try:
                _end_run_log(reason=stop_reason)
            except Exception:  # noqa: BLE001 - 收尾失败不影响退出码
                logger.warning("运行日志收尾失败（已忽略）", exc_info=True)
        try:
            service.shutdown(timeout=2.0)
        except Exception:  # noqa: BLE001
            logger.exception("下载服务收尾失败")
        if result_json:
            written = _write_json_file(Path(result_json), payload)
            logger.info("结果 JSON %s：%s", "已写入" if written else "写入失败", result_json)
        logger.info(
            "命令行下载结束：ok=%s exit=%d bytes=%s elapsed=%.2fs",
            payload["ok"], exit_code, payload["bytes"], payload["elapsed_s"],
        )
        # stdout 只是"有就顺便"的附加通道，绝不是结果来源
        _safe_write(
            sys.stdout,
            f"DOWNLOAD_{'OK' if payload['ok'] else 'FAILED'} "
            f"{payload['final_path'] or payload['error']}\n",
        )
    return exit_code


def _run_cli_scan(
    url: str,
    limit: int,
    order: str,
    result_json: str,
    *,
    logger: Any,
) -> int:
    """无界面主页/频道扫描：只列条目，不下载。

    退出码：``0`` 扫到 ≥1 条 / ``1`` 扫描失败或 0 条 / ``2`` 内部异常。
    结果 JSON：``{ok, scan_ok, url, normalized_url, limit, order, count, entries, error}``。

    与 UI 的「扫描条目」按钮走**同一个**分派函数
    （:func:`~app.services.downloader.scanner_factory.make_profile_scanner`）：
    Instagram 主页 → ``InstagramProfileScanner``（gallery-dl），其余 →
    ``ProfileScanner``（yt-dlp flat-playlist）。因此这里通过就等于证明了打包版的
    枚举链路可用（冻结态走 ``_internal\\bin\\ytdlp_runner.exe``）。
    """
    from app.services.downloader.profile_scanner import (
        ORDER_CHOICES,
        friendly_scan_error,
        normalize_profile_url,
    )
    from app.services.downloader.scanner_factory import make_profile_scanner

    started = time.monotonic()
    normalized_order = order if order in ORDER_CHOICES else ORDER_CHOICES[0]
    payload: dict[str, Any] = {
        "ok": False,
        "scan_ok": False,
        "url": url,
        "normalized_url": "",
        "limit": int(limit or 0),
        "order": normalized_order,
        "count": 0,
        "entries": [],
        "error": "",
        "elapsed_s": 0.0,
    }
    exit_code = 1
    try:
        payload["normalized_url"] = normalize_profile_url(url)
    except Exception as exc:  # noqa: BLE001 - 只是元信息，真正的报错留给 scan()
        payload["normalized_url"] = f"（无法规范化：{exc}）"

    try:
        # ★ 站点分派与 GUI 共用同一个函数：Instagram 主页交 gallery-dl
        #   （``InstagramProfileScanner``），其余站点走 yt-dlp 通用实现。
        #   原先这里直连 ``ProfileScanner``，粘 Instagram 主页会报
        #   "该链接不被下载引擎识别"——与 GUI 行为不一致。
        scanner = make_profile_scanner(url)
        logger.info("扫描引擎：%s", type(scanner).__name__)
        entries = scanner.scan(
            url,
            limit=int(limit or 0),
            order=normalized_order,
            on_status=lambda message: logger.info("扫描：%s", message),
        )
        payload["scan_ok"] = True
        payload["entries"] = [entry.as_dict() for entry in entries]
        payload["count"] = len(entries)
        payload["ok"] = bool(entries)
        if not entries:
            payload["error"] = "扫描成功但没有返回任何条目（主页可能为空，或被登录墙拦下）"
        exit_code = 0 if payload["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - windowed 下不能把异常留给崩溃对话框
        logger.exception("命令行扫描异常")
        payload["error"] = friendly_scan_error(exc)
        exit_code = 1 if payload["scan_ok"] is False and payload["error"] else 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            written = _write_json_file(Path(result_json), payload)
            logger.info("扫描结果 JSON %s：%s", "已写入" if written else "写入失败", result_json)
        logger.info(
            "命令行扫描结束：ok=%s exit=%d count=%s elapsed=%.2fs",
            payload["ok"], exit_code, payload["count"], payload["elapsed_s"],
        )
        _safe_write(
            sys.stdout,
            f"SCAN_{'OK' if payload['ok'] else 'FAILED'} count={payload['count']}"
            f" {payload['error']}\n",
        )
    return exit_code


def _run_cli_probe_translate(
    result_json: str,
    *,
    logger: Any,
    settings: Any = None,
) -> int:
    """探测离线翻译后端 + AI 运行时，把结果写成 JSON（不伪造可用性）。

    退出码：``0`` argos（文本级神经翻译）可用 / ``1`` 只能回退 whisper 或不可用。

    为什么必须在 **AI 运行时**里探测：打包版主进程（``_internal``）**没有**
    ``ctranslate2``（它在 ``.venv_ai`` 里）。在主进程 import 只能得到
    ``ModuleNotFoundError``——那回答的是"这个进程有没有"，不是"打包版能不能翻译"。
    因此本函数做两件事：

    1. 用 :func:`app.bootstrap.paths.models_dir` / ``ai_python`` 解析**实际绝对路径**
       （多级回退，失败给可操作提示）；
    2. 用解析出的 AI 解释器跑一次 ``ctranslate2 + Argos`` 真实翻译（样例中→英），
       译文非空且与原文不同才算可用。
    """
    import sys as _sys

    from app.bootstrap import paths as app_paths

    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "frozen": bool(getattr(_sys, "frozen", False)),
        "executable": _sys.executable,
        "translation_backend": "",
        "backend_available": False,
        "verdict": "BLOCKED",
        "reason": "",
        "notes": [],
        "ctranslate2_in_this_process": False,
        "ctranslate2_version": "",
        "ctranslate2_error": "",
        "translate_models_root": "",
        "argos_pair_dir": "",
        "ai_python": "",
        "ai_models_dir": "",
        "ai_model_sizes": [],
        "ai_problems": [],
        # 新增：路径解析证据（绝对路径 + 命中规则 + 失败提示）
        "models_resolution": {},
        "ai_python_resolution": {},
        "hint": "",
        # 新增：AI 运行时里的真实探测结果（含样例译文）
        "runtime_probe": {},
        "sample_translation_in": "",
        "sample_translation_out": "",
        "elapsed_s": 0.0,
    }
    exit_code = 1
    try:
        from app.services.player import translate_backend as tb
        from app.services.player import ai_subtitle as ai

        # 0) 统一的随包资源解析（打包态：exe 同级 models / .venv_ai）
        models_resolution = app_paths.models_dir(settings)
        python_resolution = app_paths.ai_python(settings)
        payload["models_resolution"] = models_resolution.as_dict()
        payload["ai_python_resolution"] = python_resolution.as_dict()

        # 1) 本进程能不能 import ctranslate2（打包版预期的答案：不能）
        try:
            import ctranslate2  # noqa: PLC0415

            payload["ctranslate2_in_this_process"] = True
            payload["ctranslate2_version"] = str(getattr(ctranslate2, "__version__", "?"))
        except Exception as exc:  # noqa: BLE001 - 缺依赖是可预期结果，不是崩溃
            payload["ctranslate2_error"] = f"{type(exc).__name__}: {exc}"

        # 2) 语言包目录 + 后端选择（select_backend 永不抛异常）
        models_root = tb.find_translate_models_dir()
        payload["translate_models_root"] = str(models_root) if models_root else ""
        if models_root:
            payload["argos_pair_dir"] = str(tb.argos_pair_dir(models_root, "zh", "en"))

        selection = tb.select_backend(models_root=models_root)
        described = selection.describe()
        payload["translation_backend"] = str(described.get("backend", ""))
        payload["backend_available"] = bool(described.get("available"))
        payload["reason"] = str(described.get("reason", ""))
        payload["notes"] = list(described.get("notes", []) or [])

        # 3) AI 运行时（解释器 / 模型）。**不**对冻结 exe 跑 import 探测：
        #    那会把打包版自己当解释器启动，弹出一个 GUI 窗口。
        ai_python = ai.find_ai_python()
        ai_models = ai.find_models_dir()
        payload["ai_python"] = str(ai_python) if ai_python else ""
        payload["ai_models_dir"] = str(ai_models) if ai_models else ""
        payload["ai_model_sizes"] = list(ai.available_model_sizes(ai_models))
        own_exe = Path(_sys.executable).resolve()
        can_probe = ai_python is not None and Path(ai_python).resolve() != own_exe
        env = ai.probe_environment(python_probe=can_probe)
        payload["ai_problems"] = list(env.problems)

        # 4) ★ 在 AI 运行时里真实翻译一次（唯一有资格回答"能不能用"的进程）
        runtime: dict[str, Any] = {}
        if can_probe and ai_models is not None:
            runtime = ai.probe_translate_runtime(ai_python, ai_models)
            payload["runtime_probe"] = runtime
            payload["sample_translation_in"] = str(runtime.get("sample_in") or "")
            payload["sample_translation_out"] = str(runtime.get("sample_out") or "")
            if runtime.get("pair_dir"):
                payload["argos_pair_dir"] = str(runtime["pair_dir"])
            if runtime.get("models_root"):
                payload["translate_models_root"] = str(
                    Path(str(runtime["models_root"]))
                )
        elif not can_probe:
            payload["runtime_probe"] = {
                "ok": False,
                "error": (
                    "没有可用的 AI 解释器（不会把打包版 exe 自己当解释器）"
                    if ai_python is None
                    else "AI 解释器解析到了当前进程自身，拒绝自我启动"
                ),
            }

        # 5) 判定：运行时探测到就以实现为准；没跑（测试/无运行时）才看主进程探测
        if runtime:
            is_mt = bool(runtime.get("ok"))
            if is_mt:
                payload["translation_backend"] = tb.BACKEND_ARGOS
                payload["backend_available"] = True
                payload["reason"] = "Argos 神经翻译可用（AI 运行时实测翻译成功）"
            else:
                payload["translation_backend"] = tb.BACKEND_WHISPER
                payload["backend_available"] = False
                payload["reason"] = str(
                    runtime.get("error") or payload["reason"] or "运行时探测失败"
                )
        else:
            is_mt = selection.backend == tb.BACKEND_ARGOS and payload["backend_available"]

        # 6) 失败时的可操作提示（把东西放哪，而不是"不可用"三个字）
        hints: list[str] = []
        if models_resolution.path is None:
            hints.append(f"模型：{models_resolution.hint}")
        if python_resolution.path is None:
            hints.append(f"AI 运行时：{python_resolution.hint}")
        if not is_mt and models_resolution.path is not None and models_root is None:
            hints.append(
                f"模型目录已找到（{models_resolution.path}）但缺少 translate\\zh_en 语言包"
            )
        payload["hint"] = "；".join(hints)

        payload["ok"] = bool(is_mt)
        payload["verdict"] = "PASS" if is_mt else "BLOCKED"
        exit_code = 0 if is_mt else 1
    except Exception as exc:  # noqa: BLE001
        logger.exception("翻译探测异常")
        payload["reason"] = payload["reason"] or f"探测异常：{type(exc).__name__}: {exc}"
        exit_code = 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            written = _write_json_file(Path(result_json), payload)
            logger.info("翻译探测 JSON %s：%s", "已写入" if written else "写入失败", result_json)
        logger.info(
            "翻译探测结束：verdict=%s backend=%s available=%s reason=%s",
            payload["verdict"], payload["translation_backend"],
            payload["backend_available"], payload["reason"] or "-",
        )
        logger.info(
            "翻译探测路径：models=%s ai_python=%s 样例译文=%r",
            payload["translate_models_root"] or "-",
            payload["ai_python"] or "-",
            payload["sample_translation_out"] or "-",
        )
        _safe_write(
            sys.stdout,
            f"TRANSLATE_{payload['verdict']} backend={payload['translation_backend']}"
            f" available={payload['backend_available']} {payload['reason']}\n",
        )
    return exit_code



def _run_cli_ai_subtitle(
    media: str,
    subtitle_out: str,
    result_json: str,
    *,
    logger: Any,
    model_size: str = "small",
    language: str = "zh",
    task: str = "transcribe",
) -> int:
    """无界面跑一次 AI 字幕（与 GUI「AI 生成 / AI 翻译」同一个后端）。

    为什么需要这个入口：windowed 打包版没有可靠 stdout，**"AI 字幕到底能不能用"
    必须由一次真实转写回答**。GUI 里的按钮走的是同一个
    :class:`SubprocessAsrBackend`，因此这里通过 = 打包版的 AI 字幕链路可用。

    退出码：``0`` 成功产出 SRT / ``1`` 失败（原因写进 JSON）/ ``2`` 内部异常。
    """
    from app.bootstrap import paths as app_paths
    from app.services.player.ai_subtitle import (
        SubprocessAsrBackend,
        subtitle_output_path,
    )

    started = time.monotonic()
    media_path = Path(media)
    srt_path = Path(subtitle_out) if subtitle_out else subtitle_output_path(
        media_path, language=language
    )
    payload: dict[str, Any] = {
        "ok": False,
        "media": str(media_path),
        "srt": str(srt_path),
        "model": model_size,
        "language": language,
        "task": task,
        "segments": 0,
        "device": "",
        "translation_backend": "",
        "ai_python": "",
        "ai_models_dir": "",
        "ai_problems": [],
        "error": "",
        "srt_preview": "",
        "raw_lines": [],
        "elapsed_s": 0.0,
    }
    exit_code = 1
    backend = None
    try:
        python_res = app_paths.ai_python()
        models_res = app_paths.models_dir()
        payload["ai_python"] = str(python_res.path) if python_res.path else ""
        payload["ai_models_dir"] = str(models_res.path) if models_res.path else ""

        backend = SubprocessAsrBackend()
        env = backend.probe()
        payload["ai_problems"] = list(env.problems)
        if not env.available:
            payload["error"] = env.reason()
        else:
            result = backend.generate(
                media_path,
                srt_path,
                model_size=model_size,
                language=language,
                task=task,
                progress=lambda percent, message: logger.info(
                    "AI 字幕进度 %.0f%% %s", percent, message
                ),
            )
            payload["ok"] = bool(result.ok)
            payload["segments"] = int(result.segments)
            payload["device"] = result.device
            payload["translation_backend"] = result.translation_backend
            payload["elapsed_ai_s"] = round(float(result.elapsed_sec), 2)
            payload["raw_lines"] = list(result.raw_lines or [])[-20:]
            payload["error"] = result.error
            if result.ok:
                srt = Path(result.srt_path or srt_path)
                payload["srt"] = str(srt)
                try:
                    text = srt.read_text(encoding="utf-8")
                except OSError:
                    text = ""
                payload["srt_bytes"] = len(text.encode("utf-8"))
                payload["srt_preview"] = "\n".join(text.splitlines()[:12])
        exit_code = 0 if payload["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - windowed 下不能把异常留给崩溃对话框
        logger.exception("AI 字幕异常")
        payload["error"] = payload["error"] or f"内部异常：{type(exc).__name__}: {exc}"
        exit_code = 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            written = _write_json_file(Path(result_json), payload)
            logger.info("AI 字幕 JSON %s：%s", "已写入" if written else "写入失败", result_json)
        logger.info(
            "AI 字幕结束：ok=%s segments=%s device=%s backend=%s error=%s",
            payload["ok"], payload["segments"], payload["device"] or "-",
            payload["translation_backend"] or "-", payload["error"] or "-",
        )
        _safe_write(
            sys.stdout,
            f"AI_SUBTITLE_{'OK' if payload['ok'] else 'FAILED'} {payload['srt']}"
            f" segments={payload['segments']} {payload['error']}\n",
        )
    return exit_code


def _run_cli_dump_geometry(
    result_json: str,
    *,
    logger: Any,
    context: Any,
    page: str = "downloader",
    width: int = 1040,
    height: int = 660,
) -> int:
    """诊断：创建真实窗口后导出一份几何报告（缺陷 4 的打包版取证通道）。

    为什么需要：窗口最小高度是否"放得下 1080p 工作区"是**运行期事实**，
    受 DPI 缩放与字体度量影响；靠源码态/离屏测量会得出与实际不一致的数字
    （本轮踩到：离屏 659px、打包版实际 1000+px）。这里让打包版自己报数。

    退出码：``0`` 报告已写出（判定看 JSON 的 ``fits_work_area`` 与 ``ok``）。
    """
    from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLineEdit, QPlainTextEdit, QPushButton, QSpinBox, QTableWidget, QWidget

    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "frozen": bool(getattr(sys, "frozen", False)),
        "page": page,
        "requested": {"width": width, "height": height},
        "error": "",
        "elapsed_s": 0.0,
    }
    exit_code = 1
    try:
        from app.ui.shell.main_window import MainWindow

        app = create_application([sys.argv[0]])
        window = MainWindow(context=context)
        _apply_window_icon(window, app)
        window.resize(width, height)
        window.show()
        for _ in range(12):
            app.processEvents()
        if page:
            window.navigate(page)
            for _ in range(12):
                app.processEvents()

        screen = app.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        minimum = window.minimumSizeHint()
        downloader = window.downloader_page
        tabs = downloader.tabs

        interactive = (QPushButton, QLineEdit, QComboBox, QSpinBox, QCheckBox, QPlainTextEdit, QTableWidget)
        clipped: list[str] = []
        counts: dict[str, int] = {}
        for index in range(tabs.count()):
            tabs.setCurrentIndex(index)
            for _ in range(6):
                app.processEvents()
            scroll = tabs.widget(index)
            title = tabs.tabText(index)
            checked = 0
            for widget in scroll.findChildren(QWidget):
                if not isinstance(widget, interactive):
                    continue
                checked += 1
                if not widget.isVisible():
                    clipped.append(f"{title}:{type(widget).__name__} 不可见")
                elif widget.width() < widget.minimumSizeHint().width():
                    clipped.append(
                        f"{title}:{type(widget).__name__} 被裁切 {widget.width()}<{widget.minimumSizeHint().width()}"
                    )
            counts[title] = checked
        tabs.setCurrentIndex(0)

        work_height = int(available.height()) if available is not None else 0
        payload.update(
            {
                "platform": app.platformName(),
                "device_pixel_ratio": float(screen.devicePixelRatio()) if screen is not None else 0.0,
                "logical_dpi": float(screen.logicalDotsPerInch()) if screen is not None else 0.0,
                "screen_geometry": {
                    "width": int(screen.geometry().width()) if screen is not None else 0,
                    "height": int(screen.geometry().height()) if screen is not None else 0,
                },
                "work_area": {
                    "width": int(available.width()) if available is not None else 0,
                    "height": work_height,
                },
                "window": {
                    "width": int(window.width()),
                    "height": int(window.height()),
                    "frame_width": int(window.frameGeometry().width()),
                    "frame_height": int(window.frameGeometry().height()),
                },
                "minimum_size_hint": {"width": minimum.width(), "height": minimum.height()},
                "window_minimum_size": {
                    "width": window.minimumSize().width(),
                    "height": window.minimumSize().height(),
                },
                "downloader_page": {
                    "height": downloader.height(),
                    "minimum_height": downloader.minimumSizeHint().height(),
                },
                "tabs": {
                    "height": tabs.height(),
                    "minimum_height": tabs.minimumSizeHint().height(),
                    "tab_control_counts": counts,
                },
                "task_table_height": downloader.task_table.height(),
                "log_view_height": downloader.log_view.height(),
                "clipped_controls": clipped,
            }
        )
        fits = minimum.height() <= work_height and window.height() == height
        payload["fits_work_area"] = bool(fits)
        payload["ok"] = bool(fits and not clipped)
        exit_code = 0 if payload["ok"] else 1
        window.close()
    except Exception as exc:  # noqa: BLE001 - 诊断入口也不能把异常留给崩溃对话框
        logger.exception("几何诊断异常")
        payload["error"] = f"{type(exc).__name__}: {exc}"
        exit_code = 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            _write_json_file(Path(result_json), payload)
        logger.info(
            "几何诊断：min=%sx%s window=%sx%s work=%sx%s fits=%s clipped=%d",
            payload.get("minimum_size_hint", {}).get("width"),
            payload.get("minimum_size_hint", {}).get("height"),
            payload.get("window", {}).get("width"),
            payload.get("window", {}).get("height"),
            payload.get("work_area", {}).get("width"),
            payload.get("work_area", {}).get("height"),
            payload.get("fits_work_area"),
            len(payload.get("clipped_controls") or []),
        )
        _safe_write(
            sys.stdout,
            f"GEOMETRY_{'OK' if payload.get('ok') else 'FAILED'} "
            f"min_height={payload.get('minimum_size_hint', {}).get('height')} "
            f"work_height={payload.get('work_area', {}).get('height')} "
            f"clipped={len(payload.get('clipped_controls') or [])}\n",
        )
    return exit_code


def _run_cli_translate_srt(
    source_srt: str,
    out_path: str,
    *,
    logger: Any,
    glossary_path: str = "",
    window: int = 8,
    src: str = "zh",
    dst: str = "en",
    result_json: str = "",
    settings: Any = None,
) -> int:
    """无界面跑**上下文翻译流水线**（1.1.0 新增）。

    为什么需要它：1.1.0 的上下文+术语+校验翻译只接在 GUI 面板里，
    打包版无法用命令行证明它真的工作（``--ai-subtitle --ai-task translate``
    走的是 Whisper 语音级翻译，质量弱）。这条命令让同一套服务可被端到端验证。

    退出码：``0`` 成功 / ``1`` 模型或依赖不可用（可读提示）/ ``2`` 内部异常。
    """
    import json as _json

    from app.services.player.translation_service import (
        Glossary,
        TranslationOptions,
        TranslationService,
        TranslateUnavailable,
        build_bilingual_srt,
    build_srt,
        parse_srt,
    )

    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "source_srt": source_srt,
        "out_srt": out_path,
        "src": src,
        "dst": dst,
        "window": window,
        "backend": "",
        "stats": {},
        "warnings": [],
        "error": "",
        "elapsed_s": 0.0,
    }

    def _finish(code: int) -> int:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            try:
                Path(result_json).parent.mkdir(parents=True, exist_ok=True)
                Path(result_json).write_text(
                    _json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError as exc:  # pragma: no cover - 磁盘异常
                logger.warning("翻译结果 JSON 写入失败：%s", exc)
        return code

    try:
        srt_text = Path(source_srt).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        payload["error"] = f"读不到源字幕：{exc}"
        logger.error(payload["error"])
        return _finish(2)

    cues = parse_srt(srt_text)
    if not cues:
        payload["error"] = "源字幕解析后没有任何条目（文件为空或格式不对）"
        logger.error(payload["error"])
        return _finish(2)

    glossary = Glossary()
    if glossary_path:
        try:
            # Glossary 的构造器直接吃 mapping（没有 from_mapping 工厂方法）
            glossary = Glossary(_json.loads(Path(glossary_path).read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            logger.warning("术语词典读取失败（按空词典继续）：%s", exc)

    options = TranslationOptions(window=max(4, min(16, int(window))))
    try:
        service = TranslationService.create(
            # 把设置当作 config 传进去：否则用户选的 translate_engine=api/opus
            # 会被忽略，永远走 argos（实测打包版就这么"看起来成功、其实没走 API"）。
            backend="auto",
            config=settings,
            glossary=glossary,
            options=options,
            src=src,
            dst=dst,
        )
    except TranslateUnavailable as exc:
        payload["error"] = str(exc)
        logger.error("翻译不可用：%s", exc)
        return _finish(1)

    try:
        result = service.translate_cues(cues)
    except Exception as exc:  # noqa: BLE001 - CLI 兜底，错误写进 JSON
        payload["error"] = f"翻译过程异常：{exc}"
        logger.exception("翻译过程异常")
        return _finish(2)

    payload["ok"] = True
    payload["backend"] = getattr(result, "backend", "argos")
    stats = getattr(result, "stats", None)
    stats_dict: dict[str, Any] = {}
    if stats is not None and hasattr(stats, "as_dict"):
        stats_dict = stats.as_dict()
    elif isinstance(stats, dict):
        stats_dict = dict(stats)
    payload["stats"] = stats_dict
    payload["warnings"] = list(getattr(result, "warnings", []) or [])

    # ★「翻译失败不得冒充成功」：整批全失败 / 一条都没译出来时，ok 必须是 False。
    #   这条规则在这里硬编码，不依赖调用方解释 stats。
    translated = int(stats_dict.get("translated", 0) or 0)
    failed = int(stats_dict.get("failed", 0) or 0)
    total = int(stats_dict.get("total", 0) or 0)
    skipped = int(stats_dict.get("skipped", 0) or 0)
    # 「源语言 == 目标语言」时全部条目是 skipped（**不是失败**）：
    # 1.3.0 起 translate_src 默认 auto、translate_dst 默认 zh，
    # 中文视频走默认设置必然命中这条，不能因此判失败。
    same_language_skip = total > 0 and skipped >= total and failed == 0
    if total > 0 and translated == 0 and not same_language_skip:
        payload["ok"] = False
        payload["error"] = (
            f"全部 {total} 条都没译出来（failed={failed}）："
            "译文仍是原文，或翻译子进程不可用。"
        )
        logger.error(payload["error"])
        return _finish(1)
    if failed > 0:
        # 部分失败：仍算成功产出，但必须在结果里明确可见，不能静默
        payload["partial"] = True
        payload["warnings"] = payload["warnings"] + [
            f"{failed}/{total} 条翻译失败，已保留原文并标记 failed"
        ]

    # TranslatedCue 只是"原文 cue + 译文"的包装；写回必须用 cue 的原始时间轴。
    # ``to_cue()`` 就是那条唯一合法路径（它内部 replace(self.cue, text=...)）。
    output_cues = [
        item.to_cue() if hasattr(item, "to_cue") else item for item in result.cues
    ]
    # 1.3.1：CLI 也遵守「字幕显示方式」设置（与一键翻译/面板保持一致）
    bilingual = True
    if settings is not None:
        try:
            bilingual = bool(settings.get("translate_bilingual", True))
        except Exception:  # noqa: BLE001 - 读不到就按默认
            bilingual = True
    if bilingual:
        translated_srt = build_bilingual_srt(result.cues, renumber=True)
    else:
        translated_srt = build_srt(output_cues)
    if out_path:
        try:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(translated_srt, encoding="utf-8")
        except OSError as exc:
            payload["error"] = f"写不出目标字幕：{exc}"
            payload["ok"] = False
            return _finish(2)
    else:
        _safe_write(translated_srt)

    payload["out_bytes"] = len(translated_srt.encode("utf-8"))
    return _finish(0)


def _run_cli_convert(
    source: str,
    target: str,
    *,
    logger: Any,
    result_json: str = "",
    profile: str = CONVERT_PROFILE_PR,
) -> int:
    """无界面跑一次格式转换（1.1.0 新增，打包版可判定入口）。

    1.0.0 就有格式转换能力，但只有 GUI 入口，打包版无法用命令行证明；
    这条让同一服务可被端到端验证。

    退出码：``0`` 成功 / ``1`` 转换失败（含产物不存在） / ``2`` 参数或内部异常。
    """
    import json as _json

    from app.services.downloader.download_service import DownloaderService

    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "source": source,
        "target": target,
        "profile": profile,
        "final_path": "",
        "bytes": 0,
        "error": "",
        "elapsed_s": 0.0,
    }

    def _finish(code: int) -> int:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if result_json:
            try:
                Path(result_json).parent.mkdir(parents=True, exist_ok=True)
                Path(result_json).write_text(
                    _json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError as exc:  # pragma: no cover
                logger.warning("转换结果 JSON 写入失败：%s", exc)
        return code

    if not Path(source).is_file():
        payload["error"] = f"源文件不存在：{source}"
        logger.error(payload["error"])
        return _finish(2)
    if not target.strip():
        payload["error"] = "必须用 --convert-out 指定输出文件路径"
        logger.error(payload["error"])
        return _finish(2)

    try:
        service = DownloaderService()
        result = service.convert(source, target, profile=profile)
    except Exception as exc:  # noqa: BLE001 - CLI 兜底
        payload["error"] = f"转换过程异常：{exc}"
        logger.exception("转换过程异常")
        return _finish(2)

    final_path = str(getattr(result, "final_path", "") or target)
    payload["final_path"] = final_path
    payload["error"] = str(getattr(result, "error", "") or "")
    ok = bool(getattr(result, "ok", False)) and Path(final_path).is_file()
    if ok:
        payload["ok"] = True
        payload["bytes"] = Path(final_path).stat().st_size
        _safe_write(sys.stdout, f"CONVERT_OK {final_path} {payload['bytes']}\n")
        return _finish(0)

    if Path(final_path).is_file():
        # 报告说失败但文件在 → 以"产物存在且非空"为准，但把矛盾记进日志
        size = Path(final_path).stat().st_size
        if size > 0:
            logger.warning("转换报告失败但产物存在（%s B），按成功处理并记录矛盾", size)
            payload["ok"] = True
            payload["bytes"] = size
            payload["warnings"] = ["服务层报失败但产物存在且非空"]
            _safe_write(sys.stdout, f"CONVERT_OK {final_path} {size}\n")
            return _finish(0)

    payload["ok"] = False
    payload["error"] = payload["error"] or "转换失败（产物不存在或为空）"
    logger.error(payload["error"])
    return _finish(1)


def _pump_events(app: Any, milliseconds: float) -> None:
    """在不调用 ``app.exec()`` 的前提下跑事件循环 N 毫秒（命令行自检用）。"""
    end = time.monotonic() + max(0.0, float(milliseconds) / 1000.0)
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def _run_cli_fullscreen_selftest(
    video: str,
    result_json: str,
    *,
    logger: Any,
    context: Any,
    window_factory: Any = None,
    settle_ms: int = 400,
    play_timeout_s: float = 15.0,
) -> int:
    """真全屏自检：打开视频 → 进入全屏 → 断言几何 → 退出 → 断言恢复。

    为什么需要它：windowed 打包版没有可靠 stdout，"视频到底有没有铺满屏幕、
    退出后布局有没有还原"是**运行期事实**，只能由程序自己报数。结果 JSON 里
    给出 ``checks`` 每一项的布尔值，``ok`` 是全体的与，退出码与 ``ok`` 一致。

    退出码：``0`` 自检通过 / ``1`` 自检不通过（原因写进 JSON）/ ``2`` 内部异常。
    """
    started = time.monotonic()
    payload: dict[str, Any] = {
        "ok": False,
        "video": str(video),
        "opened": False,
        "checks": {},
        "fullscreen": {},
        "restored": {},
        "playback": {"before": {}, "after": {}},
        "error": "",
        "elapsed_s": 0.0,
    }
    exit_code = 1
    window = None
    app = None
    try:
        from app.ui.pages.player.fullscreen import available_area_ratio, screen_for_window

        app = create_application([sys.argv[0]])
        if window_factory is None:
            from app.ui.shell.main_window import MainWindow

            window = MainWindow(context=context)
        else:
            window = window_factory(context)
        _apply_window_icon(window, app)
        window.show()
        _pump_events(app, settle_ms)

        page = getattr(window, "player_page", None)
        if page is None:
            raise RuntimeError("主窗口没有 player_page，无法做全屏自检")

        if video:
            payload["opened"] = bool(page.open_path(str(video)))
            if not payload["opened"]:
                payload["error"] = payload["error"] or "视频打开失败（播放内核不可用或文件不可读）"
            # 等真正开播（pos > 0.5s），再进入全屏
            deadline = time.monotonic() + play_timeout_s
            while time.monotonic() < deadline:
                _pump_events(app, 50)
                if float(getattr(window.player_service, "position", 0.0)) > 0.5:
                    break

        def _playback_state() -> dict[str, Any]:
            service = getattr(window, "player_service", None)
            return {
                "position": round(float(getattr(service, "position", 0.0)), 2),
                "duration": round(float(getattr(service, "duration", 0.0)), 2),
                "speed": round(float(getattr(service, "speed", 1.0)), 3),
                "volume": int(getattr(service, "volume", 0)),
                "path": str(getattr(service, "path", "")),
            }

        def _layout_state() -> dict[str, Any]:
            workbench = getattr(window, "workbench_page", None)
            splitter = getattr(workbench, "splitter", None)
            return {
                "workbench_sizes": [int(v) for v in (splitter.sizes() if splitter else [])],
                "player_sizes": [int(v) for v in page.main_splitter.sizes()],
                "nav_visible": bool(window.side_nav.isVisible()),
                "top_bar_visible": bool(window.top_bar.isVisible()),
                "status_visible": bool(window.statusBar().isVisible()),
                "downloader_visible": bool(window.downloader_page.isVisible()),
                "playlist_visible": bool(page.playlist_panel.isVisible()),
                "subtitle_visible": bool(page.subtitle_scroll.isVisible()),
                "window_state": window.windowState().name,
            }

        screen = screen_for_window(window)
        before_layout = _layout_state()
        before_playback = _playback_state()

        window_handle_before = int(page.video_widget.window_handle())
        page.enter_fullscreen()
        _pump_events(app, settle_ms)

        ratio = float(available_area_ratio(page.video_widget, screen))
        usable = screen.availableGeometry() if screen is not None else None
        payload["fullscreen"] = {
            "is_full_screen": bool(window.isFullScreen()),
            "video_area_ratio": round(ratio, 4),
            "video_size": [int(page.video_widget.width()), int(page.video_widget.height())],
            "screen_work_area": (
                [int(usable.width()), int(usable.height())] if usable is not None else [0, 0]
            ),
            "screen_name": screen.name() if screen is not None else "",
            "nav_visible": bool(window.side_nav.isVisible()),
            "top_bar_visible": bool(window.top_bar.isVisible()),
            "status_visible": bool(window.statusBar().isVisible()),
            "downloader_visible": bool(window.downloader_page.isVisible()),
            "playlist_visible": bool(page.playlist_panel.isVisible()),
            "subtitle_visible": bool(page.subtitle_scroll.isVisible()),
            "transport_in_overlay": bool(page.control_overlay.isVisible()),
            # mpv 的 wid 必须不变，否则会黑屏（这是真全屏的硬约束）
            "video_handle_stable": int(page.video_widget.window_handle()) == window_handle_before,
        }

        page.exit_fullscreen()
        _pump_events(app, settle_ms)

        after_layout = _layout_state()
        after_playback = _playback_state()
        payload["restored"] = after_layout
        payload["playback"] = {"before": before_playback, "after": after_playback}

        chrome_hidden = not any(
            payload["fullscreen"][key] for key in ("nav_visible", "top_bar_visible", "status_visible")
        )
        panel_hidden = not any(
            payload["fullscreen"][key] for key in ("playlist_visible", "subtitle_visible")
        )
        sizes_match = (
            before_layout["workbench_sizes"] == after_layout["workbench_sizes"]
            and before_layout["player_sizes"] == after_layout["player_sizes"]
        )
        playback_ok = bool(
            payload["opened"]
            and after_playback["duration"] > 0
            and after_playback["position"] > 0
            and after_playback["speed"] == before_playback["speed"]
            and after_playback["volume"] == before_playback["volume"]
        )

        payload["checks"] = {
            "entered_fullscreen": payload["fullscreen"]["is_full_screen"],
            "video_area_ratio_ge_0_90": ratio >= 0.90,
            "chrome_hidden": chrome_hidden,
            "panels_hidden": panel_hidden,
            "transport_floating": payload["fullscreen"]["transport_in_overlay"],
            "video_handle_stable": payload["fullscreen"]["video_handle_stable"],
            "exited_fullscreen": not bool(window.isFullScreen()),
            "chrome_restored": after_layout["nav_visible"] == before_layout["nav_visible"]
            and after_layout["top_bar_visible"] == before_layout["top_bar_visible"]
            and after_layout["status_visible"] == before_layout["status_visible"],
            "layout_restored": sizes_match
            and after_layout["playlist_visible"] == before_layout["playlist_visible"]
            and after_layout["subtitle_visible"] == before_layout["subtitle_visible"],
            "playback_continuous": playback_ok,
        }
        payload["ok"] = all(bool(value) for value in payload["checks"].values())
        if not payload["ok"] and not payload["error"]:
            failed = [name for name, value in payload["checks"].items() if not value]
            payload["error"] = "未通过：" + "、".join(failed)
        exit_code = 0 if payload["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - 自检入口不能把异常留给崩溃对话框
        logger.exception("真全屏自检异常")
        payload["error"] = payload["error"] or f"内部异常：{type(exc).__name__}: {exc}"
        exit_code = 2
    finally:
        payload["elapsed_s"] = round(time.monotonic() - started, 2)
        if window is not None:
            try:
                window.close()
            except Exception:  # noqa: BLE001
                logger.debug("自检窗口关闭失败", exc_info=True)
        if result_json:
            written = _write_json_file(Path(result_json), payload)
            logger.info("全屏自检 JSON %s：%s", "已写入" if written else "写入失败", result_json)
        logger.info(
            "全屏自检结束：ok=%s exit=%d ratio=%s error=%s",
            payload["ok"], exit_code,
            payload.get("fullscreen", {}).get("video_area_ratio", "-"),
            payload["error"] or "-",
        )
        _safe_write(
            sys.stdout,
            f"FULLSCREEN_SELFTEST_{'OK' if payload['ok'] else 'FAILED'} "
            f"ratio={payload.get('fullscreen', {}).get('video_area_ratio', '-')} "
            f"{payload['error']}\n",
        )
    return exit_code


def run(argv: Sequence[str] | None = None) -> int:
    """应用主流程，返回进程退出码。"""
    # 冻结态 yt-dlp 透传：必须早于 argparse，否则会被当作非法参数
    raw_args = list(argv) if argv is not None else list(sys.argv[1:])
    if raw_args and raw_args[0] == "--yt-dlp":
        return _run_ytdlp_passthrough(raw_args[1:])

    # ★★★ 必须是 run() 的第一件事 ★★★
    # python-mpv 在 `import mpv` 时按 %PATH% 搜索 libmpv-2.dll；任何 mpv 相关模块
    # 的导入都必须发生在 prepare_libmpv() 之后，否则直接抛 OSError（见
    # app/bootstrap/libmpv_env.py 的模块 docstring 与 docs/ENVIRONMENT.md §7-1）。
    from app.bootstrap.libmpv_env import prepare_libmpv

    libmpv_dll = prepare_libmpv()

    args_list = list(argv) if argv is not None else sys.argv[1:]
    args = build_parser().parse_args(args_list)

    if args.version:
        _safe_write(sys.stdout, f"{APP_DISPLAY_NAME} {__version__}\n")
        return 0

    # --- 启动基础设施（Qt 之前完成，日志才能记录早期错误）---
    from app.bootstrap.context import create_context
    from app.bootstrap.logging_setup import setup_logging

    context = create_context()
    logger = setup_logging(context.paths)
    from app.bootstrap.diagnostics import log_runtime_info

    log_runtime_info(logger)
    logger.info("启动 %s %s（home=%s）", APP_DISPLAY_NAME, __version__, context.paths.home)
    if libmpv_dll is not None:
        logger.info("libmpv 就绪：%s", libmpv_dll)
    else:
        logger.warning("libmpv 缺失：播放功能不可用（下载与媒体库不受影响）")

    # --probe-translate：离线翻译/AI 运行时探测（打包版验收用，无界面）
    if args.probe_translate:
        return _run_cli_probe_translate(
            args.result_json, logger=logger, settings=context.settings
        )

    # --scan-profile：无界面主页/频道扫描（只列条目，不下载）
    if args.scan_profile:
        return _run_cli_scan(
            args.scan_profile,
            args.limit,
            args.order,
            args.result_json,
            logger=logger,
        )

    # --ai-subtitle：无界面 AI 字幕（打包版"能不能转写"的唯一取证通道）
    if args.ai_subtitle:
        return _run_cli_ai_subtitle(
            args.ai_subtitle,
            args.subtitle_out,
            args.result_json,
            logger=logger,
            model_size=args.ai_model,
            language=args.ai_language,
            task=args.ai_task,
        )

    # --translate-srt：上下文翻译流水线（1.1.0 新增，打包版可判定入口）
    if args.translate_srt:
        return _run_cli_translate_srt(
            args.translate_srt,
            args.translate_out,
            logger=logger,
            glossary_path=args.translate_glossary,
            window=args.translate_window,
            src=args.translate_src,
            dst=args.translate_dst,
            result_json=args.result_json,
            settings=context.settings,
        )

    # --convert：格式转换（1.1.0 新增，打包版可判定入口）
    if args.convert:
        return _run_cli_convert(
            args.convert,
            args.convert_out,
            logger=logger,
            result_json=args.result_json,
            profile=args.convert_profile,
        )

    # --dump-geometry：诊断窗口几何（缺陷 4 的打包版取证通道）
    if args.dump_geometry:
        try:
            width_text, _, height_text = str(args.geometry_size).lower().partition("x")
            window_width, window_height = int(width_text), int(height_text)
        except (TypeError, ValueError):
            window_width, window_height = 1040, 660
        return _run_cli_dump_geometry(
            args.result_json,
            logger=logger,
            context=context,
            page=args.geometry_page,
            width=window_width,
            height=window_height,
        )

    # --fullscreen-selftest：真全屏自检（视频铺满 + 退出还原，打包版可判定）
    if args.fullscreen_selftest:
        return _run_cli_fullscreen_selftest(
            args.fullscreen_selftest,
            args.result_json,
            logger=logger,
            context=context,
        )

    # --download：无界面下载（供打包版验证与脚本化使用），走同一服务层
    if args.download:
        # 打包版（windowed）没有可靠 stdout，结果只能靠"结果文件 + 退出码"表达。
        return _run_cli_download(
            args.download,
            args.out or str(context.paths.home / "downloads"),
            args.result_json,
            context=context,
            logger=logger,
            kind=args.kind,
        )

    app = create_application([sys.argv[0], *args_list])

    from app.bootstrap.exception_hook import install_exception_hooks
    from app.ui.shell.main_window import MainWindow

    install_exception_hooks(event_bus=context.event_bus, log_path=context.paths.log_file)

    window = MainWindow(context=context)
    # application 图标（见 create_application）理论上已被继承，这里显式再设一次：
    # 少数环境不跟随，任务栏/标题栏会露出默认图标。
    _apply_window_icon(window, app)
    window.show()

    if args.page:
        window.navigate(str(args.page))
    # 裸路径兜底：文件关联/拖拽传进来的位置参数等同 --open（只取第一个）
    if not args.open and args.files:
        args.open = args.files[0]
        if len(args.files) > 1:
            logger.warning(
                "位置参数给了 %d 个路径，只用第一个：%s（忽略 %d 个）",
                len(args.files), args.open, len(args.files) - 1,
            )
    if args.open:
        window.player_page.open_path(str(args.open))
        if args.frame_out:
            # 取帧（打包版"真的出画"的硬证据）：多策略 + 每步日志，失败就如实报
            from app.services.player.frame_capture import capture_frame as _capture
            from app.services.player.frame_capture import wait_until_playing as _wait

            player = window.player_service
            raw = getattr(player.engine, "raw", None)

            def _state() -> dict:
                width = 0
                try:
                    if raw is not None:
                        params = raw.get_video_params() or {}
                        width = int(params.get("w") or params.get("width") or 0)
                except Exception:  # noqa: BLE001
                    width = 0
                return {
                    "duration": float(player.duration),
                    "position": float(player.position),
                    "width": width,
                }

            state = _wait(_state, timeout=15.0)
            logger.info("抓帧前状态：duration=%.2f position=%.2f width=%s",
                        state.get("duration", 0), state.get("position", 0), state.get("width"))

            mpv_instance = getattr(raw, "_mpv", None)
            outcome = None
            if mpv_instance is not None:
                outcome = _capture(mpv_instance, args.frame_out, logger=logger)
            if outcome is not None and outcome.ok:
                logger.info("抓帧成功 strategy=%s bytes=%s path=%s",
                            outcome.strategy, outcome.bytes, outcome.path)
                _safe_write(sys.stdout, f"FRAME_OK {outcome.path} {outcome.bytes} strategy={outcome.strategy}\n")
            else:
                reason = outcome.reason if outcome is not None else "无法取得 mpv 实例"
                logger.error("抓帧失败：%s attempts=%s", reason, outcome.attempts if outcome else "-")
                _safe_write(sys.stdout, f"FRAME_FAILED {reason}\n")

    if args.smoke:
        from PySide6.QtCore import QTimer

        logger.info("冒烟模式：%dms 后自动退出", SMOKE_EXIT_DELAY_MS)
        QTimer.singleShot(SMOKE_EXIT_DELAY_MS, app.quit)

    if args.open and args.frame_out:
        # ★ 取帧是"取证命令"，必须在取完帧后**自己退出**。
        #   以前这里没有退出路径 → 窗口留在事件循环里、进程不返回，
        #   调用方超时后被强杀，Windows 记成原生崩溃码（0xC0000409），
        #   看起来像"打包版崩溃"，实为 CLI 缺少退出路径。
        from PySide6.QtCore import QTimer

        logger.info("取帧模式：%dms 后自动退出（取证命令不得挂在事件循环里）", SMOKE_EXIT_DELAY_MS)
        QTimer.singleShot(SMOKE_EXIT_DELAY_MS, app.quit)

    exit_code = int(app.exec())
    logger.info("事件循环结束，退出码 %d", exit_code)
    return exit_code


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
