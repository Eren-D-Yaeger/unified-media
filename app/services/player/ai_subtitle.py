"""AI 字幕服务（纯 Python，零 Qt 依赖）。

职责：把"生成字幕 / 翻译字幕"变成可测试的服务接口，**不假装成功**。

结构：
- :class:`AsrBackend` 协议 —— 任何后端只要实现 ``probe()`` 与 ``generate()``；
- :class:`SubprocessAsrBackend` —— 照抄旧项目思路：**独立子进程 + 逐行 JSON**，
  解释器从 ``UNIFIEDMEDIA_AI_PYTHON`` 或 ``.venv_ai\\Scripts\\python.exe`` 解析，
  模型目录默认 ``<工程>/models/<size>``；
- :class:`AsrEnvironment` —— 前置条件探测结果（解释器/依赖/模型），
  任一缺失就返回可读原因，UI 据此显示 **BLOCKED** 而不是转圈。

真实转写由 ``app/services/player/ai_worker.py`` 在 AI 运行时里执行；
本进程永远不 import faster_whisper。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

ENV_AI_PYTHON: str = "UNIFIEDMEDIA_AI_PYTHON"
#: 传给 AI 子进程的模型目录（**显式传递，不让子进程自己猜**）。
#: 同时兼容旧项目的 ``LSP_AI_MODELS_DIR`` 命名。
ENV_AI_MODELS_DIR: str = "UNIFIEDMEDIA_AI_MODELS_DIR"
ENV_LEGACY_MODELS_DIR: str = "LSP_AI_MODELS_DIR"
DEFAULT_MODEL_SIZE: str = "small"
MODEL_SIZES: tuple[str, ...] = ("tiny", "base", "small", "medium")

ProgressCallback = Callable[[float, str], None]

#: 在 AI 运行时里跑的"翻译探测"脚本（独立进程，主进程不需要 ctranslate2）。
#:
#: 为什么必须独立进程：打包版主进程（``_internal``）**没有** ctranslate2，
#: 在原地 import 只能得到 ``ModuleNotFoundError``——那不是"翻译不可用"，
#: 而是"问错了进程"。真实能力必须在真正的 AI 运行时里问。
TRANSLATE_PROBE_SCRIPT: str = r"""
import json, sys
from pathlib import Path
out = {
    "ok": False,
    "python": sys.executable,
    "ctranslate2": "",
    "sentencepiece": "",
    "models_root": "",
    "pair_dir": "",
    "availability": {},
    "sample_in": "",
    "sample_out": "",
    "error": "",
    "traceback": "",
}
models = sys.argv[1] if len(sys.argv) > 1 else ""
sample = sys.argv[2] if len(sys.argv) > 2 else ""
try:
    import ctranslate2, sentencepiece
    out["ctranslate2"] = str(getattr(ctranslate2, "__version__", "?"))
    out["sentencepiece"] = str(getattr(sentencepiece, "__version__", "?"))
except Exception as exc:
    out["error"] = "缺少依赖：%s: %s" % (type(exc).__name__, exc)
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    raise SystemExit(0)
try:
    from app.services.player.translate_backend import ArgosBackend, argos_pair_dir
    root = Path(models) / "translate" if models else None
    out["models_root"] = str(root) if root else ""
    out["pair_dir"] = str(argos_pair_dir(root, "zh", "en")) if root else ""
    backend = ArgosBackend(root)
    availability = backend.probe()
    out["availability"] = availability.describe()
    if availability.available and sample:
        translated = backend.translate([sample], src="zh", dst="en")
        out["sample_in"] = sample
        out["sample_out"] = (translated[0] if translated else "") or ""
        out["ok"] = bool(out["sample_out"].strip()) and out["sample_out"].strip() != sample.strip()
except Exception as exc:
    import traceback
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
    out["traceback"] = traceback.format_exc(limit=6)
sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
sys.stdout.flush()
""".strip()


def project_root() -> Path:
    """AI 子进程的 ``PYTHONPATH`` 根目录（冻结态 = ``_internal``）。

    打包时 ``app`` 包的 Python 源码会随包复制进 ``_internal\\app``，
    因此外部 AI 解释器能 ``-m app.services.player.ai_worker``。
    """
    from app.bootstrap.paths import worker_root  # noqa: PLC0415

    return worker_root()


@dataclass(frozen=True)
class AsrEnvironment:
    """AI 字幕前置条件探测结果。"""

    python: Path | None = None
    models_dir: Path | None = None
    available_sizes: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        return not self.problems

    def reason(self) -> str:
        """人话说明"为什么不能用"（UI 直接展示）。"""
        if self.available:
            return "AI 字幕可用"
        return "AI 字幕不可用：" + "；".join(self.problems)

    def describe(self) -> dict[str, Any]:
        return {
            "python": str(self.python) if self.python else "",
            "models_dir": str(self.models_dir) if self.models_dir else "",
            "sizes": list(self.available_sizes),
            "problems": list(self.problems),
            "available": self.available,
        }


def find_ai_python(root: Path | None = None) -> Path | None:
    """解析 AI 解释器。

    ``root`` 显式给出时只在该 root 下找（测试/子进程注入语义）；
    为 ``None`` 时走 :func:`app.bootstrap.paths.ai_python` 的统一多级解析
    （环境变量 → exe 同级 ``.venv_ai`` → exe 上级 ``.venv_ai`` →
    ``%LOCALAPPDATA%\\UnifiedMedia\\ai_runtime`` → 源码态 ``.venv_ai``）。

    **绝不回落到当前进程**：冻结态的 ``sys.executable`` 是 UnifiedMedia.exe，
    拿它当解释器会启动第二个 GUI 进程（打包版验收暴露的真实缺陷）。
    """
    if root is not None:
        base = Path(root)
        for candidate in (
            base / ".venv_ai" / "Scripts" / "python.exe",
            base / ".venv_ai" / "bin" / "python",
        ):
            if candidate.is_file():
                return candidate
        override = os.environ.get(ENV_AI_PYTHON)
        if override and Path(override).is_file():
            return Path(override)
        return None

    from app.bootstrap.paths import ai_python as _ai_python  # noqa: PLC0415

    resolved = _ai_python()
    return resolved.path


def find_models_dir(root: Path | None = None) -> Path | None:
    """模型根目录（含 tiny/base/small 子目录）。

    ``root`` 显式给出时只在 ``root/models``、``root/ai_runtime/models`` 下找；
    为 ``None`` 时走 :func:`app.bootstrap.paths.models_dir` 的统一多级解析
    （打包态可命中 exe 同级的 ``models``）。
    """
    if root is not None:
        base = Path(root)
        for candidate in (base / "models", base / "ai_runtime" / "models"):
            if candidate.is_dir():
                return candidate
        return None

    from app.bootstrap.paths import models_dir as _models_dir  # noqa: PLC0415

    resolved = _models_dir()
    return resolved.path


def available_model_sizes(models_dir: Path | None) -> tuple[str, ...]:
    if models_dir is None or not models_dir.is_dir():
        return ()
    sizes: list[str] = []
    for child in sorted(models_dir.iterdir()):
        if child.is_dir() and (child / "model.bin").is_file():
            sizes.append(child.name)
    return tuple(sizes)


def probe_environment(root: Path | None = None, *, python_probe: bool = True) -> AsrEnvironment:
    """探测 AI 字幕前置条件（解释器 / faster_whisper / ctranslate2 / PyAV / 模型）。

    Args:
        python_probe: 是否真的启动一次子进程 import 依赖（慢约 1-3 s）。
            ``False`` 时只检查解释器与模型文件是否存在。
    """
    problems: list[str] = []
    python = find_ai_python(root)
    if python is None:
        problems.append("找不到 AI 解释器（设置 UNIFIEDMEDIA_AI_PYTHON 或创建 .venv_ai）")

    models_dir = find_models_dir(root)
    sizes = available_model_sizes(models_dir)
    if models_dir is None:
        problems.append("找不到模型目录（默认 <工程>/models）")
    elif not sizes:
        problems.append(f"模型目录里没有可用模型：{models_dir}")

    if python is not None and python_probe:
        probe = subprocess.run(
            [
                str(python),
                "-c",
                "import faster_whisper, ctranslate2, av, numpy;"
                "print('ok', faster_whisper.__version__, ctranslate2.__version__)",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if probe.returncode != 0:
            tail = (probe.stderr or probe.stdout or "").strip().splitlines()
            problems.append("AI 解释器缺少依赖（faster_whisper/ctranslate2/av/numpy）"
                            + (f"：{tail[-1]}" if tail else ""))

    return AsrEnvironment(
        python=python,
        models_dir=models_dir,
        available_sizes=sizes,
        problems=tuple(problems),
    )


# ---------------------------------------------------------------------------
# 离线翻译探测（必须在 **AI 运行时** 里做，主进程没有 ctranslate2）
# ---------------------------------------------------------------------------
#: 探测用的固定中文样例（翻译结果必须真的变了才算可用）
TRANSLATE_PROBE_SAMPLE: str = "你好，世界。今天天气很好。"


def probe_translate_runtime(
    python: Path | None = None,
    models_dir: Path | None = None,
    *,
    sample: str = TRANSLATE_PROBE_SAMPLE,
    timeout: float = 300.0,
    worker_root: Path | None = None,
) -> dict[str, Any]:
    """在 AI 运行时里真实探测「argos 语言包 + ctranslate2」并用样例翻译一次。

    返回字典（**永不抛异常**，失败原因写在 ``error`` 里）：

    ``{ok, python, ctranslate2, sentencepiece, models_root, pair_dir,
    availability, sample_in, sample_out, error, traceback, returncode, stderr_tail}``

    为什么不是"import 一下就算通过"：``ctranslate2`` 能 import 但语言包缺文件、
    或模型加载失败，仍然翻不出东西。这里要求**样例译文非空且与原文不同**。
    """
    from app.bootstrap.paths import models_dir as _models_dir  # noqa: PLC0415

    resolved_models = models_dir if models_dir is not None else _models_dir().path
    payload: dict[str, Any] = {
        "ok": False,
        "requested_python": str(python) if python else "",
        "python": "",
        "ctranslate2": "",
        "sentencepiece": "",
        "models_root": "",
        "pair_dir": "",
        "availability": {},
        "sample_in": "",
        "sample_out": "",
        "error": "",
        "traceback": "",
        "returncode": None,
        "stderr_tail": "",
    }
    if python is None:
        payload["error"] = "找不到 AI 解释器（.venv_ai / ai_runtime / UNIFIEDMEDIA_AI_PYTHON 均未命中）"
        return payload
    if resolved_models is None:
        payload["error"] = "找不到模型目录（models / UNIFIEDMEDIA_MODELS_DIR 均未命中）"
        return payload

    root = worker_root if worker_root is not None else project_root()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env[ENV_AI_MODELS_DIR] = str(Path(resolved_models).resolve())
    env[ENV_LEGACY_MODELS_DIR] = str(Path(resolved_models).resolve())
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    command = [
        str(python), "-c", TRANSLATE_PROBE_SCRIPT,
        str(Path(resolved_models).resolve()), sample,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        payload["error"] = f"无法启动 AI 解释器：{exc}"
        return payload
    except subprocess.TimeoutExpired:
        payload["error"] = f"翻译探测超时（{timeout:.0f}s）"
        return payload

    payload["returncode"] = completed.returncode
    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if stderr:
        payload["stderr_tail"] = "\n".join(stderr.splitlines()[-5:])
    parsed: dict[str, Any] = {}
    for line in reversed(stdout.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            candidate = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            parsed = candidate
            break
    if not parsed:
        payload["error"] = (
            f"AI 解释器没有返回探测结果（退出码 {completed.returncode}）"
            + (f"：{payload['stderr_tail'].splitlines()[-1]}" if payload["stderr_tail"] else "")
        )
        return payload

    for key in ("python", "ctranslate2", "sentencepiece", "models_root", "pair_dir"):
        payload[key] = str(parsed.get(key) or "")
    payload["availability"] = parsed.get("availability") or {}
    payload["sample_in"] = str(parsed.get("sample_in") or "")
    payload["sample_out"] = str(parsed.get("sample_out") or "")
    payload["traceback"] = str(parsed.get("traceback") or "")
    if parsed.get("error"):
        payload["error"] = str(parsed["error"])
        return payload
    if not parsed.get("ok"):
        reason = ""
        availability = payload["availability"]
        if isinstance(availability, dict):
            reason = str(availability.get("reason") or "")
        payload["error"] = reason or "语言包可用但没有产出译文"
        return payload

    payload["ok"] = True
    return payload


# ---------------------------------------------------------------------------
# 结果 / 进度
# ---------------------------------------------------------------------------
@dataclass
class AsrResult:
    """一次 ASR 的结果。"""

    ok: bool
    srt_path: str = ""
    segments: int = 0
    model: str = ""
    language: str = ""
    device: str = ""
    #: 翻译通路（UI 可显示）：``argos``=文本级神经翻译 / ``whisper``=语音级回退 /
    #: ``off``=已关闭 / ``none``=未请求翻译
    translation_backend: str = ""
    elapsed_sec: float = 0.0
    error: str = ""
    cancelled: bool = False
    raw_lines: list[str] = field(default_factory=list)


class AsrCancelled(RuntimeError):
    """用户取消。"""


class _StderrDrain:
    """后台排空子进程 stderr，只保留尾部若干行。

    为什么必须有它：``subprocess.Popen(stderr=PIPE)`` 但**没人读**时，
    子进程一旦往 stderr 写满管道缓冲（Windows 约 64 KB）就会阻塞在 write 上；
    父进程此时在等 stdout → 双方永久互锁，表现为"点了 AI 按钮永远没反应"。
    faster-whisper / CTranslate2 加载模型时正好大量输出 stderr。

    同时把尾部内容留作错误说明：过去 stderr 完全丢弃，失败时只能报"识别失败"。
    """

    def __init__(self, process: subprocess.Popen[str], sink: deque[str]) -> None:
        self._process = process
        self._sink = sink
        self._thread = threading.Thread(target=self._pump, name="asr-stderr", daemon=True)

    def _pump(self) -> None:
        stream = self._process.stderr
        if stream is None:
            return
        try:
            for raw in stream:
                text = raw.rstrip("\n")
                if text:
                    self._sink.append(text)
        except Exception:  # noqa: BLE001 - 管道关闭属正常终止
            pass

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)


# ---------------------------------------------------------------------------
# 后端协议
# ---------------------------------------------------------------------------
class AsrBackend(Protocol):
    """ASR 后端契约（子进程实现 / 未来可换成本地库实现）。"""

    def probe(self) -> AsrEnvironment: ...

    def generate(
        self,
        input_path: str | Path,
        output_srt: str | Path,
        *,
        model_size: str = DEFAULT_MODEL_SIZE,
        language: str = "zh",
        task: str = "transcribe",
        progress: ProgressCallback | None = None,
    ) -> AsrResult: ...


class SubprocessAsrBackend:
    """在独立 AI 解释器里跑 ``ai_worker`` 的后端。"""

    def __init__(
        self,
        root: Path | None = None,
        *,
        python: Path | None = None,
        models_dir: Path | None = None,
        timeout: float = 3600.0,
    ) -> None:
        self._root = Path(root) if root is not None else None
        #: 子进程的 PYTHONPATH 根（冻结态 = _internal）；与"探测根"分开：
        #: 未显式给 root 时，探测走 bootstrap.paths 的统一多级解析。
        self._worker_root = Path(root) if root is not None else project_root()
        self._python = python
        self._models_dir = models_dir
        self._timeout = timeout
        self._process: subprocess.Popen[str] | None = None
        self._logger = logging.getLogger("unifiedmedia.player.ai")

    # ---- 前置条件 -------------------------------------------------------
    def probe(self) -> AsrEnvironment:
        return probe_environment(self._root, python_probe=True)

    def probe_fast(self) -> AsrEnvironment:
        return probe_environment(self._root, python_probe=False)

    # ---- 命令拼装 -------------------------------------------------------
    def _build_command(
        self,
        *,
        python: Path,
        models_dir: Path,
        translate_dir: Path,
        input_path: Path,
        output_srt: Path,
        model_size: str,
        language: str,
        task: str,
    ) -> list[str]:
        """拼子进程命令。单独成方法是为了让管道健壮性测试能替换成假 worker。

        测试要验的是 **stdout/stderr 管道语义与超时**，与参数拼装无关；
        若没有这个接缝，测试只能反射式地改字符串，脆弱且看不出意图。
        """
        command = [
            str(python), "-m", "app.services.player.ai_worker",
            "--input", str(input_path.resolve()),
            "--output", str(output_srt.resolve()),
            "--models-dir", str(models_dir.resolve()),
            "--model-size", model_size,
            "--language", language,
            "--task", task,
        ]
        if translate_dir.is_dir():
            command += ["--translate-models-dir", str(translate_dir.resolve())]
        return command

    # ---- 执行 -----------------------------------------------------------
    def generate(
        self,
        input_path: str | Path,
        output_srt: str | Path,
        *,
        model_size: str = DEFAULT_MODEL_SIZE,
        language: str = "zh",
        task: str = "transcribe",
        progress: ProgressCallback | None = None,
    ) -> AsrResult:
        env = self.probe_fast()
        if not env.available:
            return AsrResult(ok=False, error=env.reason())
        if model_size not in env.available_sizes:
            return AsrResult(
                ok=False,
                error=f"本地没有模型 {model_size}（可用：{', '.join(env.available_sizes) or '无'}）",
            )

        python = self._python or env.python
        models_dir = self._models_dir or env.models_dir
        assert python is not None and models_dir is not None  # probe 已保证

        # 翻译语言包根目录：<models>/translate（有就显式传给子进程）
        translate_dir = Path(models_dir) / "translate"
        command = self._build_command(
            python=Path(python),
            models_dir=Path(models_dir),
            translate_dir=translate_dir,
            input_path=Path(input_path),
            output_srt=Path(output_srt),
            model_size=model_size,
            language=language,
            task=task,
        )

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        child_env = dict(os.environ)
        root_str = str(self._worker_root)
        child_env["PYTHONPATH"] = root_str + (os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else "")
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        child_env["HF_HUB_DISABLE_TELEMETRY"] = "1"
        # 不往安装目录写 __pycache__：随包源码在 _internal\app 下，写 .pyc 会污染
        # 交付物（Program Files 只读时也会静默失败）。子进程每次重新编译，代价可忽略。
        child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        # ★ 解析结果显式传给子进程：子进程**不许**自己猜路径
        resolved_models = str(Path(models_dir).resolve())
        child_env[ENV_AI_MODELS_DIR] = resolved_models
        child_env[ENV_LEGACY_MODELS_DIR] = resolved_models
        child_env[ENV_AI_PYTHON] = str(python)
        if translate_dir.is_dir():
            child_env["UNIFIEDMEDIA_AI_TRANSLATE_DIR"] = str(translate_dir.resolve())

        self._logger.info("启动 ASR 子进程：%s", " ".join(command[1:]))
        started = _now()
        try:
            self._process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_env,
                creationflags=creationflags,
            )
        except OSError as exc:
            return AsrResult(ok=False, error=f"无法启动 AI 解释器：{exc}")

        lines: list[str] = []
        result = AsrResult(ok=False)
        stderr_tail: deque[str] = deque(maxlen=200)
        drain = _StderrDrain(self._process, stderr_tail)
        drain.start()
        try:
            assert self._process.stdout is not None
            for line in self._iter_stdout(self._process):
                lines.append(line)
                event = _parse_line(line)
                if event is None:
                    continue
                kind = event.get("type")
                if kind == "progress" and progress is not None:
                    try:
                        progress(float(event.get("percent", 0.0)), str(event.get("message", "")))
                    except Exception:  # noqa: BLE001 - 进度回调异常不影响识别
                        self._logger.debug("进度回调失败", exc_info=True)
                elif kind == "info" and progress is not None:
                    # ★ 阶段提示（"加载模型 small"/"识别中"/"翻译后端:argos"）过去被丢弃，
                    #   导致用户卡住时看不到任何进展。这里透出到 UI 状态栏。
                    text = str(event.get("message", "") or "")
                    if text:
                        try:
                            progress(float(event.get("percent", -1.0)), text)
                        except Exception:  # noqa: BLE001
                            self._logger.debug("阶段回调失败", exc_info=True)
                elif kind == "error":
                    result = AsrResult(ok=False, error=str(event.get("message", "未知错误")), raw_lines=lines)
                elif kind == "done":
                    result = AsrResult(
                        ok=True,
                        srt_path=str(event.get("srt", "")),
                        segments=int(event.get("segments", 0) or 0),
                        model=str(event.get("model", model_size)),
                        language=str(event.get("language", language)),
                        device=str(event.get("device", "")),
                        translation_backend=str(event.get("translation_backend", "")),
                        elapsed_sec=float(event.get("elapsed_sec", 0.0) or 0.0),
                        raw_lines=lines,
                    )
        except AsrCancelled:
            self.cancel()
            drain.stop()
            return AsrResult(ok=False, error="已取消", cancelled=True, raw_lines=lines)
        finally:
            drain.stop()
            returncode = self._process.wait() if self._process.poll() is None else self._process.returncode
            self._process = None

        if result.ok:
            return result
        # ★ stderr 过去完全被丢弃（只接 PIPE 不读 → 写满即互锁）。现在既排空又用于报错。
        tail_text = " | ".join(list(stderr_tail)[-3:]).strip()
        if returncode not in (0, None) and not result.error:
            result = AsrResult(
                ok=False,
                error=f"识别失败（退出码 {returncode}）" + (f"：{tail_text}" if tail_text else ""),
                raw_lines=lines,
            )
        elif not result.error:
            result = AsrResult(
                ok=False,
                error="识别失败" + (f"：{tail_text}" if tail_text else "（无输出）"),
                raw_lines=lines,
            )
        return AsrResult(
            ok=False,
            error=result.error if not tail_text else f"{result.error}｜stderr: {tail_text}",
            raw_lines=lines,
        )

    def _iter_stdout(self, process: subprocess.Popen[str]) -> Iterator[str]:
        """逐行读取 stdout；**墙钟**超时即取消。

        ★ 旧实现用 ``for line in process.stdout`` 并在每行后检查 deadline：
        子进程一旦安静（加载模型可能几十秒不输出），循环永久阻塞，deadline 永不触发，
        线程不结束 → UI 的 ``completed`` 永远不发 → 按钮永久禁用（用户看到"点了没反应"）。
        现在改用读线程 + ``queue.get(timeout=剩余时间)``，超时与"没有输出"无关。
        """
        assert process.stdout is not None
        deadline = _now() + self._timeout
        pipe: queue.Queue[str | None] = queue.Queue()

        def _pump() -> None:
            try:
                for raw in process.stdout:  # type: ignore[union-attr]
                    pipe.put(raw.rstrip("\n"))
            except Exception:  # noqa: BLE001 - 管道关闭属正常终止
                self._logger.debug("读取 stdout 结束", exc_info=True)
            finally:
                pipe.put(None)

        reader = threading.Thread(target=_pump, name="asr-stdout", daemon=True)
        reader.start()
        while True:
            remaining = deadline - _now()
            if remaining <= 0:
                raise AsrCancelled("超时")
            try:
                item = pipe.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if item is None:
                return
            yield item

    # ---- 取消 -----------------------------------------------------------
    def cancel(self) -> None:
        """终止子进程（连同其子进程）。"""
        process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                process.kill()
            except Exception:  # noqa: BLE001
                self._logger.debug("终止 ASR 子进程失败", exc_info=True)


def _now() -> float:
    import time

    return time.monotonic()


def _parse_line(line: str) -> dict[str, Any] | None:
    text = line.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def subtitle_output_path(video_path: str | Path, *, language: str = "zh", kind: str = "ai") -> Path:
    """生成字幕落盘路径：``<video>.ai.<lang>.srt``（沿用旧项目命名规范）。"""
    video = Path(video_path)
    return video.with_name(f"{video.stem}.{kind}.{language}.srt")
