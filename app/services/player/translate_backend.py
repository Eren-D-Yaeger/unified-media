"""字幕翻译后端（本机离线，纯 CTranslate2 + SentencePiece，**不需要 torch**）。

## 为什么不用 ``pip install argostranslate``

实测（2026-11-05，本机）：``argostranslate`` 的 pip 包会连带拉入
``stanza → torch`` 与 ``spacy → thinc/pydantic`` 一整条链（实测解析出
``srsly/weasel/confection/catalogue/wasabi/typer/pydantic`` 等 20+ 包，
含 torch 与 CUDA 组件，下载量 GB 级），而**语言包本身**（``*.argosmodel``）
只是一个纯 CTranslate2 模型：

```
translate-zh_en-1_9/
├── metadata.json          # from_code/to_code/package_version
├── sentencepiece.model    # 804 KB，分词
├── model/                 # CTranslate2：model.bin + config.json + shared_vocabulary.json
└── stanza/                # 1.2 MB，仅用于句子切分（.pt = torch），**本项目不需要**
```

因此本模块**直接加载 Argos 语言包**（与 argostranslate 用的是同一批权重、
同样的翻译质量），只依赖 ``ctranslate2`` + ``sentencepiece``——二者
``.venv_ai`` 里已有/可轻量安装。句子切分由本模块自己的 :func:`split_text`
完成，故 ``stanza/`` 目录可以整块删除。

## 后端选择

:func:`resolve_backend` 按「配置优先级 → 可用性探测 → 回退」挑选：

* ``argos``  —— 神经网络翻译（推荐，质量最好）；
* ``whisper`` —— Whisper 自带的语音级 ``task="translate"``（回退档，
  只能在**有音频**时用，且实测质量弱：中文第 1 句即误译、
  ``avg_logprob`` 从 -0.13 掉到 -0.61）。

优先级来源：显式参数 > 环境变量 ``UNIFIEDMEDIA_TRANSLATE_BACKEND`` > ``auto``。
``auto`` = 依次探测 ``argos`` → ``whisper``，取第一个可用的。

## 本模块在哪个解释器里跑

``ai_worker.py`` 在 ``.venv_ai`` 里 import 它（有 ctranslate2）；
主程序（``.venv``）也会 import 它**做探测**，因此本模块**模块级只 import
标准库**，``ctranslate2`` / ``sentencepiece`` 一律在方法内惰性导入。
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence, runtime_checkable

ENV_TRANSLATE_BACKEND: str = "UNIFIEDMEDIA_TRANSLATE_BACKEND"
#: 传给翻译子进程的环境变量名（与 ai_worker 那套保持一致：两个都设，便于任一实现读取）
ENV_AI_MODELS_DIR: str = "UNIFIEDMEDIA_AI_MODELS_DIR"
ENV_AI_MODELS_DIR_LEGACY: str = "LSP_AI_MODELS_DIR"
ENV_AI_PYTHON: str = "UNIFIEDMEDIA_AI_PYTHON"
BACKEND_ARGOS: str = "argos"
#: 打包态默认：把翻译这一格交给 AI 运行时子进程（主进程没有 ctranslate2）
BACKEND_ARGOS_SUBPROCESS: str = "argos-subprocess"
#: 本地 opus-mt（Marian / CTranslate2，双 SentencePiece 词表）
BACKEND_OPUS: str = "opus"
#: 本地 opus-mt 的子进程执行方式（主进程没有 ctranslate2，打包态默认走这条）
BACKEND_OPUS_SUBPROCESS: str = "opus-subprocess"
BACKEND_WHISPER: str = "whisper"
BACKEND_OFF: str = "off"
#: 在线 API（OpenAI 兼容 /v1/chat/completions）
BACKEND_API: str = "api"
#: 同一实现的别名，便于配置里区分服务商
BACKEND_API_OPENAI: str = "api-openai"
#: 在线 API 的两种写法（同一实现，``api-openai`` 只是个更直白的别名）
API_BACKEND_NAMES: tuple[str, ...] = (BACKEND_API, BACKEND_API_OPENAI)
#: ``auto`` 的探测顺序（越靠前越优先）。
#:
#: ★ 关键设计：**auto 永远先本地，且默认行为不变**——依次试
#:   ``argos``（进程内）→ ``argos-subprocess`` → ``whisper``。
#:   ``opus`` 与在线 API **都不进这条链**，必须由用户显式选择：
#:   * ``opus``：本地模型质量更好但更大，安装与否由用户决定（不私自改默认）；
#:   * 在线 API：**默认不外发字幕内容**；仅当设置 ``api_in_auto=True``
#:     （默认 False）时，才在本地全都不可用后作为兜底尝试（在 whisper 之前）。
AUTO_ORDER: tuple[str, ...] = (BACKEND_ARGOS, BACKEND_WHISPER)
#: 允许显式指定的后端名（``auto`` 之外的合法取值）
EXPLICIT_BACKENDS: tuple[str, ...] = (
    BACKEND_ARGOS,
    BACKEND_ARGOS_SUBPROCESS,
    BACKEND_OPUS,
    BACKEND_OPUS_SUBPROCESS,
    BACKEND_WHISPER,
    BACKEND_OFF,
    *API_BACKEND_NAMES,
)

#: 单条待翻译文本的上限（字符）。超过就按句切开分段翻译再拼回，
#: 避免长句超出模型训练分布导致质量骤降或漏译。
DEFAULT_MAX_CHARS: int = 400

#: Whisper / ISO 语言码 → Argos 包目录用的语言码（实测 Argos 索引里
#: 中文是 ``zh``、英文是 ``en``，与 Whisper 一致；这里保留映射表以便扩展）。
ARGOS_LANG_CODES: dict[str, str] = {
    "zh": "zh",
    "zh-cn": "zh",
    "zh-hans": "zh",
    "zh-tw": "zt",  # Argos 用 zt 表示繁体中文
    "en": "en",
    "ja": "ja",
    "ko": "ko",
    "fr": "fr",
    "de": "de",
    "es": "es",
    "ru": "ru",
}

#: SentencePiece 用 ``▁``（U+2581）表示词边界，解码时必须还原成空格。
_SP_SPACE: str = "\u2581"

_LOGGER = logging.getLogger("unifiedmedia.player.translate")


# ---------------------------------------------------------------------------
# 探测 / 选择结果
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TranslateAvailability:
    """某个翻译后端「能不能用」的探测结果（可读原因，不假装成功）。"""

    backend: str
    available: bool
    reason: str = ""
    model_dir: Path | None = None

    def describe(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "available": self.available,
            "reason": self.reason,
            "model_dir": str(self.model_dir) if self.model_dir else "",
        }


@dataclass(frozen=True)
class BackendSelection:
    """一次后端选择的结果，**保留整条回退链**便于排查。"""

    backend: str
    availability: TranslateAvailability
    requested: str = "auto"
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_machine_translation(self) -> bool:
        """True = 文本级神经翻译；False = 只能走 Whisper 语音级翻译。"""
        return self.backend != BACKEND_WHISPER and self.backend != BACKEND_OFF

    def describe(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "requested": self.requested,
            "available": self.availability.available,
            "reason": self.availability.reason,
            "notes": list(self.notes),
        }


class TranslateUnavailable(RuntimeError):
    """后端不可用（缺模型/缺依赖/不支持该语言对）——调用方应回退。"""


# ---------------------------------------------------------------------------
# 后端协议
# ---------------------------------------------------------------------------
@runtime_checkable
class TranslateBackend(Protocol):
    """文本翻译后端契约。

    实现者必须保证：**返回列表长度与入参一致**，且 ``translate([]) == []``。
    单条失败不得让整批失败（由实现者隔离）。
    """

    name: str

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability: ...

    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]: ...


# ---------------------------------------------------------------------------
# 长文本切分
# ---------------------------------------------------------------------------
#: 切句用的终止符（中英文）。切完仍超长则退化为按长度硬切。
_SENTENCE_ENDS: tuple[str, ...] = ("。", "！", "？", "；", "\n", ". ", "! ", "? ", "; ")


def split_text(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> list[str]:
    """把一段长文本切成不超过 ``max_chars`` 的片段（尽量在句末切）。

    行为保证：

    * ``max_chars <= 0`` 或文本本身不超长 → 原样返回 ``[text]``；
    * 空白文本 → ``[]``；
    * 拼接结果覆盖原文（不丢字），只是可能去掉切点处的空白。
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    if max_chars <= 0 or len(stripped) <= max_chars:
        return [stripped]

    # 先按句末符号切成句子（保留符号）
    sentences: list[str] = []
    start = 0
    index = 0
    length = len(stripped)
    while index < length:
        for end in _SENTENCE_ENDS:
            if stripped.startswith(end, index):
                cut = index + len(end)
                sentences.append(stripped[start:cut])
                start = cut
                index = cut
                break
        else:
            index += 1
    if start < length:
        sentences.append(stripped[start:])

    # 句子装箱；单句仍超长则硬切
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(sentence), max_chars):
                piece = sentence[start : start + max_chars]
                if len(piece) == max_chars:
                    chunks.append(piece)
                else:
                    current = piece
            continue
        if len(current) + len(sentence) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current += sentence
    if current:
        chunks.append(current)
    return [chunk for chunk in (c.strip() for c in chunks) if chunk]


# ---------------------------------------------------------------------------
# Argos（子进程版：主进程无 ctranslate2 时使用）
# ---------------------------------------------------------------------------
#: 子进程可执行的翻译协议版本（与 ``translate_worker.py`` 对应）
TRANSLATE_WORKER_MODULE: str = "app.services.player.translate_worker"
DEFAULT_TRANSLATE_TIMEOUT_S: float = 180.0

#: Argos 语言包必需文件（单 SentencePiece 词表 + ``model/`` 子目录）
ARGOS_REQUIRED_FILES: tuple[str, ...] = ("model/model.bin", "sentencepiece.model")
#: opus-mt（Marian / CTranslate2）必需文件：**扁平布局 + 双 SentencePiece 词表**。
#: 这是与 Argos 最大的结构差异：opus 用 ``source.spm`` 编码输入、``target.spm``
#: 解码输出，没有 ``sentencepiece.model``，也没有 ``model/`` 子目录。
OPUS_REQUIRED_FILES: tuple[str, ...] = (
    "model.bin",
    "shared_vocabulary.json",
    "source.spm",
    "target.spm",
    "config.json",
)


def opus_pair_dir(models_root: Path, src: str, dst: str) -> Path:
    """opus-mt 语言对目录：``models/translate/opus_en_zh``（与 Argos 的 ``en_zh`` 并存）。"""
    return models_root / f"opus_{argos_lang_code(src)}_{argos_lang_code(dst)}"


