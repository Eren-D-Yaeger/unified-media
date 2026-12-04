"""硬字幕 OCR（调用外部 videocr-cli.exe，把画面里的字幕识别成 SRT）。

**零 Qt 依赖**：本模块属于 ``app/services`` 层，只用标准库 + ``app.bootstrap.paths``
（后者也是纯标准库），UI 层拿到 :class:`OcrResult` 后自己决定怎么显示。

## 为什么是外部 CLI

VideOCR（PaddleOCR）是 Python 生态里对中文硬字幕识别质量最好的一档，但它拖
1.2 GB 的 PaddleOCR 运行时 + PyInstaller 自解压包，直接塞进主程序既打不进包
也不好维护。上游提供``videocr-cli.exe``免安装包，因此这里只做**调用 + 解析**。

本机实测（2026-11，1080p / 3 分 04 秒 / 584 帧，CPU）：exit=0、58.7 秒、
SRT 4902 bytes / 335 行，中文+空格+``#`` 的视频名完全正常（VSE 在这点上会挂）。

## 组件探测（顺序即优先级，先命中先得）

1. 环境变量 ``UNIFIEDMEDIA_VIDEOCR``（可给 exe 路径，也可给目录）
2. 设置项 ``videocr_dir``（读 ``%LOCALAPPDATA%\\UnifiedMedia\\config\\settings.json``，
   实际路径走 :func:`app.bootstrap.paths.resolve_paths`，不硬编码 LOCALAPPDATA）
3. ``<安装根>\\videocr\\videocr-cli.exe``（安装根：冻结态=exe 所在目录，源码态=工程根）
4. ``<安装根>\\..\\videocr\\videocr-cli.exe``
5. ``<数据根>\\videocr\\videocr-cli.exe``（默认即 ``%LOCALAPPDATA%\\UnifiedMedia\\videocr``）

前两条可给"目录"，目录内按 ``videocr-cli.exe`` → ``videocr-cli-CPU-v*\\videocr-cli.exe``
的顺序找（**不递归**：组件目录 1.2 GB，递归 glob 会白扫几万次）。

## 子进程约定（每条都踩过坑，别改）

* ``stderr=STDOUT`` + ``text`` + ``encoding="utf-8"``：它输出就是 UTF-8，
  Windows 默认 cp936 会把中文进度读成乱码；
* ``creationflags=CREATE_NO_WINDOW``：主程序是 windowed，不加会闪一个黑框；
* **必须持续读 stdout**：不读会填满管道（Windows 约 64 KB）导致子进程阻塞在
  write、父进程阻塞在 wait 的永久互锁。这里是独立读线程 + 主循环轮询；
* 工作目录 = exe 所在目录：它按相对路径找同目录的 PaddleOCR 子目录；
* ``--use_gpu`` 收的是字符串 ``"false"``/``"true"``，不是开关。

## 进度

上游只打印英文行。**v1.6.0 实测原文**（2026-11，``--time_start 00:01 --time_end 00:04``
的短切片，原始 stdout 逐行照抄）::

    Step 1/3: Processing video... Current: 00:00:01 / 00:00:04, Frame: 1
    Step 2/3: Performing Text-Detection on image 1 of 2
    Step 3/3: Performing OCR on image 1 of 17
    Generating subtitles...

注意：任务书/旧版文档里的 ``Step 1/3: Extracting images from video...`` 在 v1.6.0
里**已经不打印了**，抽帧阶段改成了 ``Processing video ... Frame: N``。两条都认
（见 :func:`_parse_progress_line`），否则新版的抽帧阶段在 UI 上完全没有反馈。

:func:`_parse_progress_line` 是这条规则**唯一**实现（抽帧 0% → OCR 占 0~95% →
写 SRT 97% → 完成 100%），留给最后写文件的 5% 是为了让 100% 只在**文件真的
落盘之后**出现，避免进度条到顶但还没结果。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.bootstrap.paths import install_root, resolve_paths

_LOGGER = logging.getLogger(__name__)

#: 覆盖 videocr 组件位置的环境变量（可给 exe 路径，也可给目录）。
ENV_VIDEOCR: str = "UNIFIEDMEDIA_VIDEOCR"

#: 设置文件里保存组件目录的键。
SETTINGS_KEY_VIDEOCR_DIR: str = "videocr_dir"

#: 组件内的可执行文件名。
EXE_NAME: str = "videocr-cli.exe"

#: 组件目录名（``videocr``）。
COMPONENT_DIR_NAME: str = "videocr"

#: 版本号子目录的 glob（``videocr-cli-CPU-v1.6.0``）。
_VERSION_DIR_PATTERNS: tuple[str, ...] = ("videocr-cli-CPU-v*", "videocr-cli-v*")

_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: 错误信息里保留的 stdout 行数。
TAIL_LINES: int = 15

#: 错误信息正文的最大长度（字）。
TAIL_CHARS: int = 500

#: 轮询 stdout 的间隔（秒）——同时决定了取消/超时的响应粒度。
_POLL_INTERVAL_S: float = 0.2

#: 进程已 EOF 后等它退出的最长时间（秒）。
_WAIT_AFTER_EOF_S: float = 10.0

#: 杀进程后等它消失的最长时间（秒）。
_WAIT_AFTER_KILL_S: float = 5.0

#: ``--help`` 探测的超时（秒）；实测冷启动约 0.6 秒，给足余量。
_PROBE_TIMEOUT_S: float = 30.0

#: 统计组件目录体积时最多看多少个目录项（1.2 GB 目录，防止极端情况卡住）。
_SIZE_SCAN_LIMIT: int = 60000

#: 进度上限：OCR 阶段最多到 95%，最后 5% 留给"生成 SRT/落盘"。
_OCR_PERCENT_CEIL: float = 95.0

_OCR_LINE_RE = re.compile(r"Performing OCR on image\s+(\d+)\s+of\s+(\d+)", re.IGNORECASE)
_EXTRACT_LINE_RE = re.compile(r"Extracting images", re.IGNORECASE)
_GENERATE_LINE_RE = re.compile(r"Generating subtitles", re.IGNORECASE)
# v1.6.0 的实际抽帧行（任务书给的是旧版措辞 "Extracting images from video..."）：
#   ``Step 1/3: Processing video... Current: 00:00:01 / 00:00:04, Frame: 1``
_PROCESS_VIDEO_RE = re.compile(r"Processing video", re.IGNORECASE)
_PROCESS_VIDEO_TIME_RE = re.compile(r"Current:\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*/\s*(\d{1,2}:\d{2}(?::\d{2})?)")
#   ``Step 2/3: Performing Text-Detection on image 1 of 2``
_TEXT_DETECT_RE = re.compile(
    r"Performing Text-Detection on image\s+(\d+)\s+of\s+(\d+)", re.IGNORECASE
)
_SRT_INDEX_RE = re.compile(r"(?m)^\s*\d+\s*$")

#: 读线程放下这个哨兵表示 stdout 已到 EOF。
_EOF = object()


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class OcrEnvironment:
    """OCR 组件是否可用。"""

    available: bool
    exe_path: str = ""
    reason: str = ""  # available=False 时给人看的原因
    size_mb: float = 0.0  # 组件目录体积（提示用户"这功能要 1.2 GB"）


@dataclass
class OcrResult:
    """一次硬字幕提取的结果。"""

    ok: bool
    srt_path: str = ""
    error: str = ""
    elapsed_s: float = 0.0
    segments: int = 0  # SRT 里的字幕段数
    cancelled: bool = False


@dataclass
class _RunSpec:
    """一次子进程运行的完整输入（真实 runner 与测试假 runner 共用）。

    Attributes:
        command: 完整命令行（含 exe 与全部参数）。
        cwd: 子进程工作目录（= exe 所在目录，它按相对路径找同目录依赖）。
        on_line: 每读到一行 stdout 就回调一次（进度解析挂在它上面）。
        should_stop: 调用方自己的取消判据（UI 传进来）。
        cancel_event: :meth:`HardSubtitleService.cancel` 置位的信号。
        timeout_s: 总超时（秒）。
    """

    command: list[str]
    cwd: Path
    on_line: Callable[[str], None]
    should_stop: Callable[[], bool]
    cancel_event: threading.Event
    timeout_s: float

    def output_path(self) -> Path | None:
        """从命令行里取 ``--output`` 的值（假 runner 用，省得自己解析）。"""
        try:
            index = self.command.index("--output")
        except ValueError:
            return None
        if index + 1 >= len(self.command):
            return None
        return Path(self.command[index + 1])


@dataclass
class _RunOutcome:
    """一次子进程运行的结果（runner 的返回类型）。"""

    returncode: int | None = None
    cancelled: bool = False
    timed_out: bool = False
    error: str = ""
    tail: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 进度解析（纯函数，单测直接打它）
# ---------------------------------------------------------------------------
def _parse_progress_line(line: str) -> tuple[float, str] | None:
    """把上游一行 stdout 翻译成 ``(percent 0~100, 人话消息)``；无关行返回 ``None``。

    只认实测出现过的几种行，其它一概不回调（否则状态栏会被日志刷屏）::

        Step 1/3: Processing video... Current: 00:00:01 / 00:00:04, Frame: 1  → 0    正在抽帧
        Step 1/3: Extracting images from video...                             → 0    正在抽帧
        Step 2/3: Performing Text-Detection on image 1 of 2                   → 0    检测文本区域
        Step 3/3: Performing OCR on image 561 of 584                          → 91.3 识别字幕 561/584 帧
        Generating subtitles...                                               → 97   正在生成 SRT

    前两个阶段（抽帧 / 文本检测）**只报 0%，靠 message 反馈**：这是刻意的。
    OCR 阶段的百分比按契约是 ``cur/total*95``，长视频里 ``1/584`` 只有 0.16%，
    若给前面阶段任何正数，进度条就会从"几 %"倒退回 0.16%——倒退比停在 0 更糟。
    想给前段真实进度，得把契约改成 OCR 吃 ``5~95`` 区间（需要 UI 侧一起改）。
    """
    text = (line or "").strip()
    if not text:
        return None

    match = _OCR_LINE_RE.search(text)
    if match is not None:
        try:
            current = int(match.group(1))
            total = int(match.group(2))
        except (TypeError, ValueError):  # pragma: no cover - 正则已保证是数字
            return None
        if total <= 0:
            return 0.0, "正在识别字幕…"
        percent = current / total * _OCR_PERCENT_CEIL
        percent = max(0.0, min(_OCR_PERCENT_CEIL, percent))
        return percent, f"识别字幕 {current}/{total} 帧"

    if _PROCESS_VIDEO_RE.search(text) is not None:
        current_time = _PROCESS_VIDEO_TIME_RE.search(text)
        if current_time is not None:
            return 0.0, f"正在抽帧 {current_time.group(1)}/{current_time.group(2)}"
        return 0.0, "正在抽帧…"

    if _EXTRACT_LINE_RE.search(text) is not None:
        return 0.0, "正在抽帧…"

    match = _TEXT_DETECT_RE.search(text)
    if match is not None:
        return 0.0, f"正在检测文本区域 {match.group(1)}/{match.group(2)}"

    if _GENERATE_LINE_RE.search(text) is not None:
        return 97.0, "正在生成 SRT…"

    return None


# ---------------------------------------------------------------------------
# 组件探测
# ---------------------------------------------------------------------------
def _install_root_for(root: Path | None) -> Path:
    """探测基准目录：``root`` 优先（测试注入），否则按冻结/源码态取安装根。"""
    if root is None:
        return install_root()
    try:
        return Path(root).expanduser().resolve()
    except OSError:  # pragma: no cover - 极端路径（无权限/长度）
        return Path(root).expanduser().absolute()


def _candidates_in(directory: Path) -> list[Path]:
    """目录内按已知相对路径拼候选（**不递归**，见模块 docstring）。"""
    candidates: list[Path] = [directory / EXE_NAME]
    for pattern in _VERSION_DIR_PATTERNS:
        try:
            children = sorted(directory.glob(pattern), reverse=True)
        except OSError:  # pragma: no cover - 目录不可读时跳过
            continue
        for child in children:
            candidate = child / EXE_NAME
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _exe_from_hint(value: str | Path | None) -> Path | None:
    """把"路径或目录"这类用户输入解析成 exe 路径；解析不出返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip().strip('"').strip("'")
    if not text:
        return None
    candidate = Path(os.path.expandvars(text)).expanduser()
    try:
        candidate = candidate.resolve()
    except OSError:  # pragma: no cover - 极端路径
        candidate = candidate.absolute()
    try:
        if candidate.is_file():
            return candidate
        if candidate.is_dir():
            for item in _candidates_in(candidate):
                if item.is_file():
                    return item
    except OSError:  # pragma: no cover - 探测本身不该改变结果
        return None
    return None