def pair_dir_for(engine: str, models_root: Path, src: str, dst: str) -> Path:
    """按引擎类型给出语言对目录。"""
    if engine == BACKEND_OPUS:
        return opus_pair_dir(models_root, src, dst)
    return argos_pair_dir(models_root, src, dst)


def installed_opus_pairs(models_root: Path | None = None) -> tuple[str, ...]:
    """列出已安装的 **opus** 语言对目录名（``opus_en_zh`` 形式）。

    为什么要单独列：``list_available_pairs()`` 只认 Argos 的 ``zh_en`` 布局，
    拿它给 opus 报错会**列出错误的清单**（用户明明装了 opus 包却被说成"没装"）。
    这里只认 ``opus_`` 前缀 + 五个必需文件齐全的目录，避免把半截目录算成可用。
    """
    root = models_root or find_translate_models_dir()
    if root is None or not Path(root).is_dir():
        return ()
    pairs: list[str] = []
    for child in sorted(Path(root).iterdir()):
        if not child.is_dir() or not child.name.startswith("opus_"):
            continue
        if all((child / name).is_file() for name in OPUS_REQUIRED_FILES):
            pairs.append(child.name)
    return tuple(pairs)


def _opus_installed_hint(models_root: Path | None) -> str:
    """opus 缺模型时的可读补白：已装清单 + 该放哪儿 + 需要哪些文件。"""
    required = " / ".join(OPUS_REQUIRED_FILES)
    installed = installed_opus_pairs(models_root)
    if installed:
        return (
            "本机已安装的 opus 模型：" + "、".join(installed) + "。"
            f"缺的方向请把 opus-mt（CT2）模型放到 models/translate/opus_<源>_<目标>，"
            f"目录里需要：{required}。"
        )
    return (
        "本机还没有安装任何 opus 模型。"
        f"请把 opus-mt（CT2）模型放到 models/translate/opus_<源>_<目标>，"
        f"目录里需要：{required}。"
    )


class SubprocessTranslationBackend:
    """把 Argos 翻译交给 **AI 运行时子进程**执行的后端。

    为什么存在：打包版主进程不含 ctranslate2 / sentencepiece，
    ``ArgosBackend.translate()`` 在冻结态必然抛 ``TranslateUnavailable``
    （打包版验收暴露的架构层缺陷）。这里沿用「子进程 + JSON Lines」模式解决，
    **流水线（窗口/术语/校验/重试/退化/to_cue）完全不动**，只换执行位置。

    契约与 :class:`ArgosBackend` 相同：返回列表长度与入参一致、``translate([]) == []``、
    单条失败保留原文。
    """

    name: str = BACKEND_ARGOS_SUBPROCESS

    def __init__(
        self,
        models_root: Path | None = None,
        *,
        ai_python: Path | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 4,
        timeout_s: float = DEFAULT_TRANSLATE_TIMEOUT_S,
        worker_root: Path | None = None,
        engine: str = BACKEND_ARGOS,
    ) -> None:
        self._models_root = models_root
        self._ai_python = ai_python
        self._device = device
        self._compute_type = compute_type
        self._beam_size = beam_size
        self._timeout_s = float(timeout_s)
        self._worker_root = Path(worker_root) if worker_root is not None else None
        #: ``argos``（单 sentencepiece.model）或 ``opus``（双 source.spm + target.spm）；
        #: 决定模型目录名、必需文件清单，以及传给 worker 的 ``--engine``。
        self._engine = engine
        self.last_stats: dict[str, object] = {}
        #: 上一次 ``translate()`` 里**技术失败**的下标（0 基，相对那次入参）。
        #: 子进程的 done 事件按 index 回传，缺条 = 该条没译出来 → 可逐条判定；
        #: 整批失败（超时/退出码非 0/无 done 事件）走异常路径，不进这个集合。
        self.last_failed_indices: set[int] = set()

    # ---- 解析 -----------------------------------------------------------
    def models_root(self) -> Path | None:
        return self._models_root or find_translate_models_dir()

    def ai_python(self) -> Path | None:
        if self._ai_python is not None:
            return self._ai_python
        from app.services.player.ai_subtitle import find_ai_python  # noqa: PLC0415

        return find_ai_python()

    def required_files(self) -> tuple[str, ...]:
        """该引擎的模型必需文件（相对语言对目录）。"""
        return OPUS_REQUIRED_FILES if self._engine == BACKEND_OPUS else ARGOS_REQUIRED_FILES

    def model_dir(self, src: str = "zh", dst: str = "en") -> Path | None:
        root = self.models_root()
        if root is None:
            return None
        return pair_dir_for(self._engine, root, src, dst)

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        directory = self.model_dir(src, dst)
        if directory is None:
            return TranslateAvailability(
                self.name,
                False,
                "找不到翻译模型目录（应为 <exe目录>/models/translate，"
                "或 UNIFIEDMEDIA_MODELS_DIR 指向的 models/translate）",
            )
        if not directory.is_dir():
            # opus 与 argos 的布局/清单完全不同，报错必须分开：
            # 拿 Argos 的 zh_en 清单去解释 opus 会**列出错误的清单**（实测误导）。
            if self._engine == BACKEND_OPUS:
                return TranslateAvailability(
                    self.name,
                    False,
                    f"没有 opus {argos_lang_code(src)}→{argos_lang_code(dst)} 模型：{directory}。"
                    + _opus_installed_hint(self.models_root()),
                    directory,
                )
            return TranslateAvailability(
                self.name, False,
                f"没有 {self._engine} {argos_lang_code(src)}→{argos_lang_code(dst)} 模型：{directory}",
                directory,
            )
        missing = [n for n in self.required_files() if not (directory / n).is_file()]
        if missing:
            extra = f"。{_opus_installed_hint(self.models_root())}" if self._engine == BACKEND_OPUS else ""
            return TranslateAvailability(
                self.name, False, f"模型不完整，缺少：{', '.join(missing)}{extra}", directory
            )
        python = self.ai_python()
        if python is None:
            return TranslateAvailability(
                self.name,
                False,
                "找不到 AI 解释器（含 ctranslate2/sentencepiece）：设置 "
                "UNIFIEDMEDIA_AI_PYTHON，或把 .venv_ai / ai_runtime 放到程序目录旁",
                directory,
            )
        return TranslateAvailability(
            self.name, True,
            f"子进程翻译可用（{self._engine}，AI 运行时：{python}）", directory,
        )

    def _worker_root_resolved(self) -> Path:
        if self._worker_root is not None:
            return self._worker_root
        from app.services.player.ai_subtitle import project_root  # noqa: PLC0415

        return project_root()

    # ---- 翻译 -----------------------------------------------------------
    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        items = [str(t or "") for t in texts]
        if not items:
            return []

        availability = self.probe(src, dst)
        if not availability.available:
            raise TranslateUnavailable(availability.reason or "子进程翻译不可用")

        python = self.ai_python()
        assert python is not None  # probe 已保证

        import json as _json
        import subprocess
        import tempfile

        cues = [{"index": index, "start_ms": 0, "end_ms": 0, "text": text}
                for index, text in enumerate(items)]
        request = {"cmd": "translate_cues", "src": src, "dst": dst, "cues": cues}

        models_root = self.models_root()
        command = [
            str(python), "-m", TRANSLATE_WORKER_MODULE,
            "--models-dir", str(models_root) if models_root else "",
            "--engine", self._engine,
            "--device", self._device,
            "--compute-type", self._compute_type,
            "--beam-size", str(self._beam_size),
        ]

        child_env = dict(os.environ)
        root_str = str(self._worker_root_resolved())
        child_env["PYTHONPATH"] = root_str + (
            os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else ""
        )
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        if models_root is not None:
            child_env[ENV_AI_MODELS_DIR] = str(models_root)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", prefix=".translate-req-", delete=False
        )
        try:
            with handle as stream:
                stream.write(_json.dumps(request, ensure_ascii=False))
            command += ["--request", handle.name]
            _LOGGER.info("启动翻译子进程：%s（%d 条）", python, len(items))
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_env,
                timeout=self._timeout_s,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise TranslateUnavailable(f"翻译子进程超时（{self._timeout_s:.0f}s）：{exc}") from exc
        except OSError as exc:
            raise TranslateUnavailable(f"无法启动翻译子进程：{exc}") from exc
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass

        if completed.returncode != 0:
            message = self._error_from_output(completed.stdout, completed.stderr)
            raise TranslateUnavailable(
                f"翻译子进程失败（退出码 {completed.returncode}）：{message}"
            )

        payload = self._last_event(completed.stdout, "done")
        if payload is None:
            message = self._error_from_output(completed.stdout, completed.stderr)
            raise TranslateUnavailable(f"翻译子进程没有返回 done 事件：{message}")

        stats = payload.get("stats")
        if isinstance(stats, dict):
            self.last_stats = dict(stats)
            _LOGGER.info("翻译子进程完成：%s", stats)

        by_index: dict[int, str] = {}
        for cue in payload.get("cues") or []:
            if not isinstance(cue, dict):
                continue
            try:
                index = int(cue.get("index"))
            except (TypeError, ValueError):
                continue
            by_index[index] = str(cue.get("text") or "")

        # 契约：条数必须一致；缺条用原文补齐（不丢时间轴、不臆造译文）
        result = [by_index.get(index, items[index]) for index in range(len(items))]
        # 缺条 = 该条没译出来（真技术失败），交给 FallbackBackend 决定是否降级补译。
        # 不按"译文 == 原文"判定：`2024 → 2024` 这类是正常译文。
        self.last_failed_indices = {
            index
            for index in range(len(items))
            if items[index].strip() and not str(by_index.get(index, "")).strip()
        }
        return [str(text or "") for text in result]

    # ---- 输出解析 -------------------------------------------------------
    @staticmethod
    def _iter_events(stdout: str) -> list[dict[str, object]]:
        events: list[dict[str, object]] = []
        for line in (stdout or "").splitlines():
            text = line.strip()
            if not text.startswith("{"):
                continue
            try:
                payload = _json_loads(text)
            except ValueError:
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events

    @classmethod
    def _last_event(cls, stdout: str, kind: str) -> dict[str, object] | None:
        for event in reversed(cls._iter_events(stdout)):
            if event.get("type") == kind:
                return event
        return None

    @classmethod
    def _error_from_output(cls, stdout: str, stderr: str) -> str:
        for event in cls._iter_events(stdout):
            if event.get("type") == "error":
                return str(event.get("message") or "未知错误")
        tail = (stderr or "").strip().splitlines()
        return tail[-1][:300] if tail else (stdout or "").strip()[:300] or "无输出"


def _json_loads(text: str):
    import json as _json

    return _json.loads(text)


def find_translate_models_dir(root: Path | None = None) -> Path | None:
    """翻译模型根目录（含 ``zh_en/`` 等语言对子目录）。

    ``root`` 显式给出时只按它解析（测试/子进程注入用）；为 ``None`` 时走
    :func:`app.bootstrap.paths.models_dir` 的统一多级解析——**打包态**它能找到
    exe 同级的 ``models\\translate``，这是"随包分发"的真实形态。
    """
    candidates: list[Path] = []
    if root is not None:
        base = Path(root)
        candidates.extend([base / "models" / "translate", base / "ai_runtime" / "translate"])
    else:
        from app.bootstrap.paths import models_dir as _models_dir  # noqa: PLC0415

        resolved = _models_dir()
        if resolved.path is not None:
            candidates.append(resolved.path / "translate")
        # 兜底：源码态/旧约定的相对位置（冻结态这里通常是 _internal，不会命中）
        legacy = Path(__file__).resolve().parents[3]
        candidates.extend([legacy / "models" / "translate", legacy / "ai_runtime" / "translate"])
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def argos_lang_code(code: str) -> str:
    """把 Whisper/ISO 语言码规范成 Argos 包名用的码（未知码原样小写返回）。"""
    normalized = (code or "").strip().lower().replace("_", "-")
    return ARGOS_LANG_CODES.get(normalized, normalized)


def argos_pair_dir(models_root: Path, src: str, dst: str) -> Path:
    """``models/translate/zh_en`` 这样的语言对目录。"""
    return models_root / f"{argos_lang_code(src)}_{argos_lang_code(dst)}"


class ArgosBackend:
    """直接加载 Argos 语言包（CTranslate2 + SentencePiece）的翻译后端。

    不做网络访问：模型必须事先落地到 ``models/translate/<src>_<dst>/``。
    """

    name: str = BACKEND_ARGOS

    def __init__(
        self,
        models_root: Path | None = None,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 4,
        max_chars: int = DEFAULT_MAX_CHARS,
    ) -> None:
        self._models_root = models_root
        self._device = device
        self._compute_type = compute_type
        self._beam_size = beam_size
        self._max_chars = max_chars
        #: (src, dst) -> (Translator, SentencePieceProcessor)
        self._loaded: dict[tuple[str, str], tuple[object, object]] = {}

    # ---- 路径 / 探测 ----------------------------------------------------
    def models_root(self) -> Path | None:
        return self._models_root or find_translate_models_dir()

    def model_dir(self, src: str = "zh", dst: str = "en") -> Path | None:
        root = self.models_root()
        return argos_pair_dir(root, src, dst) if root else None

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        directory = self.model_dir(src, dst)
        if directory is None:
            return TranslateAvailability(
                self.name,
                False,
                "找不到翻译模型目录（应为 <exe目录>/models/translate，"
                "或 UNIFIEDMEDIA_MODELS_DIR 指向的 models/translate）",
            )
        if not directory.is_dir():
            return TranslateAvailability(
                self.name,
                False,
                f"没有 {argos_lang_code(src)}→{argos_lang_code(dst)} 语言包：{directory}",
                directory,
            )
        missing = [
            name
            for name in ("model/model.bin", "sentencepiece.model")
            if not (directory / name).is_file()
        ]
        if missing:
            return TranslateAvailability(
                self.name, False, f"语言包不完整，缺少：{', '.join(missing)}", directory
            )
        try:  # 惰性探测依赖（主程序 .venv 里没有 ctranslate2，不能在这里炸）
            import ctranslate2  # noqa: F401,PLC0415
            import sentencepiece  # noqa: F401,PLC0415
        except Exception as exc:  # noqa: BLE001 - 缺依赖就是不可用
            return TranslateAvailability(
                self.name,
                False,
                f"AI 解释器缺少依赖（ctranslate2/sentencepiece）：{exc}"
                "；打包版请用 --probe-translate 在 AI 运行时里探测",
                directory,
            )
        return TranslateAvailability(
            self.name, True, "Argos 神经翻译可用", directory
        )

    # ---- 加载 -----------------------------------------------------------
    def _ensure_loaded(self, src: str, dst: str):
        key = (argos_lang_code(src), argos_lang_code(dst))
        cached = self._loaded.get(key)
        if cached is not None:
            return cached
        availability = self.probe(src, dst)
        if not availability.available or availability.model_dir is None:
            raise TranslateUnavailable(availability.reason or "Argos 后端不可用")
        import ctranslate2  # noqa: PLC0415 - 只在 AI 运行时里有
        import sentencepiece as spm  # noqa: PLC0415

        directory = availability.model_dir
        processor = spm.SentencePieceProcessor()
        if not processor.Load(str(directory / "sentencepiece.model")):
            raise TranslateUnavailable(f"SentencePiece 模型加载失败：{directory}")
        translator = ctranslate2.Translator(
            str(directory / "model"),
            device=self._device,
            compute_type=self._compute_type,
        )
        self._loaded[key] = (translator, processor)
        _LOGGER.info("已加载翻译模型 %s", directory)
        return translator, processor

    # ---- 翻译 -----------------------------------------------------------
    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        """翻译一批文本；**空输入返回空列表**，单条失败保留原文不影响其他条。"""
        items = list(texts)
        if not items:
            return []

        translator, processor = self._ensure_loaded(src, dst)

        # 每条文本切成片段，记录归属以便拼回
        plan: list[tuple[int, str]] = []
        for index, text in enumerate(items):
            for chunk in split_text(str(text or ""), self._max_chars):
                plan.append((index, chunk))
        if not plan:
            return ["" for _ in items]

        results: list[str] = list(items)  # 兜底：失败时保留原文
        try:
            encoded = [processor.EncodeAsPieces(chunk) for _, chunk in plan]
            outputs = translator.translate_batch(
                encoded,
                beam_size=self._beam_size,
                max_batch_size=len(encoded),
                return_scores=False,
            )
        except Exception as exc:  # noqa: BLE001 - 整批失败不能拖垮调用方
            _LOGGER.warning("Argos 批量翻译失败，保留原文：%s", exc)
            return [str(t or "") for t in items]

        # 把片段译文按原顺序拼回每条文本
        pieces: dict[int, list[str]] = {}
        for (index, _chunk), output in zip(plan, outputs):
            hypotheses = getattr(output, "hypotheses", None) or []
            if not hypotheses:
                continue
            decoded = "".join(hypotheses[0]).replace(_SP_SPACE, " ").strip()
            decoded = decoded.replace("</s>", "").strip()
            if decoded:
                pieces.setdefault(index, []).append(decoded)

        for index, parts in pieces.items():
            if parts:
                results[index] = " ".join(parts)
        return results


# ---------------------------------------------------------------------------
# 在线 API 后端（OpenAI 兼容 /v1/chat/completions）
# ---------------------------------------------------------------------------
#: 后端名（``backend="api"``；``api-openai`` 见 :data:`API_BACKEND_NAMES`）
#: 默认走**本机网关**（127.0.0.1），不是外网；换服务商只改 base_url + model
DEFAULT_API_BASE_URL: str = "http://127.0.0.1:3065/v1"
#: 默认模型：实测三者质量相当，但这个**快 7–10 倍**。
#: 对比（同一批句子、temperature=0、同一套强约束 prompt）：
#:   deepseek-v4.1-flash  3.0s / thinking 213 tokens
#:   hy4                 28.5s / thinking 2172 tokens
#:   hy4free             21.5s / thinking 1641 tokens
#: 混元系是**推理模型**，thinking 计入 max_tokens 与延迟，不适合长字幕批量，故不做默认。
DEFAULT_API_MODEL: str = "deepseek-v4.1-flash"
#: 本机网关可选模型（设置页下拉展示；顺序即推荐顺序）
GATEWAY_MODELS: tuple[str, ...] = ("deepseek-v4.1-flash", "hy4", "hy4free")
#: 实测推理模型单次 3–30 秒（含 thinking），给足余量
DEFAULT_API_TIMEOUT_S: float = 120.0
#: 推理模型的 thinking token 也计入 max_tokens，留足否则会被截断成空译文
DEFAULT_API_MAX_TOKENS: int = 4096
#: opus-mt 解码长度上限：Marian 缺这个上限时可能吐出病态长序列
DEFAULT_OPUS_MAX_DECODING_LENGTH: int = 256

#: 语言代码 → 中文写法（**唯一来源**，prompt 的 src/dst 都必须用它，
#: 不要另写字典：曾经把 target 写成反的字典，导致 en→zh 被说成"译成英文"，
#: 模型原样返回英文而代码仍判成功）
_API_LANG_NAMES: dict[str, str] = {
    "zh": "中文",
    "en": "英文",
    "ja": "日文",
    "ko": "韩文",
    "fr": "法文",
    "de": "德文",
    "es": "西班牙文",
    "ru": "俄文",
    # 1.3.0 补齐：在线 API 可以译任意语言对（没有语言包概念），
    # 少一个名字就会在 prompt 里退化成一个裸语言码，模型跟着瞎猜。
    "pt": "葡萄牙文",
    "it": "意大利文",
    "th": "泰文",
    "vi": "越南文",
    "id": "印尼文",
    "ar": "阿拉伯文",
    "tr": "土耳其文",
    "pl": "波兰文",
    "nl": "荷兰文",
    "sv": "瑞典文",
    "uk": "乌克兰文",
    "hi": "印地文",
}

#: ``src="auto"`` 时 prompt 首句替换成的"让模型自己判断源语言"说明。
#: **只替换首句**：其余 7 条硬规则（标识/占位符/无前缀/口语/行数/无 markdown）
#: 一个字都不改 —— 它们才是真正决定输出可用性的约束。
_API_AUTO_SOURCE_LEAD: str = (
    "下面每行字幕的源语言自动判断（不要询问、不要说明你判断成了什么），"
    "直接翻译成{target}。\n"
)

#: 是否允许 ``auto`` 回退到在线 API（**默认关闭**：离线可用、不外发字幕内容）
SETTINGS_API_IN_AUTO: str = "api_in_auto"


@dataclass(frozen=True)
class ApiPreset:
    """服务商预设（UI 下拉用；纯数据，不 import Qt）。"""

    key: str
    label: str
    base_url: str
    model: str