def _settings_videocr_dir() -> str:
    """从设置文件读 ``videocr_dir``（读不到一律返回空串，绝不抛）。"""
    try:
        settings_file = resolve_paths().settings_file
    except (OSError, ValueError):  # pragma: no cover - 环境异常
        return ""
    try:
        if not settings_file.is_file():
            return ""
        text = settings_file.read_text(encoding="utf-8")
        payload = json.loads(text) if text.strip() else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get(SETTINGS_KEY_VIDEOCR_DIR) or "").strip()


def _search_directories(base: Path) -> tuple[tuple[str, Path], ...]:
    """按探测顺序给出 ``(规则说明, 目录)``（去重，保持顺序）。"""
    try:
        home = resolve_paths().home
    except (OSError, ValueError):  # pragma: no cover - 环境异常
        home = base / COMPONENT_DIR_NAME
    raw: tuple[tuple[str, Path], ...] = (
        (f"exe目录/{COMPONENT_DIR_NAME}", base / COMPONENT_DIR_NAME),
        (f"exe目录/../{COMPONENT_DIR_NAME}", base.parent / COMPONENT_DIR_NAME),
    )
    # 源码态（python -m app.main）下 base 是项目根，组件通常在 build 好的
    # dist\videocr 里 —— 不加这条，开发时必须每次手动设环境变量。
    # 冻结态不加：那时 base 已经是 dist\UnifiedMedia，再拼 dist 是无意义路径。
    if not getattr(sys, "frozen", False):
        raw += ((f"项目根/dist/{COMPONENT_DIR_NAME}", base / "dist" / COMPONENT_DIR_NAME),)
    raw += ((f".../{COMPONENT_DIR_NAME}", home / COMPONENT_DIR_NAME),)
    seen: set[str] = set()
    ordered: list[tuple[str, Path]] = []
    for rule, directory in raw:
        key = os.path.normcase(str(directory))
        if key in seen:
            continue
        seen.add(key)
        ordered.append((rule, directory))
    return tuple(ordered)


def searched_paths(root: Path | None = None) -> tuple[str, ...]:
    """给用户看的"我找过哪些地方"（报错文案用）。"""
    base = _install_root_for(root)
    lines: list[str] = [
        f"环境变量 {ENV_VIDEOCR}",
        f"设置项 {SETTINGS_KEY_VIDEOCR_DIR}",
    ]
    for rule, directory in _search_directories(base):
        lines.append(f"{rule}（{directory / EXE_NAME}）")
    return tuple(lines)


def find_videocr_exe(root: Path | None = None) -> Path | None:
    """按固定顺序找 ``videocr-cli.exe``，找不到返回 ``None``。

    Args:
        root: 覆盖安装根（测试注入用）。非空时第 3/4 条规则改在它下面找，
            环境变量与设置项仍然优先级最高（它们本来就是"用户显式指定"）。
    """
    from_hint = _exe_from_hint(os.environ.get(ENV_VIDEOCR))
    if from_hint is not None:
        return from_hint

    from_settings = _exe_from_hint(_settings_videocr_dir())
    if from_settings is not None:
        return from_settings

    for _rule, directory in _search_directories(_install_root_for(root)):
        for candidate in _candidates_in(directory):
            try:
                if candidate.is_file():
                    return candidate
            except OSError:  # pragma: no cover
                continue
    return None