#: 设置页下拉的服务商预设（顺序即展示顺序；``custom`` 留空由用户填）
API_PROVIDER_PRESETS: tuple[ApiPreset, ...] = (
    ApiPreset("hunyuan-gateway", "腾讯混元网关（本机 127.0.0.1:3065）", DEFAULT_API_BASE_URL, DEFAULT_API_MODEL),
    ApiPreset("deepseek", "DeepSeek（api.deepseek.com）", "https://api.deepseek.com/v1", "deepseek-chat"),
    ApiPreset("moonshot", "月之暗面 Kimi（api.moonshot.cn）", "https://api.moonshot.cn/v1", "moonshot-v1-8k"),
    ApiPreset("custom", "自定义（OpenAI 兼容）", "", ""),
)


def api_preset(key: str) -> ApiPreset | None:
    """按 key 取预设；未知 key 返回 ``None``（调用方保留用户手填值）。"""
    for preset in API_PROVIDER_PRESETS:
        if preset.key == key:
            return preset
    return None


def normalize_base_url(base_url: str) -> str:
    """把用户填的 base_url 规范成 ``…/v1`` 形式。

    只补最常见的一种：``http://host:port``（没有路径）→ 追加 ``/v1``；
    已有路径的（``…/v1``、``…/openai/v1``）**原样保留**，不猜用户意图。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    scheme, sep, rest = base.partition("://")
    if not sep:
        return base  # 没有 scheme：原样交出去，让请求自己失败并给出可读原因
    host_and_path = rest
    if "/" not in host_and_path:
        return f"{scheme}://{host_and_path}/v1"
    return base


def mask_secret(value: str, *, keep: int = 4) -> str:
    """把密钥打码成 ``sk-a***``（日志/UI 展示用，永不回显完整值）。"""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep:
        return "*" * len(text)
    return text[:keep] + "***"


@dataclass(frozen=True)
class ApiSettings:
    """一次 API 调用的完整配置（**key 只在内存里**，不写日志）。"""

    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout_s: float = DEFAULT_API_TIMEOUT_S

    def describe(self) -> dict[str, object]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "api_key": mask_secret(self.api_key),
            "api_key_set": bool(self.api_key),
            "timeout_s": self.timeout_s,
        }

    def __repr__(self) -> str:  # 防呆：repr 也绝不带明文 Key
        return (
            f"ApiSettings(base_url={self.base_url!r}, model={self.model!r}, "
            f"api_key={mask_secret(self.api_key)!r}, timeout_s={self.timeout_s})"
        )


def api_settings_from_config(config: object = None) -> ApiSettings:
    """从设置对象/字典里读 API 配置（缺项用默认值，**不含任何硬编码 Key**）。"""
    get = None
    if isinstance(config, Mapping):
        get = config.get
    elif config is not None:
        # SettingsService 把值存在内部 dict 里，**没有同名属性**：
        # 只写 getattr 会导致「设置里填了 Key，程序仍报未配置」（实测）。
        # 所以优先用它的 .get()，拿不到再退回属性。
        method = getattr(config, "get", None)
        if callable(method):
            get = lambda key, default=None: method(key, default)  # noqa: E731
        else:
            get = lambda key, default=None: getattr(config, key, default)  # noqa: E731

    def read(key: str, default: object = "") -> object:
        if get is None:
            return default
        value = get(key, default)
        return default if value is None else value

    base = str(read("api_base_url", DEFAULT_API_BASE_URL) or "")
    model = str(read("api_model", DEFAULT_API_MODEL) or "")
    key = str(read("api_key", "") or "")
    try:
        timeout = float(read("api_timeout_s", DEFAULT_API_TIMEOUT_S) or DEFAULT_API_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = DEFAULT_API_TIMEOUT_S
    if timeout <= 0:
        timeout = DEFAULT_API_TIMEOUT_S
    return ApiSettings(
        base_url=normalize_base_url(base),
        model=model.strip() or DEFAULT_API_MODEL,
        api_key=key.strip(),
        timeout_s=timeout,
    )


def _urlopen(request: object, timeout: float = DEFAULT_API_TIMEOUT_S):
    """唯一出网点（**测试 monkeypatch 这里即可完全离线**）。"""
    import urllib.request  # noqa: PLC0415 - 标准库，惰性导入

    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - 用户配置的 endpoint


#: prompt 里禁止模型输出的前缀（实测会自作主张写「译文：」）
_API_PREFIX_RE = re.compile(
    r"^\s*(?:译文|翻译|中文译文|英文译文|字幕译文|Translation|Translated\s+text|Output)\s*[:：]\s*",
    re.IGNORECASE,
)


def clean_api_output(text: str) -> str:
    """防御式清洗模型输出（模型不听话时兜底）。

    只做**不改变语义**的四件事：去整体包裹的 ``` 代码块、去行首「译文：」类前缀、
    去 "以下是译文" 这类引导句、去首尾空白。**绝不动 ``@S<n>@`` 标识**。
    """
    result = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not result:
        return ""
    # 1) 整体包裹的代码块（``` 或 ```text）
    if result.startswith("```"):
        first_line_break = result.find("\n")
        result = result[first_line_break + 1 :] if first_line_break >= 0 else ""
        if result.rstrip().endswith("```"):
            result = result.rstrip()[:-3]
        result = result.strip()
    # 2) 引导句（"好的，以下是译文：" 之类）——只在它后面还有内容时剥掉
    for lead in ("好的", "当然", "Here", "Sure"):
        if result.startswith(lead):
            colon = min(
                [index for index in (result.find("："), result.find(":")) if index >= 0],
                default=-1,
            )
            if 0 <= colon <= 40 and result[colon + 1 :].strip():
                result = result[colon + 1 :].strip()
            break
    # 3) 行首前缀「译文：」（逐行剥，避免第一行剥了后面没剥）
    lines = []
    for line in result.split("\n"):
        stripped = _API_PREFIX_RE.sub("", line, count=1)
        lines.append(stripped if stripped != line else line)
    result = "\n".join(lines).strip()
    return result


def build_api_prompt(text: str, src: str = "zh", dst: str = "en") -> str:
    """构造**强约束** prompt（实测模型三个坏习惯：加前缀、文言腔、漏标识）。

    ``src="auto"``（1.3.0）：**只替换首句**成"源语言自动判断"，下面 7 条硬规则
    与显式指定源语言时逐字相同 —— 规则是输出可用性的唯一保障，不能因为
    自动识别就放松。

    ⚠ 语言代码 → 中文写法必须走 :data:`_API_LANG_NAMES` 这**唯一来源**：
    这里曾经把 target 的字典写成 {"en": "中文", "zh": "英文"}（键值反了），
    导致 en→zh 时 prompt 写的是"翻译成英文"，模型就把英文原样吐回来 —— 表现为
    "翻译成功但译文等于原文"，极难发现。
    """
    source = str(src or "").strip().lower()
    target_name = _API_LANG_NAMES.get(dst, dst)
    if source in ("auto", ""):
        lead = _API_AUTO_SOURCE_LEAD.format(target=target_name)
    else:
        source_name = _API_LANG_NAMES.get(source, src)
        lead = f"把下面每行{source_name}字幕翻译成{target_name}。\n"
    return (
        lead
        + "硬性规则（全部必须做到）：\n"
        "1. 只输出译文本身。禁止任何前言、后记、解释、注释、括号说明、免责声明。\n"
        "2. 禁止输出「译文：」「Translation:」「以下是」这类前缀或引导句。\n"
        "3. 用现代自然口语，像视频字幕一样简洁流畅。严禁文言文、诗词腔、古风腔、成语堆砌。\n"
        "4. 输入里形如 @S数字@ 的行标识：必须在输出中逐个原样保留——一个不少、一个不多、"
        "顺序不变、数字不许改、不许重复，且每个标识单独留在该行行首。\n"
        "5. 输入里形如 @G数字@ 的术语占位符：必须原样保留（不翻译、不改写、不删除）。\n"
        "6. 输入几行就输出几行，不要合并、不要拆分、不要加编号。\n"
        "7. 不要输出 markdown、不要用 ``` 代码块包裹。\n"
        "\n"
        f"待翻译内容：\n{text}"
    )


_API_SYSTEM_PROMPT: str = (
    "你是专业的影视字幕翻译引擎。只做字幕翻译，只输出译文，"
    "严格保留输入中所有 @S数字@ 行标识与 @G数字@ 术语占位符。"
)