def _check_runnable(exe: Path) -> tuple[bool, str]:
    """``videocr-cli.exe --help`` 跑一遍，确认二进制真能起来。

    注意：**不看退出码**。实测这个打包产物 ``--help`` 打印完 usage 后退出码是
    ``-1``（PyInstaller + argparse 的组合行为），拿退出码判"能不能跑"会把好组件
    判成坏组件。判据是"有没有打出 usage 与 ``--video_path``"。
    """
    try:
        completed = subprocess.run(
            [str(exe), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return False, f"videocr-cli.exe 启动超时（>{_PROBE_TIMEOUT_S:.0f}s），组件可能已损坏"
    except OSError as exc:
        return False, f"无法启动 videocr-cli.exe：{exc}"
    output = (completed.stdout or "") + (completed.stderr or "")
    if "--video_path" not in output or "usage:" not in output:
        return False, "videocr-cli.exe 启动异常（--help 没有输出用法），组件可能不完整"
    return True, ""


def _component_size_mb(directory: Path) -> float:
    """组件目录体积（MB，保留 1 位小数）。任何 OSError 都当 0 处理。"""
    total = 0
    visited = 0
    stack: list[Path] = [directory]
    while stack and visited < _SIZE_SCAN_LIMIT:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited >= _SIZE_SCAN_LIMIT:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return round(total / (1024 * 1024), 1)


def probe_environment() -> OcrEnvironment:
    """探测组件是否可用（找 exe + 校验能跑起来 + 算目录体积）。永不抛异常。"""
    try:
        return HardSubtitleService().probe()
    except Exception:  # noqa: BLE001 - 探测接口对上层承诺"永不抛"
        _LOGGER.warning("探测 OCR 组件时出现未预期错误", exc_info=True)
        return OcrEnvironment(available=False, reason="探测 OCR 组件时出错（详见日志）")


# ---------------------------------------------------------------------------
# 子进程运行
# ---------------------------------------------------------------------------
def _kill_tree(process: subprocess.Popen[str]) -> None:
    """杀掉子进程**及其子进程**，再等它消失。

    ``taskkill /F /T`` 是 Windows 上唯一可靠的方式：videocr-cli 会再起子进程
    （抽帧/OCR worker），只 ``kill()`` 父进程会留一堆孤儿继续吃 CPU。
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_WAIT_AFTER_KILL_S * 3,
                creationflags=_CREATE_NO_WINDOW,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - 尽力而为
            pass
    try:
        process.kill()
    except OSError:  # pragma: no cover - 已经退出
        pass
    try:
        process.wait(timeout=_WAIT_AFTER_KILL_S)
    except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
        pass


def _stop_requested(should_stop: Callable[[], bool] | None) -> bool:
    """问一次 ``should_stop``；它自己抛异常时按"不取消"处理。"""
    if should_stop is None:
        return False
    try:
        return bool(should_stop())
    except Exception:  # noqa: BLE001 - UI 侧判据出错不该打断 OCR
        _LOGGER.debug("should_stop 回调抛异常（按未取消处理）", exc_info=True)
        return False


def _emit(on_line: Callable[[str], None], line: str) -> None:
    """把一行 stdout 交给回调；回调抛异常一律吞掉（UI 崩了不能影响读进程）。"""
    try:
        on_line(line)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("stdout 行回调抛异常（已忽略）", exc_info=True)


def _run_process(spec: _RunSpec) -> _RunOutcome:
    """真实 runner：起子进程、持续读 stdout、按取消/超时杀进程树。"""
    outcome = _RunOutcome()
    tail: deque[str] = deque(maxlen=TAIL_LINES)
    try:
        process = subprocess.Popen(
            [str(part) for part in spec.command],
            cwd=str(spec.cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        outcome.error = f"无法启动 videocr-cli.exe：{exc}"
        return outcome

    pending: queue.Queue[object] = queue.Queue()

    def _pump() -> None:
        stream = process.stdout
        try:
            if stream is not None:
                for raw in stream:
                    pending.put(str(raw).rstrip("\r\n"))
        except (OSError, ValueError):  # pragma: no cover - 杀进程时的正常抖动
            pass
        finally:
            pending.put(_EOF)
            try:
                if stream is not None:
                    stream.close()
            except OSError:  # pragma: no cover
                pass

    reader = threading.Thread(target=_pump, name="videocr-stdout", daemon=True)
    reader.start()

    # 用 perf_counter 而不是 monotonic：Windows 的 time.monotonic() 走
    # GetTickCount64，粒度约 15.6 ms，短任务量出 elapsed_s=0.0（实测）。
    deadline = time.perf_counter() + max(float(spec.timeout_s), 0.0)
    while True:
        item: object = None
        try:
            item = pending.get(timeout=_POLL_INTERVAL_S)
        except queue.Empty:
            item = None
        if item is _EOF:
            break
        if item is not None:
            line = str(item)
            tail.append(line)
            _emit(spec.on_line, line)
        if spec.cancel_event.is_set() or _stop_requested(spec.should_stop):
            outcome.cancelled = True
            _kill_tree(process)
            break
        if time.perf_counter() >= deadline:
            outcome.timed_out = True
            _kill_tree(process)
            break

    outcome.tail = list(tail)
    if outcome.cancelled or outcome.timed_out:
        outcome.returncode = process.poll()
        if outcome.returncode is None:
            try:
                outcome.returncode = process.wait(timeout=_WAIT_AFTER_KILL_S)
            except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
                outcome.returncode = -1
        return outcome

    try:
        outcome.returncode = int(process.wait(timeout=_WAIT_AFTER_EOF_S))
    except subprocess.TimeoutExpired:  # pragma: no cover - 读到 EOF 却不退出
        _kill_tree(process)
        outcome.returncode = -1
    except OSError:  # pragma: no cover
        outcome.returncode = -1
    return outcome


# ---------------------------------------------------------------------------
# 结果解析
# ---------------------------------------------------------------------------
def _count_segments(srt_file: Path) -> int:
    """数 SRT 段数：优先用 ``translation_service.parse_srt``，失败退化成数序号行。"""
    try:
        text = srt_file.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return 0
    try:
        from app.services.player.translation_service import parse_srt

        cues = parse_srt(text)
    except Exception:  # noqa: BLE001 - 解析器不可用时退回正则，绝不因统计失败而判 OCR 失败
        _LOGGER.debug("parse_srt 不可用，改用正则数段数", exc_info=True)
        cues = []
    if cues:
        return len(cues)
    return len(_SRT_INDEX_RE.findall(text))


def _tail_text(lines: list[str]) -> str:
    """把 stdout 尾部拼成一段可读错误信息（最多 :data:`TAIL_CHARS` 字）。"""
    joined = "\n".join(part for part in lines[-TAIL_LINES:] if part is not None).strip()
    if not joined:
        return ""
    return joined[-TAIL_CHARS:]


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
class HardSubtitleService:
    """一次 OCR 提取任务。可复用，但同一时刻只跑一个。"""

    def __init__(
        self,
        exe: Path | None = None,
        *,
        _runner: Callable[[_RunSpec], _RunOutcome] | None = None,
    ) -> None:
        """初始化。

        Args:
            exe: 显式指定的 ``videocr-cli.exe``（UI 一般不用给，走自动探测）。
            _runner: **内部用**（下划线前缀）——子进程执行器，默认
                :func:`_run_process`。存在的唯一目的是让单测能注入假 runner，
                不依赖 1.2 GB 组件与 58 秒真实 OCR；业务代码不要传。
        """
        self._explicit_exe: Path | None = Path(exe) if exe is not None else None
        self._runner: Callable[[_RunSpec], _RunOutcome] = _runner or _run_process
        self._cancel_event = threading.Event()
        self._lock = threading.Lock()

    # ---- 组件 -----------------------------------------------------------
    def _resolved_exe(self) -> Path | None:
        """本次要用的 exe（显式指定的优先，其次自动探测）。"""
        if self._explicit_exe is not None:
            return self._explicit_exe
        return find_videocr_exe()

    def probe(self) -> OcrEnvironment:
        """探测组件是否可用。永不抛异常。"""
        try:
            exe = self._resolved_exe()
            if exe is None:
                return OcrEnvironment(
                    available=False,
                    reason=(
                        "未找到 videocr-cli.exe。已查找：" + "；".join(searched_paths())
                    ),
                )
            if not exe.is_file():
                return OcrEnvironment(
                    available=False,
                    exe_path=str(exe),
                    reason=f"指定的 videocr-cli.exe 不存在：{exe}",
                )
            ok, detail = _check_runnable(exe)
            size_mb = _component_size_mb(exe.parent)
            if not ok:
                return OcrEnvironment(
                    available=False, exe_path=str(exe), reason=detail, size_mb=size_mb
                )
            return OcrEnvironment(available=True, exe_path=str(exe), size_mb=size_mb)
        except Exception:  # noqa: BLE001 - 探测接口对上层承诺"永不抛"
            _LOGGER.warning("探测 OCR 组件时出现未预期错误", exc_info=True)
            return OcrEnvironment(available=False, reason="探测 OCR 组件时出错（详见日志）")

    # ---- 主流程 ---------------------------------------------------------
    def extract(
        self,
        video_path: str | Path,
        output_path: str | Path,
        *,
        lang: str = "ch",
        on_progress: Callable[[float, str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        timeout_s: float = 1800.0,
    ) -> OcrResult:
        """跑一次提取。``on_progress(percent 0~100, message)``。绝不抛异常。

        ``should_stop`` 返回 True 时终止子进程、删除半成品 SRT、返回
        ``cancelled=True``。
        """
        started = time.perf_counter()
        if not self._lock.acquire(blocking=False):
            return OcrResult(ok=False, error="已有一次 OCR 任务在进行中")
        self._cancel_event.clear()
        try:
            result = self._extract_locked(
                video_path,
                output_path,
                lang=lang,
                on_progress=on_progress,
                should_stop=should_stop,
                timeout_s=timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - 对 UI 承诺"绝不抛"
            _LOGGER.exception("硬字幕 OCR 出现未预期错误")
            result = OcrResult(ok=False, error=f"OCR 出错：{exc}")
        finally:
            self._lock.release()
        result.elapsed_s = round(time.perf_counter() - started, 3)
        return result

    def cancel(self) -> None:
        """从别的线程中止当前任务（UI 的取消按钮用）。

        只置位事件——**不直接 kill 子进程**：kill 要和读线程抢 ``stdout``，
        容易在 Windows 上死锁。真正动手的是主循环。
        """
        self._cancel_event.set()

    # ---- 内部 -----------------------------------------------------------
    def _extract_locked(
        self,
        video_path: str | Path,
        output_path: str | Path,
        *,
        lang: str,
        on_progress: Callable[[float, str], None] | None,
        should_stop: Callable[[], bool] | None,
        timeout_s: float,
    ) -> OcrResult:
        video = Path(video_path)
        if not video.is_file():
            return OcrResult(ok=False, error=f"视频不存在：{video}")

        output = Path(output_path)
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return OcrResult(ok=False, error=f"无法创建输出目录 {output.parent}：{exc}")

        exe = self._resolved_exe()
        if exe is None:
            return OcrResult(
                ok=False,
                error=(
                    "未找到 videocr-cli.exe，请把 videocr 组件放到 "
                    f"<安装目录>\\{COMPONENT_DIR_NAME}\\ 下（内含 {EXE_NAME}）。"
                    "已查找：" + "；".join(searched_paths())
                ),
            )
        if not exe.is_file():
            return OcrResult(ok=False, error=f"未找到 videocr-cli.exe（路径不存在）：{exe}")

        # 取消时只删"本次跑出来的"半成品：取消前就存在、且本次没被改动的旧文件保留。
        try:
            pre_mtime = output.stat().st_mtime_ns if output.exists() else None
        except OSError:  # pragma: no cover
            pre_mtime = None

        command = [
            str(exe),
            "--video_path",
            str(video),
            "--output",
            str(output),
            "--lang",
            lang,
            "--use_gpu",
            "false",
        ]

        def handle_line(line: str) -> None:
            parsed = _parse_progress_line(line)
            if parsed is None:
                return
            percent, message = parsed
            if on_progress is None:
                return
            try:
                on_progress(percent, message)
            except Exception:  # noqa: BLE001 - UI 侧崩了不能影响读进程
                _LOGGER.debug("进度回调抛异常（已忽略）", exc_info=True)

        spec = _RunSpec(
            command=command,
            cwd=exe.parent,
            on_line=handle_line,
            should_stop=should_stop or (lambda: False),
            cancel_event=self._cancel_event,
            timeout_s=timeout_s,
        )
        outcome = self._runner(spec)

        if outcome.error:
            return OcrResult(ok=False, error=outcome.error)

        if outcome.cancelled:
            self._discard_partial(output, pre_mtime)
            return OcrResult(ok=False, cancelled=True, error="已取消")

        if outcome.timed_out:
            self._discard_partial(output, pre_mtime)
            return OcrResult(ok=False, error=f"超时（{timeout_s:g}s）")

        if outcome.returncode != 0:
            detail = _tail_text(outcome.tail)
            suffix = f"：{detail}" if detail else "（没有输出）"
            return OcrResult(
                ok=False, error=f"videocr-cli.exe 退出码 {outcome.returncode}{suffix}"
            )

        try:
            size = output.stat().st_size if output.is_file() else 0
        except OSError:  # pragma: no cover
            size = 0
        if size <= 0:
            return OcrResult(
                ok=False, error="OCR 结束但没生成字幕文件（视频里可能没有字幕）"
            )

        segments = _count_segments(output)
        if on_progress is not None:
            try:
                on_progress(100.0, "完成")
            except Exception:  # noqa: BLE001
                _LOGGER.debug("完成进度回调抛异常（已忽略）", exc_info=True)
        return OcrResult(ok=True, srt_path=str(output), segments=segments)

    @staticmethod
    def _discard_partial(output: Path, pre_mtime: int | None) -> None:
        """删掉半成品 SRT 与 ``.part``（只删本次动过的，别误删用户旧文件）。"""
        try:
            if output.exists():
                changed = pre_mtime is None or output.stat().st_mtime_ns != pre_mtime
                if changed:
                    output.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - 被占用等
            _LOGGER.debug("删除半成品字幕失败：%s", output, exc_info=True)
        for leftover in (output.with_suffix(output.suffix + ".part"), output.with_suffix(".part")):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                _LOGGER.debug("删除临时文件失败：%s", leftover, exc_info=True)


__all__ = [
    "ENV_VIDEOCR",
    "EXE_NAME",
    "SETTINGS_KEY_VIDEOCR_DIR",
    "HardSubtitleService",
    "OcrEnvironment",
    "OcrResult",
    "find_videocr_exe",
    "probe_environment",
]