class ApiTranslateBackend:
    """OpenAI 兼容的在线大模型翻译后端（默认指向本机网关）。

    契约与 :class:`ArgosBackend` 完全一致：返回列表长度与入参一致、``translate([]) == []``、
    **单条失败保留原文**（不抛异常，交给流水线判 ``failed``）。

    隐私提示：``translate`` 会把**字幕全文**发到配置的服务商。
    """

    name: str = BACKEND_API

    def __init__(
        self,
        config: object = None,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_s: float | None = None,
        max_tokens: int = DEFAULT_API_MAX_TOKENS,
    ) -> None:
        resolved = api_settings_from_config(config)
        self._settings = ApiSettings(
            base_url=normalize_base_url(base_url) if base_url else resolved.base_url,
            model=(model or resolved.model),
            api_key=(api_key if api_key is not None else resolved.api_key).strip(),
            timeout_s=float(timeout_s) if timeout_s else resolved.timeout_s,
        )
        self._max_tokens = int(max_tokens)
        self.last_stats: dict[str, object] = {}
        #: 上一次 ``translate()`` 里**技术失败**的下标（0 基，相对那次入参）。
        #: 只放 HTTP 401/超时/连接拒绝/JSON 坏/标识不一致/空译文这类"真出错"，
        #: **绝不**按"译文 == 原文"判定（``2024 → 2024`` 是正常译文）。
        #: :class:`FallbackBackend` 读它来决定哪些条目要降级补译。
        self.last_failed_indices: set[int] = set()

    # ---- 配置 -----------------------------------------------------------
    @property
    def settings(self) -> ApiSettings:
        return self._settings

    def describe(self) -> dict[str, object]:
        return {"backend": self.name, **self._settings.describe()}

    def _endpoint(self, path: str) -> str:
        base = self._settings.base_url.rstrip("/")
        return f"{base}{path}"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._settings.api_key:
            headers["Authorization"] = f"Bearer {self._settings.api_key}"
        return headers

    # ---- HTTP -----------------------------------------------------------
    def _get_json(self, path: str) -> tuple[object | None, str]:
        """GET 一个 JSON；返回 ``(payload, 错误说明)``，**任何失败都不抛异常**。"""
        import json as _json  # noqa: PLC0415
        import urllib.error  # noqa: PLC0415

        url = self._endpoint(path)
        request = _Request(url, headers=self._headers(), method="GET")
        try:
            with _urlopen(request, timeout=self._settings.timeout_s) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if exc.code in (401, 403):
                return None, f"API Key 无效或被拒绝（HTTP {exc.code}）{detail and '：' + detail}"
            if exc.code == 404:
                return None, (
                    f"接口路径不存在（HTTP 404）：{url}；"
                    "请确认 Base URL 是否含 /v1，以及服务商是否支持 /models"
                )
            return None, f"API 返回错误（HTTP {exc.code}）{detail and '：' + detail}"
        except Exception as exc:  # noqa: BLE001 - 网络层五花八门，统一成可读原因
            return None, _describe_network_error(exc, self._settings.timeout_s)
        try:
            return _json.loads(raw), ""
        except ValueError:
            return None, "API 响应不是合法 JSON（可能被代理或登录页拦截）"

    def _post_chat(self, payload: dict[str, object]) -> tuple[str | None, str]:
        """POST /chat/completions；返回 ``(正文, 错误说明)``，**任何失败都不抛异常**。"""
        import json as _json  # noqa: PLC0415
        import urllib.error  # noqa: PLC0415

        body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = _Request(self._endpoint("/chat/completions"), data=body, headers=self._headers(), method="POST")
        try:
            with _urlopen(request, timeout=self._settings.timeout_s) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if exc.code in (401, 403):
                return None, f"API Key 无效或被拒绝（HTTP {exc.code}）{detail and '：' + detail}"
            if exc.code == 429:
                return None, "API 限流（HTTP 429），稍后重试"
            return None, f"API 返回错误（HTTP {exc.code}）{detail and '：' + detail}"
        except Exception as exc:  # noqa: BLE001
            return None, _describe_network_error(exc, self._settings.timeout_s)
        try:
            parsed = _json.loads(raw)
        except ValueError:
            return None, "API 响应不是合法 JSON"
        content = _extract_choice_content(parsed)
        if content is None:
            return None, "API 响应缺少 choices[0].message.content"
        return content, ""

    # ---- 探测 -----------------------------------------------------------
    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        """便宜检查：``GET {base}/models``（带 Key）。失败给可读原因，绝不抛异常。"""
        settings = self._settings
        if not settings.base_url:
            return TranslateAvailability(
                self.name, False, "未配置 API Base URL（设置 → 翻译 API）"
            )
        if not settings.api_key:
            return TranslateAvailability(
                self.name,
                False,
                "未配置 API Key（设置 → 翻译 API；Key 只存在本机 settings.json，不进仓库）",
            )
        payload, error = self._get_json("/models")
        if error:
            return TranslateAvailability(self.name, False, f"{error}（{settings.base_url}）")
        models = _extract_model_ids(payload)
        if models is None:
            return TranslateAvailability(
                self.name, False, f"/models 返回格式不可识别（{settings.base_url}）"
            )
        if settings.model not in models:
            available = "、".join(models) if models else "（空列表）"
            return TranslateAvailability(
                self.name,
                False,
                f"模型不存在：{settings.model}。服务商当前可用：{available}",
            )
        return TranslateAvailability(
            self.name,
            True,
            f"在线 API 可用（模型 {settings.model}，服务商共 {len(models)} 个模型："
            f"{'、'.join(models)}）",
        )

    # ---- 翻译 -----------------------------------------------------------
    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        """逐条（通常是整个窗口一条）调用；**任何失败都保留原文，不抛异常**。"""
        items = [str(text or "") for text in texts]
        self.last_failed_indices = set()
        if not items:
            return []

        results: list[str] = []
        for index, text in enumerate(items):
            if not text.strip():
                results.append(text)
                continue
            translated = self._translate_one(text, src, dst)
            if translated:
                results.append(translated)
            else:
                # 只有真出错才补原文并记下标（空行/纯空白不算失败）
                results.append(text)
                self.last_failed_indices.add(index)
        return results

    def _translate_one(self, text: str, src: str, dst: str) -> str:
        """单条翻译；失败返回空串（调用方回退原文）。"""
        import time as _time  # noqa: PLC0415

        payload = {
            "model": self._settings.model,
            "messages": [
                {"role": "system", "content": _API_SYSTEM_PROMPT},
                {"role": "user", "content": build_api_prompt(text, src, dst)},
            ],
            "temperature": 0.2,
            "max_tokens": self._max_tokens,
            "stream": False,
        }
        started = _time.monotonic()
        content, error = self._post_chat(payload)
        elapsed = round(_time.monotonic() - started, 2)
        if error:
            # Key 可能在 header 里，也可能被异常带出来 —— 日志一律过一遍打码
            _LOGGER.warning("在线 API 翻译失败（保留原文）：%s", _redact_key(error, self._settings.api_key))
            self.last_stats = {"ok": False, "elapsed_s": elapsed, "error": error}
            return ""
        cleaned = clean_api_output(content or "")
        if not cleaned:
            _LOGGER.warning("在线 API 返回空译文（保留原文）")
            self.last_stats = {"ok": False, "elapsed_s": elapsed, "error": "空译文"}
            return ""
        # 标识完整性自检：入参里有几个标识，就要求译文里也有几个且顺序一致。
        # 不满足就整窗回退原文 → 流水线判定 failed → 自动退化成逐条翻译（既有兜底路径）。
        if not self._markers_preserved(text, cleaned):
            _LOGGER.warning("在线 API 译文丢失/打乱 @S 标识（保留原文，交给流水线退化逐条）")
            self.last_stats = {"ok": False, "elapsed_s": elapsed, "error": "标识不一致"}
            return ""
        self.last_stats = {"ok": True, "elapsed_s": elapsed}
        return cleaned

    @staticmethod
    def _markers_preserved(source: str, translated: str) -> bool:
        """输入的 ``@S<n>@`` 序列必须原样出现在译文里（数量/顺序/数字都一致）。"""
        pattern = re.compile(r"@\s*S\s*(\d+)\s*@")
        expected = pattern.findall(source or "")
        if not expected:
            return True  # 没有标识（逐条退化路径）：不做这项校验
        remained = re.findall(r"@\s*S\s*(\d+)\s*@", translated or "")
        return remained == expected


def _redact_key(text: str, api_key: str) -> str:
    """把文本里出现的 Key 明文替换掉（日志/异常安全的最后一层）。"""
    result = str(text or "")
    key = str(api_key or "")
    if key and key in result:
        result = result.replace(key, mask_secret(key))
    return result


def _describe_network_error(exc: BaseException, timeout_s: float) -> str:
    """把 urllib / socket 的异常翻成用户能看懂的一句话。"""
    name = type(exc).__name__
    detail = str(exc) or name
    lowered = detail.lower()
    if "timed out" in lowered or "timeout" in lowered:
        return f"连接 API 超时（>{timeout_s:.0f}s）：{detail}"
    if "connection refused" in lowered or "拒绝" in detail:
        return f"连不上 API 网关（连接被拒绝）：{detail}"
    if "name or service not known" in lowered or "getaddrinfo" in lowered or "名称" in detail:
        return f"连不上 API 网关（域名解析失败）：{detail}"
    if "ssl" in lowered or "certificate" in lowered:
        return f"TLS/证书错误：{detail}"
    return f"{name}: {detail}"


def _extract_model_ids(payload: object) -> list[str] | None:
    """``/models`` 响应 → 模型 id 列表；结构不对返回 ``None``。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    ids: list[str] = []
    for item in data:
        if isinstance(item, dict):
            identifier = item.get("id")
            if isinstance(identifier, str) and identifier:
                ids.append(identifier)
    return ids


def _extract_choice_content(payload: object) -> str | None:
    """``/chat/completions`` 响应 → 正文；结构不对返回 ``None``。"""
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    return content


def _Request(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None, method: str = "GET"):
    """``urllib.request.Request`` 的薄包装（集中在一处，便于测试替换）。"""
    import urllib.request  # noqa: PLC0415

    return urllib.request.Request(url, data=data, headers=headers or {}, method=method)


# ---------------------------------------------------------------------------
# opus-mt（Marian / CTranslate2，双 SentencePiece 词表）
# ---------------------------------------------------------------------------
#: Marian 的 decoder 起始 token（实测下载到的 ``config.json``：
#: ``decoder_start_token = "</s>"``、``eos_token = "</s>"``、``bos_token = "<s>"``）。
#: CTranslate2 的 Marian 实现会按模型自带配置决定起始符，因此默认**不额外加前缀**；
#: 若某个转换版本要求显式前缀，可用 ``target_prefix`` 参数覆盖。
OPUS_DEFAULT_DECODER_START: str = "</s>"


def _opus_special_tokens(directory: Path) -> tuple[str, str]:
    """从 Marian 的 ``config.json`` 读 ``decoder_start_token`` / ``eos_token``。

    为什么必须读：Marian(opus-mt) 在 CTranslate2 里**必须**显式传 ``target_prefix``
    当作 decoder 起始 token。不传就会退化成无限重复（实测："我也是,我也是,我也是,…"、
    "模型模型在 GBP 的 GPPP 上进行推推"、结尾几十个句号）。
    读不到就按 Marian 约定回落 ``</s>``。
    """
    decoder_start = "</s>"
    eos_token = "</s>"
    try:
        import json as _json  # noqa: PLC0415 - 本模块顶层刻意不 import json

        raw = _json.loads((Path(directory) / "config.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            decoder_start = str(raw.get("decoder_start_token") or decoder_start)
            eos_token = str(raw.get("eos_token") or eos_token)
    except (OSError, ValueError):
        _LOGGER.debug("opus config.json 读取失败，按 Marian 约定回落 </s>", exc_info=True)
    return decoder_start, eos_token


class OpusMtBackend:
    """直接加载 **opus-mt（Marian）已转 CTranslate2** 模型的翻译后端。

    与 :class:`ArgosBackend` 的关键差异（写代码前实地核对过下载到的文件）：

    * 目录**扁平**：``model.bin`` / ``shared_vocabulary.json`` 与词表同级；
    * **双词表**：``source.spm`` 编码输入，``target.spm`` 解码输出
      （Argos 是单个 ``sentencepiece.model`` + ``shared_vocabulary.json``）；
    * ``config.json`` 是 HF 的 Marian 配置（``decoder_start_token`` / ``eos_token``），
      不是 CT2 的 ``model/config.json``。

    同样**不做网络访问**，模型必须事先落地到 ``models/translate/opus_<src>_<dst>/``。
    """

    name: str = BACKEND_OPUS

    def __init__(
        self,
        models_root: Path | None = None,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 4,
        max_chars: int = DEFAULT_MAX_CHARS,
        target_prefix: Sequence[str] | None = None,
    ) -> None:
        self._models_root = models_root
        self._device = device
        self._compute_type = compute_type
        self._beam_size = beam_size
        self._max_chars = max_chars
        self._target_prefix = list(target_prefix) if target_prefix else None
        #: (src, dst) -> (Translator, source sp, target sp)
        self._loaded: dict[tuple[str, str], tuple[object, object, object]] = {}
        #: (src, dst) -> (decoder_start_token, eos_token)：Marian 解码必需
        self._specials: dict[tuple[str, str], tuple[str, str]] = {}

    # ---- 路径 / 探测 ----------------------------------------------------
    def models_root(self) -> Path | None:
        return self._models_root or find_translate_models_dir()

    def model_dir(self, src: str = "zh", dst: str = "en") -> Path | None:
        root = self.models_root()
        return opus_pair_dir(root, src, dst) if root else None

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        directory = self.model_dir(src, dst)
        if directory is None:
            return TranslateAvailability(
                self.name,
                False,
                "找不到翻译模型目录（应为 <exe目录>/models/translate，"
                "或 UNIFIEDMEDIA_MODELS_DIR 指向的 models/translate）",
            )
        if not directory.is_dir():
            return TranslateAvailability(
                self.name,
                False,
                f"没有 opus {argos_lang_code(src)}→{argos_lang_code(dst)} 模型：{directory}。"
                + _opus_installed_hint(self.models_root()),
                directory,
            )
        missing = [name for name in OPUS_REQUIRED_FILES if not (directory / name).is_file()]
        if missing:
            return TranslateAvailability(
                self.name,
                False,
                f"opus 模型不完整（{directory}），缺少：{', '.join(missing)}。"
                + _opus_installed_hint(self.models_root()),
                directory,
            )
        try:  # 惰性探测依赖（主程序 .venv 里没有 ctranslate2，不能在这里炸）
            import ctranslate2  # noqa: F401,PLC0415
            import sentencepiece  # noqa: F401,PLC0415
        except Exception as exc:  # noqa: BLE001 - 缺依赖就是不可用
            return TranslateAvailability(
                self.name,
                False,
                f"AI 解释器缺少依赖（ctranslate2/sentencepiece）：{exc}"
                "；主进程没有 ctranslate2 时请用 opus-subprocess（AI 运行时子进程）",
                directory,
            )
        return TranslateAvailability(self.name, True, "opus-mt 本地翻译可用", directory)

    # ---- 加载 -----------------------------------------------------------
    def _ensure_loaded(self, src: str, dst: str):
        key = (argos_lang_code(src), argos_lang_code(dst))
        cached = self._loaded.get(key)
        if cached is not None:
            return cached
        availability = self.probe(src, dst)
        if not availability.available or availability.model_dir is None:
            raise TranslateUnavailable(availability.reason or "opus 后端不可用")
        import ctranslate2  # noqa: PLC0415 - 只在 AI 运行时里有
        import sentencepiece as spm  # noqa: PLC0415

        directory = availability.model_dir
        source_processor = spm.SentencePieceProcessor()
        if not source_processor.Load(str(directory / "source.spm")):
            raise TranslateUnavailable(f"source.spm 加载失败：{directory}")
        target_processor = spm.SentencePieceProcessor()
        if not target_processor.Load(str(directory / "target.spm")):
            raise TranslateUnavailable(f"target.spm 加载失败：{directory}")
        translator = ctranslate2.Translator(
            str(directory),
            device=self._device,
            compute_type=self._compute_type,
        )
        # ★ Marian(opus-mt) 必须显式给 decoder 起始 token，否则 CTranslate2 会退化成
        #   无限重复（实测："我也是,我也是,我也是,…"、"模型模型在 GBP 的 GPPP 上进行推推"）。
        #   config.json 里是 {"decoder_start_token": "</s>", "eos_token": "</s>"}；
        #   取不到就给 "</s>"（Marian 的约定）。
        decoder_start, eos_token = _opus_special_tokens(directory)
        self._specials[key] = (decoder_start, eos_token)
        self._loaded[key] = (translator, source_processor, target_processor)
        _LOGGER.info(
            "已加载 opus-mt 模型 %s（decoder_start=%r eos=%r）", directory, decoder_start, eos_token
        )
        return translator, source_processor, target_processor

    # ---- 翻译 -----------------------------------------------------------
    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        """翻译一批文本；**空输入返回空列表**，单条失败保留原文不影响其他条。"""
        items = list(texts)
        if not items:
            return []

        translator, source_processor, target_processor = self._ensure_loaded(src, dst)

        plan: list[tuple[int, str]] = []
        for index, text in enumerate(items):
            for chunk in split_text(str(text or ""), self._max_chars):
                plan.append((index, chunk))
        if not plan:
            return ["" for _ in items]

        results: list[str] = list(items)  # 兜底：失败时保留原文
        try:
            encoded = [source_processor.EncodeAsPieces(chunk) for _, chunk in plan]  # type: ignore[attr-defined]
            decoder_start, eos_token = self._specials.get(
                (argos_lang_code(src), argos_lang_code(dst)), ("</s>", "</s>")
            )
            # ★ 显式传 target_prefix（= decoder 起始 token）与 end_token：
            #   缺这两项 Marian 会退化成无限重复（已实测）。
            prefix = self._target_prefix or [decoder_start]
            kwargs: dict[str, object] = {
                "beam_size": self._beam_size,
                "max_batch_size": len(encoded),
                "return_scores": False,
                "target_prefix": [list(prefix) for _ in encoded],
                "end_token": eos_token,
                # 限制解码长度，避免病态长输出把整批拖死
                "max_decoding_length": DEFAULT_OPUS_MAX_DECODING_LENGTH,
                "repetition_penalty": 1.1,
            }
            outputs = translator.translate_batch(encoded, **kwargs)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 整批失败不能拖垮调用方
            _LOGGER.warning("opus-mt 批量翻译失败，保留原文：%s", exc)
            return [str(t or "") for t in items]

        pieces: dict[int, list[str]] = {}
        for (index, _chunk), output in zip(plan, outputs):
            hypotheses = getattr(output, "hypotheses", None) or []
            if not hypotheses:
                continue
            decoded = str(target_processor.DecodePieces(list(hypotheses[0])))  # type: ignore[attr-defined]
            decoded = decoded.replace("</s>", "").replace("<pad>", "").strip()
            if decoded:
                pieces.setdefault(index, []).append(decoded)

        for index, parts in pieces.items():
            if parts:
                # 中文不需要空格连接；英文/拉丁语系需要
                joiner = "" if argos_lang_code(dst) == "zh" else " "
                results[index] = joiner.join(parts).strip()
        return results


class SubprocessOpusBackend(SubprocessTranslationBackend):
    """把 opus-mt 翻译交给 **AI 运行时子进程**执行的后端。

    复用 :class:`SubprocessTranslationBackend` 的全部进程管理与 JSON Lines 解析，
    差别只有三处：模型目录名（``opus_<src>_<dst>``）、必需文件（双 spm 扁平布局）、
    传给 worker 的 ``--engine opus``。
    """

    name: str = BACKEND_OPUS_SUBPROCESS

    def __init__(self, models_root: Path | None = None, **kwargs: object) -> None:
        kwargs.pop("engine", None)
        super().__init__(models_root, engine=BACKEND_OPUS, **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Whisper 语音级回退
# ---------------------------------------------------------------------------
class WhisperSpeechBackend:
    """Whisper 自带 ``task="translate"``（语音级，回退档）。

    它**不接受文本**：翻译发生在解码音频的过程中，因此
    :meth:`translate` 永远抛 :class:`TranslateUnavailable`。
    存在的意义是让 :func:`resolve_backend` 能明确表达
    「文本翻译不可用，只能回退到语音级翻译」，由 ``ai_worker`` 决定
    是否改用 ``task="translate"`` 跑一遍 Whisper。
    """

    name: str = BACKEND_WHISPER

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(
            self.name,
            True,
            "Whisper 语音级翻译（回退档）：质量弱于神经翻译，且只支持中→英等 Whisper 内置方向",
        )

    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        raise TranslateUnavailable(
            "Whisper 后端只能翻译音频（task='translate'），不支持文本级翻译"
        )


class NullBackend:
    """显式关闭翻译（``--translate-backend off``）：原样返回输入。"""

    name: str = BACKEND_OFF

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(self.name, True, "翻译已关闭（原样输出）")

    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        return [str(text or "") for text in texts]


# ---------------------------------------------------------------------------
# 失败自动降级（隐私单调）
# ---------------------------------------------------------------------------
#: 设置键：是否启用"失败自动降级"（**默认开**：单个后端挂掉不该让整份字幕失败）
SETTINGS_TRANSLATE_FALLBACK_ENABLED: str = "translate_fallback_enabled"
#: 设置键：是否允许"本地后端失败后改用在线 API"（**默认关**：默认不外发字幕内容）
SETTINGS_TRANSLATE_FALLBACK_ALLOW_ONLINE: str = "translate_fallback_allow_online"


def _read_setting(config: object, key: str, default: object = None) -> object:
    """从设置对象/字典里取一个键（三种形态都要支持，理由同 ``_requested_from_config``）。"""
    if config is None:
        return default
    if isinstance(config, Mapping):
        return config.get(key, default)
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:  # noqa: BLE001 - 设置不可读就当没有
            return default
    return getattr(config, key, default)


def _setting_bool(config: object, key: str, default: bool) -> bool:
    """把设置值收敛成布尔（"1"/"true"/"on"/非 0 都算真）。"""
    value = _read_setting(config, key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
        return default
    if isinstance(value, int):
        return bool(value)
    return default


def fallback_settings_from_config(config: object = None) -> tuple[bool, bool]:
    """读降级相关的两个开关：``(启用降级, 允许本地失败后上云)``。

    默认值刻意"安全优先"：降级**开**（可用性），跨到在线 API **关**（隐私）。
    """
    return (
        _setting_bool(config, SETTINGS_TRANSLATE_FALLBACK_ENABLED, True),
        _setting_bool(config, SETTINGS_TRANSLATE_FALLBACK_ALLOW_ONLINE, False),
    )


def _backend_name(backend: object) -> str:
    """后端的展示名（探测原因、统计都靠它）。"""
    return str(getattr(backend, "name", "") or "?")


def _is_online_backend(backend: object) -> bool:
    """是否**在线**后端（只看 ``name``：``api`` / ``api-openai``）。

    隐私单调规则靠它：本地后端失败后能不能改用在线后端。
    名字不认识的第三方后端一律按**本地**处理 —— 保守方向：宁可少上云一次，
    也不能在用户不知情时把字幕全文发出去。
    """
    return _backend_name(backend).strip().lower() in API_BACKEND_NAMES


class FallbackBackend:
    """按链条自动降级的后端代理（**隐私单调** + **重试优先于降级**）。

    两条铁律（都有单测锁死，见 ``tests/unit/test_fallback_backend.py``）：

    1. **隐私单调**：链条只能 ``api → opus → argos`` 方向降。
       ``allow_online_from_local=False``（默认）时，本地后端一旦失败，
       **不得**改用后面的在线 API —— 剩余条目按失败处理（返回原文）。
       理由：本地失败通常意味着"模型坏了/没装"，此时静默上云等于
       在用户不知情时把字幕全文字幕外发。
    2. **重试优先于降级**：同一后端失败后先**原地重试 1 次**，仍失败才降级。
       单次抖动（网关偶发 502、模型首次加载慢）不该整批换引擎。

    失败判定**只认技术失败**：后端可选属性 ``last_failed_indices`` 报出
    "这些下标的条目出错了"（HTTP 401/超时/连接拒绝/JSON 坏/空译文）。
    **缺失该属性 = 全部成功**；绝不用"译文 == 原文"来猜 —— ``2024 → 2024``
    是正常译文，按这个猜会把好结果重译甚至判失败。

    ``last_fallback``：本次 ``translate`` 里**被后续后端补译成功**的条目数
    （首选后端自己译的不计入），如 ``{"opus": 3}``。UI 用它显示"降级补译 N 条"。
    """

    name: str = "fallback"

    def __init__(
        self,
        chain: Sequence[TranslateBackend],
        *,
        allow_online_from_local: bool = False,
    ) -> None:
        self._chain: list[TranslateBackend] = [item for item in chain if item is not None]
        self._allow_online_from_local = bool(allow_online_from_local)
        #: 本次 translate 里各"降级后端"补译成功的条目数（每次 translate 前清空）
        self.last_fallback: dict[str, int] = {}
        #: 各后端最近一次失败的可读原因（排障用，不参与判定）
        self.last_errors: dict[str, str] = {}
        #: 最终仍然失败的条目下标（= 返回了原文）；空集 = 全链成功
        self.last_failed_indices: set[int] = set()

    # ---- 只读 -----------------------------------------------------------
    @property
    def chain(self) -> tuple[TranslateBackend, ...]:
        return tuple(self._chain)

    @property
    def primary(self) -> TranslateBackend:
        """链上第一个后端（= 用户配置的首选；空链时退化成一个什么都不改的后端）。"""
        return self._chain[0] if self._chain else NullBackend()

    @property
    def allow_online_from_local(self) -> bool:
        return self._allow_online_from_local

    def describe(self) -> dict[str, object]:
        return {
            "backend": self.name,
            "chain": [_backend_name(item) for item in self._chain],
            "allow_online_from_local": self._allow_online_from_local,
        }

    # ---- 探测 -----------------------------------------------------------
    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        """返回链上**第一个可用**后端的可用性；全不可用则逐一说明原因。"""
        reasons: list[str] = []
        for backend in self._chain:
            name = _backend_name(backend)
            try:
                availability = backend.probe(src, dst)
            except Exception as exc:  # noqa: BLE001 - 探测失败按不可用处理
                reasons.append(f"{name}：探测异常 {type(exc).__name__}: {exc}")
                continue
            if bool(getattr(availability, "available", False)):
                return availability
            reasons.append(f"{name}：{getattr(availability, 'reason', '') or '不可用'}")
        detail = "；".join(reasons) if reasons else "降级链为空"
        return TranslateAvailability(
            self.name, False, f"降级链上所有后端都不可用（{detail}）"
        )

    # ---- 翻译 -----------------------------------------------------------
    def translate(
        self,
        texts: Sequence[str],
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        """按链条降级翻译；**永不抛异常**，失败条目返回原文，长度恒等于入参。"""
        items = [str(text or "") for text in texts]
        self.last_fallback = {}
        self.last_errors = {}
        self.last_failed_indices = set()
        if not items:
            return []

        produced: dict[int, str] = {}
        pending: set[int] = set(range(len(items)))
        local_failed = False

        for index, backend in enumerate(self._chain):
            if not pending:
                break
            name = _backend_name(backend)
            if _is_online_backend(backend) and local_failed and not self._allow_online_from_local:
                self.last_errors[name] = (
                    "隐私单调：本地后端已失败，未获允许（translate_fallback_allow_online）"
                    "不改用在线 API，剩余条目保留原文"
                )
                break
            batch = self._translate_with_retry(backend, items, pending, src, dst)
            for position, text in batch.items():
                produced[position] = text
                pending.discard(position)
                if index > 0:  # 只统计"被后续后端补译"的条目
                    self.last_fallback[name] = self.last_fallback.get(name, 0) + 1
            if pending and not _is_online_backend(backend):
                local_failed = True

        results: list[str] = []
        for position, text in enumerate(items):
            value = produced.get(position, "")
            if position in produced and value.strip():
                results.append(value)
                continue
            # 全链失败（或被隐私规则拦下）→ 原文，绝不编造译文
            results.append(text)
            if text.strip():
                self.last_failed_indices.add(position)
        return results

    # ---- 内部 -----------------------------------------------------------
    def _translate_with_retry(
        self,
        backend: TranslateBackend,
        items: Sequence[str],
        positions: set[int],
        src: str,
        dst: str,
    ) -> dict[int, str]:
        """在一个后端上做"首发 + 失败重试 1 次"，返回 ``{位置: 译文}``。

        没出现在返回里的位置 = 该后端**技术失败**（交给下一个后端）。
        """
        name = _backend_name(backend)
        produced: dict[int, str] = {}
        pending = sorted(positions)
        for _attempt in range(2):
            if not pending:
                break
            payload = [items[position] for position in pending]
            try:
                outputs = backend.translate(payload, src=src, dst=dst)
            except Exception as exc:  # noqa: BLE001 - 后端异常 = 该批失败，重试/降级
                self.last_errors[name] = f"{type(exc).__name__}: {exc}"
                continue
            try:
                texts = [str(item or "") for item in outputs]
            except TypeError:
                self.last_errors[name] = "后端返回的不是可迭代文本列表"
                continue
            if len(texts) != len(payload):
                self.last_errors[name] = f"返回条数不匹配：{len(texts)} != {len(payload)}"
                continue
            failed_locals = self._failed_local_indices(backend, len(payload))
            still_pending: list[int] = []
            for offset, position in enumerate(pending):
                text = texts[offset]
                if not items[position].strip():
                    # 原文是空白：没有可译内容，不算失败
                    produced[position] = text
                    continue
                if offset in failed_locals or not text.strip():
                    still_pending.append(position)
                    continue
                produced[position] = text
            pending = still_pending
        if pending:
            self.last_errors.setdefault(name, "重试 1 次后仍然失败")
        return produced

    @staticmethod
    def _failed_local_indices(backend: object, payload_len: int) -> set[int]:
        """解析该后端自报的技术失败下标（相对本次入参）。缺失/损坏 = 全部成功。"""
        raw = getattr(backend, "last_failed_indices", None)
        if raw is None:
            return set()
        try:
            values = list(raw)
        except TypeError:
            return set()
        failed: set[int] = set()
        for value in values:
            try:
                index = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= index < payload_len:
                failed.add(index)
        return failed


# ---------------------------------------------------------------------------
# 选择
# ---------------------------------------------------------------------------
def _main_process_argos_available(models_root: Path | None, src: str = "zh", dst: str = "en") -> TranslateAvailability:
    """主进程**能否自己**做 Argos 翻译（需要 ctranslate2 + sentencepiece）。"""
    return ArgosBackend(models_root).probe(src, dst)


def _subprocess_argos_available(
    models_root: Path | None, src: str = "zh", dst: str = "en"
) -> TranslateAvailability:
    """AI 运行时子进程能否做 Argos 翻译（只看模型 + 解释器，不 import ctranslate2）。"""
    try:
        return SubprocessTranslationBackend(models_root).probe(src, dst)
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可用处理，绝不炸调用方
        return TranslateAvailability(
            BACKEND_ARGOS_SUBPROCESS, False, f"探测子进程翻译时异常：{type(exc).__name__}: {exc}"
        )


def _subprocess_opus_available(
    models_root: Path | None, src: str = "zh", dst: str = "en"
) -> TranslateAvailability:
    """AI 运行时子进程能否做 opus-mt 翻译（只看模型 + 解释器）。"""
    try:
        return SubprocessOpusBackend(models_root).probe(src, dst)
    except Exception as exc:  # noqa: BLE001
        return TranslateAvailability(
            BACKEND_OPUS_SUBPROCESS, False,
            f"探测子进程 opus 翻译时异常：{type(exc).__name__}: {exc}",
        )


def api_enabled_in_auto(config: object = None) -> bool:
    """设置开关 ``api_in_auto``（**默认 False**）：是否允许 auto 兜底到在线 API。

    默认关闭的理由：在线 API 会把**字幕全文**发到服务商，这必须是用户的显式选择，
    不能因为本地模型没装就"自动上云"。
    """
    if config is None:
        return False
    if isinstance(config, Mapping):
        value = config.get(SETTINGS_API_IN_AUTO, False)
    else:
        value = getattr(config, SETTINGS_API_IN_AUTO, False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, int):
        return bool(value)
    return False


def resolve_backend(
    requested: str | None = None,
    *,
    models_root: Path | None = None,
    root: Path | None = None,
    config: object = None,
) -> BackendSelection:
    """按「配置优先级 → 可用性探测 → 回退」选择翻译后端。

    Args:
        requested: ``auto`` / ``argos`` / ``argos-subprocess`` / ``opus`` /
            ``opus-subprocess`` / ``api`` / ``api-openai`` / ``whisper`` / ``off``；
            ``None`` 时读 ``UNIFIEDMEDIA_TRANSLATE_BACKEND``，再退回 ``auto``。
        config: 设置对象/字典（读 API 的 base_url/model/key/timeout，
            以及 ``api_in_auto`` 开关）。

    Returns:
        :class:`BackendSelection`：``backend`` 是最终选中的后端名，
        ``notes`` 记录整条回退链（**失败原因不会丢**）。
    """
    choice = (requested or os.environ.get(ENV_TRANSLATE_BACKEND) or "auto").strip().lower()
    if choice not in ("auto", *EXPLICIT_BACKENDS):
        choice = "auto"

    notes: list[str] = []

    if choice == BACKEND_OFF:
        backend: TranslateBackend = NullBackend()
        return BackendSelection(backend.name, backend.probe(), requested=choice, notes=("显式关闭",))

    if choice == BACKEND_WHISPER:
        backend = WhisperSpeechBackend()
        return BackendSelection(backend.name, backend.probe(), requested=choice)

    # ── 显式选了在线 API：只走这条路，**不偷偷换成别的后端** ─────────────
    #    原因：用户选 API 是为了质量；静默回退本地会让他以为「这是联网翻的」，
    #    既误导又掩盖「Key / 网关坏了」。不可用就把原因交给调用方报错。
    if choice in API_BACKEND_NAMES:
        api_backend = ApiTranslateBackend(config)
        availability = api_backend.probe()
        notes.append(
            ("显式指定在线 API：" + (availability.reason or "可用"))
            if availability.available
            else ("显式指定在线 API 但不可用：" + (availability.reason or "原因未知"))
        )
        return BackendSelection(
            api_backend.name, availability, requested=choice, notes=tuple(notes)
        )

    # ── 显式选了本地 opus-mt：只用 opus（主进程没有 ctranslate2 → 子进程版优先）
    if choice in (BACKEND_OPUS, BACKEND_OPUS_SUBPROCESS):
        opus_root = models_root or find_translate_models_dir(root)
        sub_opus = _subprocess_opus_available(opus_root)
        if sub_opus.available:
            return BackendSelection(
                BACKEND_OPUS_SUBPROCESS, sub_opus, requested=choice,
                notes=(f"opus 通过 AI 运行时子进程执行：{sub_opus.reason}",),
            )
        notes.append(f"子进程 opus 不可用：{sub_opus.reason}")
        in_process_opus = OpusMtBackend(opus_root).probe()
        if in_process_opus.available:
            return BackendSelection(
                BACKEND_OPUS, in_process_opus, requested=choice, notes=tuple(notes)
            )
        notes.append(f"进程内 opus 不可用：{in_process_opus.reason}")
        # 显式指定却不可用 → 返回不可用结果，由调用方给可读错误（不静默换后端）
        return BackendSelection(
            BACKEND_OPUS, in_process_opus, requested=choice, notes=tuple(notes)
        )

    argos_root = models_root or find_translate_models_dir(root)

    # ── 第一优先级：主进程自己就能翻（源码态 / 诊断用）──────────────
    in_process_availability = _main_process_argos_available(argos_root)
    if in_process_availability.available:
        return BackendSelection(BACKEND_ARGOS, in_process_availability, requested=choice)
    notes.append(f"进程内 argos 不可用：{in_process_availability.reason}")

    # ── 第二优先级：交给 AI 运行时子进程（打包态的常态）─────────────
    sub_availability = _subprocess_argos_available(argos_root)
    if sub_availability.available:
        notes.append(f"改用 AI 运行时子进程翻译：{sub_availability.reason}")
        return BackendSelection(
            BACKEND_ARGOS_SUBPROCESS, sub_availability, requested=choice, notes=tuple(notes)
        )
    notes.append(f"子进程 argos 不可用：{sub_availability.reason}")

    # ── 第三优先级（**仅当设置里显式打开**）：在线 API ───────────────────
    #    默认 False：auto 绝不在用户不知情时把字幕全文发到服务商。
    if api_enabled_in_auto(config):
        api_backend = ApiTranslateBackend(config)
        api_availability = api_backend.probe()
        if api_availability.available:
            notes.append(
                "本地后端全不可用 → 按设置 api_in_auto 兜底到在线 API："
                f"{api_availability.reason}"
            )
            return BackendSelection(
                api_backend.name, api_availability, requested=choice, notes=tuple(notes)
            )
        notes.append(f"在线 API 也不可用：{api_availability.reason}")
    else:
        notes.append("在线 API 未启用（api_in_auto=False，默认不外发字幕内容）")

    if choice == BACKEND_ARGOS:
        notes.append("argos 被显式指定但两种执行方式都不可用 → 回退 whisper")
        whisper = WhisperSpeechBackend()
        return BackendSelection(whisper.name, whisper.probe(), requested=choice, notes=tuple(notes))

    whisper = WhisperSpeechBackend()
    notes.append("回退 whisper 语音级翻译")
    return BackendSelection(whisper.name, whisper.probe(), requested=choice, notes=tuple(notes))


def make_backend(
    requested: str | None = None,
    *,
    models_root: Path | None = None,
    root: Path | None = None,
    config: object = None,
) -> BackendSelection:
    """:func:`resolve_backend` 的别名（调用方语义更直观）。

    ``config`` 必须一起传下去：``api`` / ``api-openai`` 的 Base URL / 模型 /
    Key 与 ``api_in_auto`` 开关**只从 config 读**，漏传会静默退回"没配 Key"的
    默认值，表现为"明明设置里填了 Key 却报未配置"。
    """
    return resolve_backend(requested, models_root=models_root, root=root, config=config)


#: 配置对象里放后端名的键
CONFIG_KEY: str = "translate_backend"


def _requested_from_config(config: object) -> str | None:
    """从配置里取出后端名。

    支持 ``None`` / 裸字符串 / ``{"translate_backend": "argos"}`` /
    带 ``translate_backend`` 属性的对象。取不到就返回 ``None``
    （交给环境变量，再退回 ``auto``）。
    """
    if config is None:
        return None
    if isinstance(config, str):
        return config.strip() or None
    # 设置键优先 ``translate_backend``（程序内部用），其次 ``translate_engine``
    # （设置页给用户看的下拉）。两个都支持，避免"界面选了 api 却仍走 argos"。
    #
    # 取值的三种形态都要支持：Mapping / 带 ``.get()`` 的对象（SettingsService 就是这种，
    # 值存在内部 dict 里、**不是属性**）/ 普通对象属性。只写 getattr 会导致
    # SettingsService 永远读不到 —— 实测表现为"设置里选了 api，实际仍走 argos"。
    def _read(source: object, key: str) -> object:
        getter = getattr(source, "get", None)
        if callable(getter):
            try:
                return getter(key)
            except Exception:  # noqa: BLE001 - 设置不可读就当没有
                return None
        return getattr(source, key, None)

    for key in (CONFIG_KEY, "translate_engine"):
        value = _read(config, key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def select_backend(
    config: object = None,
    *,
    probe: bool = True,
    models_root: Path | None = None,
    root: Path | None = None,
) -> BackendSelection:
    """按「配置指定 → 可用性探测 → 回退」选择翻译后端，**永不抛异常**。

    这是给 UI / ``ai_worker`` 用的统一入口：无论探测过程出什么错，都退到
    :class:`WhisperSpeechBackend` 并把原因记在 ``notes`` 里，绝不把异常抛给调用方。

    Args:
        config: 后端配置。``None``（读环境变量）/ 裸字符串
            （``auto``/``argos``/``whisper``/``off``）/ ``{"translate_backend": "argos"}``
            / 带同名属性的对象。
        probe: ``True``（默认）真的探测依赖与模型文件；
            ``False`` 只按配置解析名字——**不碰文件系统、不 import ctranslate2**，
            供 UI 快速展示"配置了哪条通路"用，此时 ``available`` 不代表已验证。
    """
    requested = _requested_from_config(config)

    if probe:
        try:
            # config 必须原样传下去：API 的 Base URL / 模型 / Key 与 ``api_in_auto``
            # 都只从 config 读；漏传等于"用户填的 Key 被丢掉"。
            return resolve_backend(requested, models_root=models_root, root=root, config=config)
        except Exception as exc:  # noqa: BLE001 - 选择失败只能回退，不能炸 UI
            _LOGGER.warning("选择翻译后端时异常，回退 whisper：%s", exc)
            fallback = WhisperSpeechBackend()
            return BackendSelection(
                fallback.name,
                fallback.probe(),
                requested=requested or "auto",
                notes=(f"选择后端时异常，回退 whisper：{type(exc).__name__}: {exc}",),
            )

    # probe=False：纯配置解析
    choice = (requested or os.environ.get(ENV_TRANSLATE_BACKEND) or "auto").strip().lower()
    if choice not in ("auto", *EXPLICIT_BACKENDS):
        choice = "auto"
    if choice == BACKEND_OFF:
        backend: TranslateBackend = NullBackend()
        return BackendSelection(backend.name, backend.probe(), requested=choice, notes=("显式关闭",))
    if choice == BACKEND_WHISPER:
        backend = WhisperSpeechBackend()
        return BackendSelection(backend.name, backend.probe(), requested=choice)
    # 显式选了在线 API / 本地 opus 时**不能**报成 argos：UI 会显示错的后端名，
    # 用户以为在跑本地模型、实际在等网络。此处只回名字，不探测（见 probe=False 契约）。
    if choice in API_BACKEND_NAMES:
        return BackendSelection(
            BACKEND_API,
            TranslateAvailability(
                BACKEND_API, True, "未探测（probe=False）：按配置使用在线 API；Key/模型/连通性未验证"
            ),
            requested=choice,
        )
    if choice in (BACKEND_OPUS, BACKEND_OPUS_SUBPROCESS):
        name = BACKEND_OPUS_SUBPROCESS if choice == BACKEND_OPUS_SUBPROCESS else BACKEND_OPUS
        return BackendSelection(
            name,
            TranslateAvailability(
                name, True, "未探测（probe=False）：按配置使用本地 opus-mt；模型文件未验证"
            ),
            requested=choice,
        )
    return BackendSelection(
        BACKEND_ARGOS,
        TranslateAvailability(BACKEND_ARGOS, True, "未探测（probe=False）：按配置优先 argos"),
        requested=choice,
    )


def translate_or_passthrough(
    backend: TranslateBackend,
    texts: Sequence[str],
    src: str = "zh",
    dst: str = "en",
) -> tuple[list[str], str]:
    """安全翻译：后端抛异常时**返回原文**并给出错误文本（不抛给调用方）。

    Returns:
        ``(译后文本, 错误说明)``；成功时错误说明为空串。
    """
    items = [str(text or "") for text in texts]
    if not items:
        return [], ""
    try:
        translated = backend.translate(items, src=src, dst=dst)
    except Exception as exc:  # noqa: BLE001 - 翻译失败不得让字幕流程整体失败
        _LOGGER.warning("翻译失败，保留原文：%s", exc)
        return items, f"{type(exc).__name__}: {exc}"
    if len(translated) != len(items):
        _LOGGER.warning(
            "翻译后端返回条数不匹配（%d != %d），保留原文", len(translated), len(items)
        )
        return items, f"后端返回条数不匹配：{len(translated)} != {len(items)}"
    return [str(item or "") for item in translated], ""
