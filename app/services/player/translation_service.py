"""带上下文 / 术语 / 校验的统一字幕翻译流水线（**零 Qt**，可单测）。

    SRT → 解析(逐字节保留时间轴) → 上下文窗口 → 术语占位符保护 → 翻译引擎
        → 标识映射回填 → 结果校验 → 重试 → SRT 重建 → 导出/人工编辑

## 为什么要"窗口 + 标识"

逐句孤立翻译会丢掉上下文：``如果喜欢这期内容，请点赞并订阅频道。``
实测（本机 Argos ``translate-zh_en`` 1.9，2026-11-06）被译成
``... please compliment and subscribe to the channel.`` —— 单句里
``点赞`` 被理解成"称赞"。带上下文窗口 + 术语表后是
``... please like and subscribe to the channel.``（见
``docs/TRANSLATION_BENCHMARK.md`` 的真实运行记录）。

## 标识与占位符的**实测**选择（不要凭直觉改回 ``⟦12⟧``/``⟪T3⟫``）

用 ``.venv_ai`` 里的真实模型做过对照（同样的 6 句窗口）：

===========================  ==============================================
写法                         模型输出里的表现
===========================  ==============================================
``⟦1⟧`` / ``⟪T0⟫``（全角）     **被整段吞掉**，任何标识都回不来
``[[S1]]`` / ``[[G0]]``      半残：``[[S2]`` / ``[[G3]`` 括号错配，占位符被挪位
``$S1$``                     被当成美元金额（``US$S$2``）
``<1>``                      只译第一句，其后全丢
``[1]``                      第 1 个标识经常被吞，占位符 ``[1]`` 被吞
**``@S1@`` / ``@G0@``**      **6/6 标识与 3/3 占位符全部原样回来**（本模块默认）
===========================  ==============================================

因此默认标识是 ``@S<序号>@``（序号 = 该条字幕在整份文件里的**全局**位置，
跨窗口稳定），术语占位符是 ``@G<序号>@``。两者用不同命名空间，互不冲突。
风格仍可配置（:data:`MARKER_STYLES`），映射失败一律走退化路径，**绝不猜位置**。

## 安全底线

* 时间轴**逐字节保留**：``parse_srt`` 记住原始时间轴行，``build_srt`` 原样写回；
  ``parse(build(parse(x))) == parse(x)`` 是硬断言（见 ``tests/unit/test_translation_service.py``）。
* 标识缺失 / 重复 / 乱序 / 条数不符 → **该窗口整体退化为逐条翻译**并记
  ``degraded_windows``；**永远不允许错位写回时间轴**。
* 译文为空或与原文相同 → 重试 1 次，仍失败则**保留原文**并标 ``failed``，
  绝不把失败当成功。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from app.services.player.translate_backend import (
    API_BACKEND_NAMES,
    BACKEND_API,
    BACKEND_ARGOS,
    BACKEND_ARGOS_SUBPROCESS,
    BACKEND_OPUS,
    BACKEND_OPUS_SUBPROCESS,
    BACKEND_WHISPER,
    ApiTranslateBackend,
    ArgosBackend,
    FallbackBackend,
    OpusMtBackend,
    SubprocessOpusBackend,
    SubprocessTranslationBackend,
    TranslateBackend,
    TranslateUnavailable,
    fallback_settings_from_config,
    installed_opus_pairs,
    select_backend,
)

_LOGGER = logging.getLogger("unifiedmedia.player.translation")

#: 未安装翻译模型时给用户的**可读**错误（不要静默通过）。
MSG_NO_MODEL: str = "未安装翻译模型，请在设置→AI 字幕里安装（中→英语言包 zh_en）"

# ---------------------------------------------------------------------------
# 标识风格
# ---------------------------------------------------------------------------
#: 标识风格名 → (行标识模板, 术语占位符模板)。``{i}`` / ``{k}`` 是 1 基序号。
MARKER_STYLES: dict[str, tuple[str, str]] = {
    # 实测唯一稳定的写法（见模块 docstring 的对照表）
    "at": ("@S{i}@", "@G{k}@"),
    # 保留其它写法供未来换引擎时复用；均已在 Argos 上实测不可靠
    "square": ("[[S{i}]]", "[[G{k}]]"),
    "bracket": ("[{i}]", "[{k}]"),
}
DEFAULT_MARKER_STYLE: str = "at"

#: 行标识 / 术语占位符一律用"宽松"正则匹配：模型偶尔会在符号之间塞空格
#: （实测 ``@S12 @`` / ``@ G0 @`` 都出现过），标识必须认得出，认不出就退化。


def _style_templates(style: str) -> tuple[str, str]:
    return MARKER_STYLES.get(style, MARKER_STYLES[DEFAULT_MARKER_STYLE])


def _loose(literal: str) -> str:
    """把字面量变成"字符之间允许出现空白"的正则片段。"""
    return r"\s*".join(re.escape(char) for char in literal)


def _marker_regex(style: str = DEFAULT_MARKER_STYLE) -> re.Pattern[str]:
    """行标识正则：``@S{i}@`` → ``@\\s*S\\s*(\\d+)\\s*@``（忽略大小写）。"""
    line_fmt, _ = _style_templates(style)
    prefix, suffix = line_fmt.split("{i}")
    return re.compile(_loose(prefix) + r"\s*(\d+)\s*" + _loose(suffix), re.IGNORECASE)


def _placeholder_regex(style: str = DEFAULT_MARKER_STYLE) -> re.Pattern[str]:
    """术语占位符正则：``@G{k}@`` → ``@\\s*G\\s*(\\d+)\\s*@``（忽略大小写）。"""
    _line_fmt, placeholder_fmt = _style_templates(style)
    prefix, suffix = placeholder_fmt.split("{k}")
    return re.compile(_loose(prefix) + r"\s*(\d+)\s*" + _loose(suffix), re.IGNORECASE)


# ---------------------------------------------------------------------------
# SRT 模型（时间轴逐字节保留）
# ---------------------------------------------------------------------------
_TS_LINE = re.compile(
    r"^(?P<start>\d{1,3}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*"
    r"(?P<end>\d{1,3}:\d{2}:\d{2}[,.]\d{1,3})(?P<rest>.*)$"
)
_TS_SINGLE = re.compile(r"(?P<h>\d{1,3}):(?P<m>\d{2}):(?P<s>\d{2})[,.]?(?P<ms>\d{1,3})?")


def format_timestamp_ms(ms: int) -> str:
    """毫秒 → ``HH:MM:SS,mmm``（解析失败时的兜底写法）。"""
    value = max(0, int(ms))
    hours, rem = divmod(value, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_timestamp_ms(text: str) -> int:
    """``HH:MM:SS,mmm`` / ``HH:MM:SS.mmm`` / ``MM:SS`` → 毫秒；无法解析返回 0。"""
    match = _TS_SINGLE.search((text or "").strip())
    if match is None:
        return 0
    hours = int(match.group("h"))
    minutes = int(match.group("m"))
    seconds = int(match.group("s"))
    millis = int((match.group("ms") or "0").ljust(3, "0")[:3])
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


@dataclass(frozen=True)
class SubtitleCue:
    """一条字幕。

    ``index`` / ``start_ms`` / ``end_ms`` / ``timestamp`` 四者一起构成
    **逐字节可还原**的时间轴：``timestamp`` 保存原文件里那一行的原文
    （含 ``.`` 分隔符、单数字小时、行尾标注等异常写法），``build_srt``
    有它就用它，没有才按毫秒重新格式化。
    """

    index: int
    start_ms: int
    end_ms: int
    text: str = ""
    timestamp: str = ""

    @property
    def start(self) -> float:
        """起始秒（兼容按秒工作的旧代码）。"""
        return self.start_ms / 1000.0

    @property
    def end(self) -> float:
        """结束秒。"""
        return self.end_ms / 1000.0

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def timing_line(self) -> str:
        """时间轴行：优先原样回写，其次格式化。"""
        if self.timestamp:
            return self.timestamp
        return f"{format_timestamp_ms(self.start_ms)} --> {format_timestamp_ms(self.end_ms)}"


def parse_srt(content: str) -> list[SubtitleCue]:
    """解析 SRT；格式不完整的块被**跳过**（不抛异常），序号缺省按顺序补齐。"""
    text = (content or "").lstrip("\ufeff")
    if not text.strip():
        return []
    cues: list[SubtitleCue] = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            continue
        index = len(cues) + 1
        if lines[0].strip().isdigit():
            index = int(lines[0].strip())
            lines = lines[1:]
        if not lines:
            continue
        match = _TS_LINE.match(lines[0].strip())
        if match is None:
            continue
        timing = match.group(0).strip()
        body = "\n".join(line.strip() for line in lines[1:])
        cues.append(
            SubtitleCue(
                index=index,
                start_ms=parse_timestamp_ms(match.group("start")),
                end_ms=parse_timestamp_ms(match.group("end")),
                text=body.strip(),
                timestamp=timing,
            )
        )
    return cues


def build_srt(cues: Sequence[SubtitleCue], *, renumber: bool = False) -> str:
    """字幕 → SRT 文本。

    ``renumber=False``（默认）保留每条原有的序号与时间轴行，保证
    ``parse(build(parse(x))) == parse(x)``；导出给播放器的新文件可传
    ``renumber=True`` 重排 1..N。
    """
    blocks: list[str] = []
    for order, cue in enumerate(cues, start=1):
        number = order if renumber else cue.index
        body = (cue.text or "").strip()
        blocks.append(f"{number}\n{cue.timing_line()}\n{body}\n")
    return "\n".join(blocks)


def cues_from_srt_file(path: str | Path) -> list[SubtitleCue]:
    """读文件并解析（编码失败返回空列表，不抛异常）。"""
    try:
        content = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        _LOGGER.warning("读取字幕失败：%s", path, exc_info=True)
        return []
    return parse_srt(content)


def write_text_atomic(path: str | Path, text: str) -> Path:
    """原子写文本（先写临时文件再 replace），返回落盘路径。"""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(destination.parent),
        prefix=".translate-",
        suffix=".tmp",
        delete=False,
    )
    try:
        with handle as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(handle.name, destination)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise
    return destination


# ---------------------------------------------------------------------------
# 术语表
# ---------------------------------------------------------------------------
#: 界面上"一键填入"的推荐词条（只放语义明确、Argos 容易译错的）
BUILTIN_GLOSSARY: dict[str, str] = {
    "点赞": "like",
    "订阅": "subscribe",
    "小铃铛": "notification bell",
    "弹幕": "bullet comments",
    "三连": "like, coin and favorite",
}


def normalize_glossary(raw: Mapping[str, Any] | None) -> dict[str, str]:
    """清洗术语表：丢掉空键/空值/同形词，按**源词长度降序**（长词优先匹配）。"""
    cleaned: dict[str, str] = {}
    for key, value in (raw or {}).items():
        source = str(key or "").strip()
        target = str(value or "").strip()
        if not source or not target or source == target:
            continue
        cleaned[source] = target
    return dict(sorted(cleaned.items(), key=lambda item: -len(item[0])))


def _padded(match: re.Match[str], word: str) -> str:
    """把目标词填回占位符位置，并在 ASCII 单词边界上补空格。

    中文源句里 ``这份文档来自@G1@的官方仓库`` 的占位符两侧没有空格，
    直接填回会得到 ``Zhipuofficial``；这里按"前后是 ASCII 字母数字才补空格"
    的规则还原成人能读的 ``Zhipu official``。
    """
    text = match.string
    before = text[match.start() - 1] if match.start() > 0 else ""
    after = text[match.end()] if match.end() < len(text) else ""
    head = word[:1]
    tail = word[-1:] if word else ""
    if before and _is_word_char(before) and head and _is_word_char(head):
        word = " " + word
    if after and _is_word_char(after) and tail and _is_word_char(tail):
        word = word + " "
    return word


def _is_word_char(char: str) -> bool:
    return bool(char) and char.isascii() and char.isalnum()


@dataclass(frozen=True)
class ProtectedText:
    """术语保护后的文本 + 占位符映射。"""

    text: str
    placeholders: Mapping[str, str] = field(default_factory=dict)

    @property
    def terms(self) -> int:
        return len(self.placeholders)


class Glossary:
    """术语词典：源词 → 目标词，翻译前替换成占位符，翻译后还原。

    为什么必须用占位符：Argos 面对 ``点赞`` 会自己发挥成 ``compliment``；
    换成 ``@G0@`` 后模型只能原样搬运，还原时再填入我们指定的 ``like``。
    """

    def __init__(self, terms: Mapping[str, Any] | None = None, *, style: str = DEFAULT_MARKER_STYLE) -> None:
        self._terms = normalize_glossary(terms)
        self._style = style
        _, self._placeholder_fmt = _style_templates(style)

    # ---- 数据 -----------------------------------------------------------
    @property
    def terms(self) -> dict[str, str]:
        return dict(self._terms)

    def __len__(self) -> int:
        return len(self._terms)

    def __bool__(self) -> bool:
        return bool(self._terms)

    def set(self, source: str, target: str) -> bool:
        """增/改一条；空值表示删除。返回是否发生了变化。"""
        key = str(source or "").strip()
        if not key:
            return False
        value = str(target or "").strip()
        if not value or value == key:
            return self._terms.pop(key, None) is not None
        if self._terms.get(key) == value:
            return False
        self._terms[key] = value
        self._terms = normalize_glossary(self._terms)
        return True

    def remove(self, source: str) -> bool:
        return self._terms.pop(str(source or "").strip(), None) is not None

    def clear(self) -> None:
        self._terms.clear()

    # ---- 保护 / 还原 ----------------------------------------------------
    def protect(self, text: str) -> ProtectedText:
        """把命中的源词换成占位符（长词优先，避免 ``点赞`` 被 ``赞`` 抢走）。"""
        if not self._terms or not text:
            return ProtectedText(text or "", {})
        protected = text
        placeholders: dict[str, str] = {}
        for order, (source, target) in enumerate(self._terms.items()):
            if source not in protected:
                continue
            placeholder = self._placeholder_fmt.format(k=order)
            if placeholder in protected:  # 极端情况下源文本自带同样字面量
                continue
            protected = protected.replace(source, placeholder)
            placeholders[placeholder] = target
        return ProtectedText(protected, placeholders)

    def restore(self, text: str, placeholders: Mapping[str, str]) -> tuple[str, list[str]]:
        """把占位符换回目标词。返回 ``(还原后文本, 丢失的占位符列表)``。

        三条实测得出的规则（都是踩过的坑）：

        * **同一占位符可能出现多次**（源句里同一个术语出现两遍会被替换成同一个
          占位符），必须全部还原，否则译文里会留下字面的 ``@G0@``；
        * 中英混排时占位符两边没有空格，还原后要补空格（否则得到
          ``Zhipuofficial``、``heapRAM`` 这种粘在一起的词）；
        * 占位符彻底丢失时**不静默**：记进 ``missing``，调用方会重译并告警。
        """
        restored = text or ""
        missing: list[str] = []
        if not placeholders:
            return restored, missing
        _line_fmt, placeholder_fmt = _style_templates(self._style)
        prefix, suffix = placeholder_fmt.split("{k}")
        for placeholder, target in placeholders.items():
            number = re.search(r"\d+", placeholder)
            if number is None:
                continue
            pattern = re.compile(
                _loose(prefix) + r"\s*" + number.group(0) + r"\s*" + _loose(suffix),
                re.IGNORECASE,
            )
            if not pattern.search(restored):
                missing.append(placeholder)
                continue
            # count=0：全部替换；函数式替换避免 ``\1``/``$`` 被当反向引用
            restored = pattern.sub(lambda match, word=target: _padded(match, word), restored)
        return re.sub(r"[ \t]{2,}", " ", restored).strip(), missing

    # ---- JSON -----------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps(self._terms, ensure_ascii=False, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, payload: str, *, style: str = DEFAULT_MARKER_STYLE) -> Glossary:
        """解析 JSON；非法/非对象一律得到空表（不抛异常）。"""
        try:
            raw = json.loads(payload or "{}")
        except (ValueError, TypeError):
            _LOGGER.warning("术语词表 JSON 解析失败，按空表处理")
            return cls({}, style=style)
        if not isinstance(raw, dict):
            _LOGGER.warning("术语词表顶层必须是对象，按空表处理")
            return cls({}, style=style)
        return cls(raw, style=style)

    def load(self, path: str | Path) -> bool:
        """从 JSON 文件载入；失败返回 False 且**不清空**现有词条。"""
        try:
            payload = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            _LOGGER.warning("术语词表读取失败：%s", path, exc_info=True)
            return False
        loaded = Glossary.from_json(payload, style=self._style)
        self._terms = loaded.terms
        return True

    def save(self, path: str | Path) -> Path:
        return write_text_atomic(path, self.to_json() + "\n")


# ---------------------------------------------------------------------------
# 结果模型
# ---------------------------------------------------------------------------
CUE_OK: str = "ok"
CUE_SUSPECT: str = "suspect"
CUE_FAILED: str = "failed"
CUE_SKIPPED: str = "skipped"
CUE_STATUSES: tuple[str, ...] = (CUE_OK, CUE_SUSPECT, CUE_FAILED, CUE_SKIPPED)


@dataclass(frozen=True)
class TranslatedCue:
    """一条字幕的原文 + 译文 + 判定。

    ``cue`` 是**原封不动**的原字幕（时间轴一个字节都没动），译文只放在
    ``text`` 里 —— 这就是"时间轴错位"这类最高危缺陷不可能发生的原因：
    写回时永远用 ``cue`` 的时间轴。
    """

    cue: SubtitleCue
    text: str
    status: str = CUE_OK
    degraded: bool = False

    @property
    def index(self) -> int:
        return self.cue.index

    @property
    def source_text(self) -> str:
        return self.cue.text

    @property
    def start_ms(self) -> int:
        return self.cue.start_ms

    @property
    def end_ms(self) -> int:
        return self.cue.end_ms

    def to_cue(self, *, text: str | None = None) -> SubtitleCue:
        return replace(self.cue, text=self.text if text is None else text)


@dataclass
class TranslationStats:
    """一次翻译的量化统计（基准脚本与 UI 都读它）。"""

    total: int = 0
    translated: int = 0
    degraded: int = 0
    failed: int = 0
    suspect: int = 0
    windows: int = 0
    retried: int = 0
    skipped: int = 0
    #: ``src="auto"`` 时**只判定一次**的源语言（空串 = 没判定出来 / 不是 auto）。
    #: 仅作后续窗口与校验的提示：判定结果不改变任何已经成功的译文。
    detected_src: str = ""
    #: 降级补译统计：``{后端名: 该后端补译成功的条目数}``。
    #: 只在 ``FallbackBackend`` 实际降级时非空（见 ``FallbackBackend.last_fallback``）。
    fallback_used: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "translated": self.translated,
            "degraded": self.degraded,
            "failed": self.failed,
            "suspect": self.suspect,
            "windows": self.windows,
            "retried": self.retried,
            "skipped": self.skipped,
            "detected_src": self.detected_src,
            "fallback_used": dict(self.fallback_used),
        }

    def summary(self) -> str:
        return (
            f"{self.translated}/{self.total} 条已译"
            f" · 可疑 {self.suspect} · 失败 {self.failed}"
            f" · 退化窗口 {self.degraded}/{self.windows} · 重试 {self.retried}"
        )


def build_bilingual_srt(items: "Sequence[object]", *, renumber: bool = False) -> str:
    """把「原文 + 译文」拼成**双语 SRT**（同一时间轴两行：原文在上、译文在下）。

    做成模块级函数（而不只是 ``TranslationResult`` 的方法）是因为
    **边译边挂的中间快照**走的是另一条路径，两条路径必须共用同一套拼接规则，
    否则会出现"中间态一行、最终产物两行"的跳变。

    兼容两种入参（实测两种都会出现）：
    * ``TranslatedCue``：有 ``.cue``（原时间轴）、``.text``（译文）、``.to_cue()``；
    * 裸 ``SubtitleCue``：``on_partial`` 退化路径会直接传原始 cue（此时译文==原文）。

    去重保证：译文为空或与原文相同时**只输出一行**（尚未译到的条目不会写两遍）。
    """
    out: list[SubtitleCue] = []
    for item in items:
        cue = getattr(item, "cue", None)
        if cue is None and hasattr(item, "index"):  # 裸 SubtitleCue
            cue = item
        source = str(getattr(item, "source_text", "") or "").strip()
        if not source:
            source = str(getattr(cue, "text", "") or "").strip()
        target = str(getattr(item, "text", "") or "").strip()
        body = f"{source}\n{target}" if (source and target and target != source) else (target or source)
        if cue is None:  # 没有时间轴就无法渲染，跳过而不是写空行
            continue
        to_cue = getattr(item, "to_cue", None)
        if callable(to_cue):
            try:
                out.append(to_cue(text=body))
                continue
            except TypeError:
                pass
        try:
            out.append(replace(cue, text=body))
        except (TypeError, AttributeError):
            _LOGGER.debug("双语渲染：cue 不可复制，退回单行", exc_info=True)
            out.append(cue)
    return build_srt(out, renumber=renumber)


@dataclass(frozen=True)
class TranslationResult:
    """流水线产出：**每条都带判定**，绝不把失败包装成成功。"""

    cues: tuple[TranslatedCue, ...] = ()
    stats: TranslationStats = field(default_factory=TranslationStats)
    warnings: tuple[str, ...] = ()
    src: str = "zh"
    dst: str = "en"
    backend: str = ""

    def __len__(self) -> int:
        return len(self.cues)

    @property
    def failed_cues(self) -> tuple[TranslatedCue, ...]:
        return tuple(cue for cue in self.cues if cue.status == CUE_FAILED)

    @property
    def suspect_cues(self) -> tuple[TranslatedCue, ...]:
        return tuple(cue for cue in self.cues if cue.status == CUE_SUSPECT)

    def pairs(self) -> list[tuple[str, str, str]]:
        """``(原文, 译文, 判定)`` 列表（预览表两列 + 标记列）。"""
        return [(cue.source_text, cue.text, cue.status) for cue in self.cues]

    def translated_cues(self) -> list[SubtitleCue]:
        """只要译文的字幕（时间轴来自原字幕）。"""
        return [cue.to_cue() for cue in self.cues]

    def to_srt(self, *, renumber: bool = False) -> str:
        return build_srt(self.translated_cues(), renumber=renumber)

    def bilingual_srt(self, *, renumber: bool = False) -> str:
        """双语 SRT：同一时间轴内"原文换行译文"（mpv 原样显示两行）。"""
        return build_bilingual_srt(self.cues, renumber=renumber)


# ---------------------------------------------------------------------------
# 选项 / 质量档位
# ---------------------------------------------------------------------------
MIN_WINDOW: int = 4
MAX_WINDOW: int = 16
MAX_CONTEXT_LINES: int = 2
MAX_RETRY: int = 3

#: 长度比异常的默认阈值（需求给的值：目标/源 > 3.0 或 < 0.2 记可疑）。
#: ⚠ 但中文信息密度高，中→英**正常**句子的长度比实测在 3.2~4.2
#: （见 ``docs/TRANSLATION_BENCHMARK.md``），直接套 3.0 会把正常译文全部标成
#: 可疑 —— 规则就失去了"抓垃圾输出"的作用。因此按语言对给修正值：
#: :data:`LENGTH_RATIO_BY_PAIR` 里有的语言对用表里的值，其余用 3.0。
SUSPECT_HIGH_DEFAULT: float = 3.0
SUSPECT_LOW_DEFAULT: float = 0.2
LENGTH_RATIO_BY_PAIR: dict[tuple[str, str], float] = {
    ("zh", "en"): 4.5,
    ("zh-cn", "en"): 4.5,
    ("zh-hans", "en"): 4.5,
    ("ja", "en"): 4.0,
    ("ko", "en"): 4.0,
}


def resolve_suspect_high(value: float | None, src: str, dst: str) -> float:
    """长度比上限：显式给了用显式值，否则按语言对取（缺省 3.0）。"""
    if value is not None:
        return max(1.0, float(value))
    key = ((src or "zh").strip().lower(), (dst or "en").strip().lower())
    return LENGTH_RATIO_BY_PAIR.get(key, SUSPECT_HIGH_DEFAULT)

QUALITY_FAST: str = "fast"
QUALITY_STANDARD: str = "standard"
QUALITY_FINE: str = "fine"
QUALITY_LEGACY: str = "legacy"
QUALITY_NAMES: tuple[str, ...] = (QUALITY_FAST, QUALITY_STANDARD, QUALITY_FINE, QUALITY_LEGACY)

QUALITY_LABELS: dict[str, str] = {
    QUALITY_FAST: "快速（窗口 4）",
    QUALITY_STANDARD: "标准（窗口 8 + 重试）",
    QUALITY_FINE: "精细（窗口 12 + 重试）",
    QUALITY_LEGACY: "逐句（旧行为，对照用）",
}

#: 档位 → 覆盖项。``fast`` 关重试（牺牲兜底换速度），其余保留重试。
QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    QUALITY_FAST: {"window": 4, "context_lines": 1, "retry": 0},
    QUALITY_STANDARD: {"window": 8, "context_lines": 1, "retry": 1},
    QUALITY_FINE: {"window": 12, "context_lines": 1, "retry": 1},
    QUALITY_LEGACY: {
        "window": 1,
        "context_lines": 0,
        "retry": 0,
        "use_context": False,
        "use_glossary": False,
        "validate": False,
    },
}


def _clamp(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    if isinstance(value, bool):
        return fallback
    return max(minimum, min(maximum, number))


@dataclass(frozen=True)
class TranslationOptions:
    """流水线开关（窗口 / 上下文 / 术语 / 校验 / 重试）。

    ``use_context=False`` 时完全走旧行为（无标识、无上下文、无术语、无校验），
    基准脚本的"优化前"一列就是它 —— 同一份代码两条通路，避免"两套实现各说各话"。
    """

    window: int = 8
    context_lines: int = 1
    use_context: bool = True
    use_glossary: bool = True
    validate: bool = True
    retry: int = 1
    #: ``None`` = 按语言对取（中→英 4.5，其余 3.0）；给数字则完全按给定值。
    suspect_high: float | None = None
    suspect_low: float = SUSPECT_LOW_DEFAULT
    marker_style: str = DEFAULT_MARKER_STYLE

    def __post_init__(self) -> None:
        lowest = MIN_WINDOW if self.use_context else 1
        object.__setattr__(self, "window", _clamp(self.window, lowest, MAX_WINDOW, 8))
        object.__setattr__(
            self, "context_lines", _clamp(self.context_lines, 0, MAX_CONTEXT_LINES, 1)
        )
        object.__setattr__(self, "retry", _clamp(self.retry, 0, MAX_RETRY, 1))
        if self.marker_style not in MARKER_STYLES:
            object.__setattr__(self, "marker_style", DEFAULT_MARKER_STYLE)
        if self.suspect_high is not None:
            try:
                high = float(self.suspect_high)
            except (TypeError, ValueError):
                high = SUSPECT_HIGH_DEFAULT
            object.__setattr__(self, "suspect_high", max(1.0, high))
        try:
            low = float(self.suspect_low)
        except (TypeError, ValueError):
            low = SUSPECT_LOW_DEFAULT
        object.__setattr__(self, "suspect_low", max(0.0, min(1.0, low)))

    def high_for(self, src: str, dst: str) -> float:
        """该语言对实际生效的长度比上限。"""
        return resolve_suspect_high(self.suspect_high, src, dst)

    @classmethod
    def for_quality(cls, quality: str) -> TranslationOptions:
        name = quality if quality in QUALITY_PRESETS else QUALITY_STANDARD
        return cls(**QUALITY_PRESETS[name])

    @classmethod
    def legacy(cls) -> TranslationOptions:
        return cls(**QUALITY_PRESETS[QUALITY_LEGACY])

    def describe(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "context_lines": self.context_lines,
            "use_context": self.use_context,
            "use_glossary": self.use_glossary,
            "validate": self.validate,
            "retry": self.retry,
            "marker_style": self.marker_style,
        }


# ---------------------------------------------------------------------------
# 上下文窗口
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Window:
    """一次请求覆盖的范围。

    ``target_*`` 是要写回译文的目标条（左闭右开），``line_*`` 是**实际发送**
    的范围（目标 + 前后各 ``context_lines`` 条上下文）。上下文条也翻译、
    也参与标识映射，但**不写回**。
    """

    target_start: int
    target_end: int
    line_start: int
    line_end: int

    @property
    def targets(self) -> range:
        return range(self.target_start, self.target_end)

    @property
    def lines(self) -> range:
        return range(self.line_start, self.line_end)

    def describe(self) -> dict[str, int]:
        return {
            "target_start": self.target_start,
            "target_end": self.target_end,
            "line_start": self.line_start,
            "line_end": self.line_end,
        }


def build_windows(count: int, window: int = 8, context_lines: int = 1) -> list[Window]:
    """把 ``count`` 条切成若干窗口，每个窗口带前后上下文。"""
    if count <= 0:
        return []
    size = max(1, int(window))
    pad = max(0, int(context_lines))
    windows: list[Window] = []
    for start in range(0, count, size):
        end = min(count, start + size)
        windows.append(
            Window(
                target_start=start,
                target_end=end,
                line_start=max(0, start - pad),
                line_end=min(count, end + pad),
            )
        )
    return windows


def format_window_request(texts: Sequence[str], ids: Sequence[int], style: str = DEFAULT_MARKER_STYLE) -> str:
    """把窗口拼成一次请求：**每行一个标识 + 一行文本**（不拼成一个长句）。

    标识用该条在整份字幕里的**全局** 1 基序号，跨窗口稳定、便于排查。
    """
    if len(texts) != len(ids):
        raise ValueError(f"标识数量({len(ids)})与文本数量({len(texts)})不一致")
    line_fmt, _ = _style_templates(style)
    return "\n".join(
        f"{line_fmt.format(i=int(identifier))} {str(text or '').strip()}".rstrip()
        for identifier, text in zip(ids, texts)
    )


def _leading_marker_regex(style: str = DEFAULT_MARKER_STYLE) -> re.Pattern[str]:
    """行首标识（含"重复标识被吃掉一个符号"的残片）。

    实测模型会写 ``@S6@S6@ 文本`` —— 两个标识共享同一个 ``@``，切段后第二份
    只剩 ``S6@``。这里构造的正则把开头的 ``@`` 变成可选，两种形态都能剥掉。
    """
    line_fmt, _ = _style_templates(style)
    prefix, suffix = line_fmt.split("{i}")
    optional = prefix[:1] if prefix[:1] == suffix[-1:] else ""
    head = prefix[len(optional) :] if optional else prefix
    return re.compile(
        (r"(?:" + re.escape(optional) + r"\s*)?" if optional else "")
        + _loose(head)
        + r"\s*(\d+)\s*"
        + _loose(suffix),
        re.IGNORECASE,
    )


def parse_window_response(
    text: str,
    expected_ids: Sequence[int],
    target_ids: Sequence[int],
    style: str = DEFAULT_MARKER_STYLE,
) -> dict[int, str] | None:
    """把模型输出按标识切回每条。

    校验（任何一条不过就返回 ``None``，调用方退化为逐条翻译）：

    1. **标识重复** → None
    2. 出现请求里没有的标识 → None（模型自己编了序号，不能信）
    3. **乱序**（后出现的标识在请求顺序里更靠前）→ None
    4. 目标条缺标识 → None（宁可退化，也不许错位写回）
    """
    raw = text or ""
    hits = [(match.start(), int(match.group(1))) for match in _marker_regex(style).finditer(raw)]
    if not hits:
        return None
    ids = [identifier for _start, identifier in hits]
    if len(set(ids)) != len(ids):
        return None
    allowed = list(expected_ids)
    if any(identifier not in allowed for identifier in ids):
        return None
    order = {identifier: position for position, identifier in enumerate(allowed)}
    positions = [order[identifier] for identifier in ids]
    if any(positions[k] > positions[k + 1] for k in range(len(positions) - 1)):
        return None
    if not set(int(t) for t in target_ids).issubset(set(ids)):
        return None

    pattern = _marker_regex(style)
    leading_pattern = _leading_marker_regex(style)
    segments: dict[int, str] = {}
    for index, (start, identifier) in enumerate(hits):
        end = hits[index + 1][0] if index + 1 < len(hits) else len(raw)
        chunk = raw[start:end]
        # 模型偶尔会把标识写两遍（实测 ``@S6@S6@ 文本``），把行首的标识全部剥掉
        while True:
            stripped = chunk.lstrip()
            leading = leading_pattern.match(stripped)
            if leading is None:
                break
            chunk = stripped[leading.end() :]
        segments[identifier] = re.sub(r"\s+", " ", chunk).strip()
    return segments


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
ProgressCallback = Callable[[int, int], None]
StopCallback = Callable[[], bool]
#: 增量回调：``(到目前为止的字幕快照, 已完成条数, 总条数)``。
#: 快照里**已译条目是译文、未译条目是原文**，时间轴逐字节复用原 cue。
PartialCallback = Callable[[list[SubtitleCue], int, int], None]


def _never_stop() -> bool:
    return False


# ---------------------------------------------------------------------------
# 源语言粗判定（``src="auto"`` 用一次，只作提示）
# ---------------------------------------------------------------------------
#: 判定用的字符区间：**只看字符范围，不做语言学分析**（零依赖、可解释、够快）。
_SCRIPT_RANGES: tuple[tuple[str, tuple[tuple[int, int], ...]], ...] = (
    # 日文假名（平假名 + 片假名）：出现即判日文 —— 日文必定混用假名，
    # 而纯汉字的日文与中文在字符层面无法区分（那种情况按中文处理）。
    ("kana", ((0x3040, 0x30FF),)),
    # 韩文谚文音节的字母
    ("hangul", ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7A3))),
    # CJK 汉字（基本区 + 扩展 A）
    ("han", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF))),
    # 西里尔字母（俄文/乌克兰文）
    ("cyrillic", ((0x0400, 0x04FF),)),
    # 阿拉伯字母
    ("arabic", ((0x0600, 0x06FF), (0x0750, 0x077F))),
    # 泰文
    ("thai", ((0x0E00, 0x0E7F),)),
)


def _script_counts(text: str) -> dict[str, int]:
    """统计各文字系统的字母数（标点/数字/空白不计入）。"""
    counts: dict[str, int] = {}
    for char in str(text or ""):
        code = ord(char)
        for script, ranges in _SCRIPT_RANGES:
            if any(low <= code <= high for low, high in ranges):
                counts[script] = counts.get(script, 0) + 1
                break
        else:
            if char.isalpha():
                counts["latin"] = counts.get("latin", 0) + 1
    return counts


def detect_source_language(texts: Sequence[str]) -> str:
    """极简源语言判定（给 ``src="auto"`` 用），返回语言码或 ``""``。

    判定顺序（先看"有排他性的文字系统"，再按占比猜）：

    1. 含假名 → ``ja``（日文必有假名；纯汉字日文无法与中文区分，按中文算）；
    2. 含谚文 → ``ko``；
    3. 泰文 / 阿拉伯文 / 西里尔字母占比 ≥ 20% → ``th`` / ``ar`` / ``ru``；
    4. 汉字占比 ≥ 25% → ``zh``；
    5. 拉丁字母占比 ≥ 50% → ``en``；
    6. 都不满足 → ``""``（**判定失败就留空，不瞎猜**）。

    ⚠ 这只是"字符范围"级的粗判，不保证准确（法语/德语一样会被判成 ``en``）。
    它的唯一用途是给**后续窗口**一个源语言提示 + 让长度比校验有依据，
    **绝不回改已经成功的译文**。
    """
    joined = "\n".join(str(text or "") for text in texts)
    counts = _script_counts(joined)
    total = sum(counts.values())
    if total <= 0:
        return ""
    if counts.get("kana", 0) > 0:
        return "ja"
    if counts.get("hangul", 0) > 0:
        return "ko"
    for script, code in (("thai", "th"), ("arabic", "ar"), ("cyrillic", "ru")):
        if counts.get(script, 0) / total >= 0.2:
            return code
    if counts.get("han", 0) / total >= 0.25:
        return "zh"
    if counts.get("latin", 0) / total >= 0.5:
        return "en"
    return ""


def flatten_text(text: str) -> str:
    """把多行字幕压成一行再送去翻译。

    多行字幕很常见（``第一行\\n第二行``），而请求格式是"一行一条"，
    直接带 ``\\n`` 会把行标识挤到行中间、让整个窗口映射失败。
    译文按单行返回是有意为之：双语/译文 SRT 里原文仍按原样保留。
    """
    return re.sub(r"\s*\r?\n\s*", " ", str(text or "")).strip()


def list_available_pairs(models_root: Path | None = None) -> tuple[str, ...]:
    """列出本地已装的语言包目录名（Argos 命名为 ``源_目标``，如 ``zh_en``）。

    用于在"你要的方向没装"时，直接告诉用户**到底装了哪些**，
    而不是让他自己翻目录（实测用户被 68 条失败淹没，根本没线索）。
    """
    from app.services.player.translate_backend import find_translate_models_dir

    root = models_root or find_translate_models_dir()
    if root is None or not Path(root).is_dir():
        return ()
    pairs: list[str] = []
    for child in sorted(Path(root).iterdir()):
        if not child.is_dir():
            continue
        # 只认结构完整的包，避免把半截目录算成可用
        if (child / "model" / "model.bin").is_file() and (child / "sentencepiece.model").is_file():
            pairs.append(child.name)
    return tuple(pairs)


def _pair_label(code: str) -> str:
    """把 ``zh`` / ``en`` 之类变成中文语言名，便于读错误信息。"""
    return {"zh": "中文", "en": "英语", "ja": "日语", "ko": "韩语", "fr": "法语",
            "de": "德语", "es": "西班牙语", "ru": "俄语"}.get(code, code)


#: 本地引擎名（这些必须靠 ``<src>_<dst>`` 语言包，不能把 auto 直接丢给它们）
_LOCAL_BACKEND_NAMES: frozenset[str] = frozenset(
    {
        "argos",
        "argos-subprocess",
        "opus",
        "opus-subprocess",
        "whisper",
    }
)


def _engine_is_local(backend: object) -> bool:
    """后端是否为**本地**引擎（argos / opus / whisper）。"""
    return str(getattr(backend, "name", "")).strip().lower() in _LOCAL_BACKEND_NAMES


def _is_auto_source(src: str | None) -> bool:
    """``src`` 是否为「自动识别」。多处需要判断，收敛成一个函数避免大小写/空白不一致。"""
    return str(src or "").strip().lower() == "auto"


def _require_pair(backend: Any, src: str, dst: str) -> None:
    """校验"用户选的这个方向"到底有没有语言包，没有就立刻抛可读错误。

    为什么必须单独校验：``select_backend()`` 只按默认 ``zh→en`` 探测；
    用户把方向改成 ``en→zh`` 时，整条链会一路跑到底——每个窗口都翻译失败、
    每次失败都退化重试，最后报"68 条失败 / 9 个窗口标识映射失败"，
    **一句都没提"语言包没装"**。这是实测到的真实误导。
    """
    probe = getattr(backend, "probe", None)
    if probe is None:
        return
    try:
        availability = probe(src, dst)
    except Exception:  # noqa: BLE001 - 探测失败不应掩盖主流程
        return
    if getattr(availability, "available", True):
        return

    wanted = f"{_pair_label(src)}→{_pair_label(dst)}（{src}_{dst}）"
    installed = list_available_pairs()
    if installed:
        have = "、".join(installed)
        hint = (
            f"当前已安装的语言包只有：{have}。"
            f"要翻译 {_pair_label(src)}→{_pair_label(dst)}，请安装 {src}_{dst} 语言包；"
            f"或者把面板上的源/目标语言改成已安装的方向。"
        )
    else:
        hint = "本机还没有安装任何文本翻译语言包，请先在 设置 → AI 字幕 里安装。"
    raise TranslateUnavailable(
        f"未安装 {wanted} 的翻译语言包。{hint}"
        f"（探测详情：{getattr(availability, 'reason', '') or '不可用'}）"
    )


def _require_opus_pair(backend: Any, src: str, dst: str) -> None:
    """opus 语言对校验（沿用 :func:`_require_pair` 的"一次说清"模式）。

    为什么不复用 ``_require_pair``：它内部的 ``list_available_pairs()`` 只认
    Argos 的 ``zh_en`` 布局，拿它给 opus 报错会**列出错误的清单**——用户装了
    ``opus_en_zh`` 却被提示"未安装任何语言包"，比不说更糟。
    """
    probe = getattr(backend, "probe", None)
    if probe is None:
        return
    try:
        availability = probe(src, dst)
    except Exception:  # noqa: BLE001 - 探测失败不应掩盖主流程
        return
    if getattr(availability, "available", True):
        return

    wanted = f"{_pair_label(src)}→{_pair_label(dst)}（opus_{src}_{dst}）"
    installed = installed_opus_pairs()
    if installed:
        hint = (
            f"本机已安装的 opus 模型只有：{'、'.join(installed)}。"
            f"要翻译 {_pair_label(src)}→{_pair_label(dst)}，"
            f"请把 opus-mt（CT2）模型放到 models/translate/opus_{src}_{dst}；"
            f"或者把面板上的源/目标语言改成已安装的方向。"
        )
    else:
        hint = (
            "本机还没有安装任何 opus 模型，"
            f"请把 opus-mt（CT2）模型放到 models/translate/opus_{src}_{dst}。"
        )
    raise TranslateUnavailable(
        f"opus 本地模型不可用于 {wanted}。{hint}"
        f"（探测详情：{getattr(availability, 'reason', '') or '不可用'}）"
    )


def _require_api_ready(backend: Any, src: str, dst: str) -> None:
    """在线 API 的可用性校验：**没有语言包概念**，缺的是 Key / 连通性 / 模型名。

    沿用 ``_require_pair`` 的"一次说清"原则：不可用时直接把 ``probe`` 的精确原因
    （401 → Key 无效、连不上 → 连接错误、模型不存在 → 带模型名）抛给调用方，
    而不是让它跑完整份字幕、最后只报"68 条失败"。
    """
    probe = getattr(backend, "probe", None)
    if probe is None:
        return
    try:
        availability = probe(src, dst)
    except Exception:  # noqa: BLE001
        return
    if getattr(availability, "available", True):
        return

    reason = getattr(availability, "reason", "") or "不可用"
    raise TranslateUnavailable(
        f"在线 API 后端不可用（{_pair_label(src)}→{_pair_label(dst)}）：{reason}。"
        "在线 API 不需要本地语言包，但需要可用的 Base URL、API Key 与模型名，"
        "请到 设置 → 翻译 API 检查。"
    )


class TranslationService:
    """上下文/术语/校验一体的翻译服务（**零 Qt**，可在 AI 运行时或主进程里跑）。"""

    def __init__(
        self,
        backend: TranslateBackend,
        *,
        glossary: Glossary | Mapping[str, Any] | None = None,
        options: TranslationOptions | None = None,
        src: str = "zh",
        dst: str = "en",
    ) -> None:
        self._backend = backend
        if isinstance(glossary, Glossary):
            self._glossary = glossary
        else:
            self._glossary = Glossary(glossary)
        self._options = options or TranslationOptions()
        self._src = src
        self._dst = dst

    # ---- 构造 / 描述 ----------------------------------------------------
    @classmethod
    def create(
        cls,
        *,
        backend: str = "auto",
        models_root: Path | None = None,
        config: object = None,
        glossary: Glossary | Mapping[str, Any] | None = None,
        options: TranslationOptions | None = None,
        src: str = "zh",
        dst: str = "en",
    ) -> TranslationService:
        """按 :func:`select_backend` 选择引擎并建服务。

        Raises:
            TranslateUnavailable: argos 不可用（缺模型/缺依赖/不支持该语言对）
                时抛出**可读**错误，绝不静默降级成"什么都没翻"。
        """
        selection = select_backend(config if config is not None else backend, models_root=models_root)
        # ── src="auto"（自动识别源语言）────────────────────────────────────
        #    1.3.0 起**本地引擎也支持 auto**：源语言在 ``translate_cues`` 里用本地
        #    启发式（字符范围）先判定一次，再据此选 ``<src>_<dst>`` 语言包。
        #    之前这里直接拒绝，导致默认设置（auto + argos）下一键翻译开箱即报错。
        #    所以这里**只跳过语言对校验**，真正的校验推迟到判出语言之后。
        if str(src or "").strip().lower() == "auto" and selection.backend not in API_BACKEND_NAMES:
            if selection.backend == BACKEND_WHISPER:
                raise TranslateUnavailable(
                    "Whisper 只能翻译音频（task='translate'），不能翻译文本字幕。"
                    f"请改用 Argos：{MSG_NO_MODEL}。"
                )
            _LOGGER.debug(
                "源语言 auto + 本地引擎 %s：语言对校验推迟到判定源语言之后", selection.backend
            )
        if selection.backend == BACKEND_WHISPER:
            raise TranslateUnavailable(
                "Whisper 只能翻译音频（task='translate'），不能翻译文本字幕。"
                f"请改用 Argos：{MSG_NO_MODEL}。"
                + (f"回退链：{'；'.join(selection.notes)}" if selection.notes else "")
            )
        # ── 在线 API：**主进程直接跑**（纯标准库 HTTP，不需要子进程）─────────────
        #    术语保护/还原、窗口切分、校验与退化仍全部在主进程完成，只是把
        #    「窗口文本 → 译文」这一步换成一次 HTTPS 调用。
        if selection.backend in API_BACKEND_NAMES or selection.backend == BACKEND_API:
            # config 为 None 时 ApiTranslateBackend 用默认值（本机网关 + 空 Key），
            # probe 会明确报"未配置 API Key"，不会被当成可用。
            api_backend = ApiTranslateBackend(config)
            # 语言对/可用性一次校验：401 → Key 无效，连不上 → 连接错误，模型不存在 → 带模型名。
            try:
                _require_api_ready(api_backend, src, dst)
            except TranslateUnavailable as exc:
                # 启动期 API 不可用（断网 / Key 错 / 网关没开）是最常见的情况。
                # 1.3.0：若开启了「失败自动降级」，不要在这里直接失败，
                # 而是退到本地备选——否则用户设置的降级开关在最常见的场景下等于没生效。
                # 方向只能是「在线 → 本地」，**不允许**反向，所以这一步不涉及隐私外发。
                backup = None
                enabled, _allow_online = fallback_settings_from_config(config)
                # 只有**连不上**这类环境性失败才降级。
                # 401（Key 无效）/ 模型不存在 / 未配置 Key 属于**配置错误**：
                # 静默改用本地引擎会把"你 Key 填错了"掩盖成"能跑但质量变差"，
                # 用户永远发现不了。这类必须原样抛给用户。
                transient = "连不上" in str(exc) or "连接" in str(exc)
                if enabled and transient:
                    backup = cls._local_backup(api_backend, models_root, src, dst)
                if not backup:
                    raise
                _LOGGER.warning("在线 API 不可用，按设置降级到本地：%s", exc)
                return cls._compose(
                    backup,
                    glossary=glossary,
                    options=options,
                    src=src,
                    dst=dst,
                    config=config,
                    models_root=models_root,
                )
            return cls._compose(
                api_backend,
                glossary=glossary,
                options=options,
                src=src,
                dst=dst,
                config=config,
                models_root=models_root,
            )
        # ── 本地 opus-mt：主进程没有 ctranslate2 → 与 argos 一样交给子进程 ──────
        if selection.backend in (BACKEND_OPUS, BACKEND_OPUS_SUBPROCESS):
            if not selection.availability.available:
                notes = "；".join(selection.notes)
                raise TranslateUnavailable(
                    "opus 本地翻译不可用："
                    f"{selection.availability.reason or '原因未知'}"
                    + (f"；回退链：{notes}" if notes else "")
                )
            if selection.backend == BACKEND_OPUS_SUBPROCESS:
                opus_backend: TranslateBackend = SubprocessOpusBackend(models_root)
            else:
                opus_backend = OpusMtBackend(models_root)
            if not _is_auto_source(src):
                _require_opus_pair(opus_backend, src, dst)
            return cls._compose(
                opus_backend,
                glossary=glossary,
                options=options,
                src=src,
                dst=dst,
                config=config,
                models_root=models_root,
            )
        if selection.backend == BACKEND_ARGOS_SUBPROCESS and selection.availability.available:
            # ★ 语言对必须在这里显式校验：``select_backend`` 只按默认 zh→en 探测，
            #   用户选 en→zh 时会一路跑到"每条都失败"（实测 68/68 失败、
            #   9/9 窗口退化，而报错里一句都没提"语言包缺失"）。
            #   ``src="auto"`` 时跳过：源语言还没判出来（在 translate_cues 里判）。
            if not _is_auto_source(src):
                _require_pair(SubprocessTranslationBackend(models_root), src, dst)
            # 打包态常态：主进程没有 ctranslate2，翻译交给 AI 运行时子进程。
            # 术语保护/还原、窗口切分、校验与退化仍**全部在主进程**完成。
            backend_impl: TranslateBackend = SubprocessTranslationBackend(models_root)
            return cls._compose(
                backend_impl,
                glossary=glossary,
                options=options,
                src=src,
                dst=dst,
                config=config,
                models_root=models_root,
            )
        if selection.backend != BACKEND_ARGOS or not selection.availability.available:
            notes = "；".join(selection.notes)
            detail = notes or selection.availability.reason
            raise TranslateUnavailable(
                f"{MSG_NO_MODEL}。当前选中后端：{selection.backend}"
                f"（{selection.availability.reason or '不可用'}）"
                + (f"；回退链：{detail}" if detail else "")
            )
        argos = ArgosBackend(models_root)
        resolved = argos.models_root()
        if not _is_auto_source(src):
            _require_pair(ArgosBackend(resolved), src, dst)
        return cls._compose(
            ArgosBackend(resolved),
            glossary=glossary,
            options=options,
            src=src,
            dst=dst,
            config=config,
            models_root=models_root,
        )

    @classmethod
    def _compose(
        cls,
        primary: TranslateBackend,
        *,
        glossary: Glossary | Mapping[str, Any] | None = None,
        options: TranslationOptions | None = None,
        src: str = "zh",
        dst: str = "en",
        config: object = None,
        models_root: Path | None = None,
    ) -> TranslationService:
        """把"首选后端"（可能在前面加一层降级链）装成服务。

        读两个设置键（见 ``translate_backend.fallback_settings_from_config``）：

        * ``translate_fallback_enabled``（默认 **True**）：首选后端整批失败时，
          自动降级到本地备选后端，而不是让整份字幕失败；
        * ``translate_fallback_allow_online``（默认 **False**）：本地后端失败后
          **不允许**改用在线 API（默认不外发字幕内容）。

        设计取舍（都写在这里，免得后人猜）：

        * **首选仍是设置里的 ``translate_engine``**，备选只是"救命"，不抢首选；
        * 备选后端**必须探测通过才进链**：把不可用的后端塞进链里，只会让每个
          窗口先白跑一次子进程/导入再退回，纯浪费；
        * 备选只能是**本地**后端（``api → opus → argos`` 方向），
          这样"降级"永远不会把字幕外发；
        * 链长仍为 1 时**不包** ``FallbackBackend``：保持 1.2.0 的单后端形态。
        """
        enabled, allow_online = fallback_settings_from_config(config)
        if not enabled or isinstance(primary, FallbackBackend):
            return cls(primary, glossary=glossary, options=options, src=src, dst=dst)
        backup = cls._local_backup(primary, models_root, src, dst)
        if backup is None:
            return cls(primary, glossary=glossary, options=options, src=src, dst=dst)
        chain: list[TranslateBackend] = [primary, backup]
        return cls(
            FallbackBackend(chain, allow_online_from_local=allow_online),
            glossary=glossary,
            options=options,
            src=src,
            dst=dst,
        )

    @classmethod
    def _local_backup(
        cls,
        primary: TranslateBackend,
        models_root: Path | None,
        src: str,
        dst: str,
    ) -> TranslateBackend | None:
        """给首选后端配一个可用的**本地**备选；没有就返回 ``None``（不进链）。

        首选是本地 argos → 备选本地 opus-mt（质量更好但体积大，装了才用）；
        首选是在线 API → 备选本地 argos（打包态常态：走 AI 运行时子进程）。
        探测按用户要的语言对来，探不通就当没有 —— 免得 "备选" 反而让失败变慢。
        """
        name = str(getattr(primary, "name", "")).strip().lower()
        probe_src, probe_dst = src, dst
        if str(src or "").strip().lower() == "auto":
            # auto 没有具体语言对可探，用默认方向探"本机有没有能用的离线引擎"
            probe_src, probe_dst = "zh", "en"
        if name in (BACKEND_ARGOS, BACKEND_ARGOS_SUBPROCESS):
            candidates: list[TranslateBackend] = [
                SubprocessOpusBackend(models_root),
                OpusMtBackend(models_root),
            ]
        elif name in API_BACKEND_NAMES:
            candidates = [
                SubprocessTranslationBackend(models_root),
                ArgosBackend(models_root),
            ]
        else:
            return None
        for candidate in candidates:
            try:
                availability = candidate.probe(probe_src, probe_dst)
            except Exception as exc:  # noqa: BLE001 - 探测失败就当不可用
                _LOGGER.debug("探测备选后端失败（跳过）：%s", exc)
                continue
            if bool(getattr(availability, "available", False)):
                _LOGGER.debug("降级备选后端：%s（%s）", getattr(candidate, "name", "?"),
                              getattr(availability, "reason", ""))
                return candidate
        return None

    @property
    def backend(self) -> TranslateBackend:
        """**首选**后端（``translate_engine`` 选出来的那个）。

        降级开启时真正执行翻译的是 :attr:`effective_backend`（``FallbackBackend``
        包了一层）；这里仍返回首选，是为了让 UI/日志显示"用户配置的是哪个引擎"
        ——与 1.2.0 的语义一致，也让"实际动用了哪些降级后端"从
        ``stats.fallback_used`` 读，而不是把名字换成 ``fallback`` 后就查不到了。
        """
        return getattr(self._backend, "primary", self._backend)

    @property
    def effective_backend(self) -> TranslateBackend:
        """实际执行翻译的后端（可能是 :class:`FallbackBackend`）。"""
        return self._backend

    @property
    def backend_name(self) -> str:
        return str(getattr(self.backend, "name", "unknown"))

    @property
    def glossary(self) -> Glossary:
        return self._glossary

    @property
    def options(self) -> TranslationOptions:
        return self._options

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "backend": self.backend_name,
            "src": self._src,
            "dst": self._dst,
            "glossary_terms": len(self._glossary),
            **self._options.describe(),
        }
        describer = getattr(self._backend, "describe", None)
        if isinstance(self._backend, FallbackBackend) and callable(describer):
            info["fallback"] = describer()
        return info

    # ---- 主入口 ---------------------------------------------------------
    def translate_cues(
        self,
        cues: Sequence[SubtitleCue],
        src: str | None = None,
        dst: str | None = None,
        on_progress: ProgressCallback | None = None,
        should_stop: StopCallback | None = None,
        on_partial: PartialCallback | None = None,
    ) -> TranslationResult:
        """翻译整份字幕，返回逐条判定结果（时间轴原样保留）。

        Args:
            on_progress: ``(done, total)``，每窗口一次 + 结尾一次。
            on_partial: ``(字幕快照, done, total)``，**每个窗口翻译完**调一次，
                用于"边译边挂"（把已有译文先挂到播放器上，用户不用干等整份译完）。
                快照里已译条目是译文、未译条目是**原文**，时间轴逐字节复用原 cue。
                回调抛异常**不影响翻译主流程**（只记 debug）。
        """
        requested_src = src or self._src
        #: 实际用于请求/校验的源语言。``auto`` 时会在**第一个窗口译完后**被判定
        #: 结果替换一次（只判一次，后续窗口都按它走），避免每个窗口各自猜。
        source_lang = requested_src
        target_lang = dst or self._dst
        stop = should_stop or _never_stop
        cue_list = list(cues)
        total = len(cue_list)
        stats = TranslationStats(total=total)
        warnings: list[str] = []
        if not cue_list:
            return TranslationResult(
                (), stats, (), src=source_lang, dst=target_lang, backend=self.backend_name
            )

        opts = self._options
        # 0) 多行字幕压成一行（否则行标识会被换行挤乱，整个窗口映射失败）
        sources = [flatten_text(cue.text) for cue in cue_list]
        # 1.3.0：``src="auto"`` 的源语言**在开跑前**用本地启发式判定一次（不联网、零成本）。
        # 为什么提前判：本地引擎（argos/opus）必须靠 ``<src>_<dst>`` 选语言包，
        # 不先判出语言就没法选包；同时也能让"源==目标"的跳过在发请求前就生效。
        # 判不出来时：本地引擎给出可读错误；在线 API 保留原行为（交给模型自己判断）。
        if _is_auto_source(requested_src):
            detected_now = detect_source_language(sources)
            if detected_now:
                source_lang = detected_now
                stats.detected_src = detected_now
            elif _engine_is_local(self._backend):
                raise TranslateUnavailable(
                    "源语言是「自动识别」，但没能从字幕内容判断出具体语言。"
                    "本地引擎需要语言包，请手动指定源语言（例如 zh / en / ja），"
                    "或把翻译引擎改成在线 API。"
                )
        # 1) 术语保护（只对非空行）
        protected = [
            self._protect(source) if (opts.use_glossary and source) else ProtectedText(source)
            for source in sources
        ]
        texts = [item.text for item in protected]

        # 1.5) 源语言 == 目标语言 → 直接跳过，不调后端
        #    为什么必须有这一步：``translate_src`` 默认已是 ``auto``、``translate_dst`` 默认 ``zh``，
        #    所以**中文视频走默认设置**必然命中"zh → zh"。不拦的话模型会把原文吐回来，
        #    而流水线按"译文==原文"判 failed —— 实测 3 条里 2 条显示"失败"，
        #    用户会以为功能坏了（这不是失败，是无事可做）。
        same_language_src = source_lang
        if same_language_src and same_language_src == target_lang:
            stats.detected_src = same_language_src if requested_src == "auto" else stats.detected_src
            stats.skipped = total
            warnings.append(
                f"源语言与目标语言相同（{_pair_label(same_language_src)}），已跳过翻译；"
                "如需译成别的语言，请在设置里改目标语言"
            )
            skipped_cues = [
                TranslatedCue(cue=cue, text=cue.text, status=CUE_SKIPPED, degraded=False)
                for cue in cue_list
            ]
            # 快照：一条都没译，但都"处理过"了（skipped），不是失败
            if on_partial is not None:
                try:
                    on_partial(list(skipped_cues), total, total)
                except Exception:  # noqa: BLE001 - 快照失败不影响主流程
                    pass
            return TranslationResult(
                tuple(skipped_cues),
                stats,
                tuple(warnings),
                src=same_language_src,
                dst=target_lang,
                backend=self.backend_name,
            )

        # 2) 翻译（带上下文窗口 / 旧行为两条通路）
        translated_map: dict[int, str] = {}
        degraded_positions: set[int] = set()
        cancelled = False
        if opts.use_context:
            for window in build_windows(total, opts.window, opts.context_lines):
                if stop():
                    cancelled = True
                    break
                stats.windows += 1
                mapping = self._translate_window(texts, window, source_lang, target_lang)
                if mapping is None:
                    stats.degraded += 1
                    degraded_positions.update(window.targets)
                    warnings.append(
                        f"窗口 {window.target_start + 1}-{window.target_end} 标识映射失败"
                        "（缺条/重复/乱序），已退化为逐条翻译"
                    )
                    mapping = self._translate_some(texts, list(window.targets), source_lang, target_lang)
                translated_map.update(mapping)
                if on_progress is not None:
                    on_progress(window.target_end, total)
                # ── src="auto"：**只判定一次**（拿到第一批译文之后），
                #    判定结果只作用于后续窗口的请求与校验，不回改已译条目。
                source_lang = self._resolve_auto_source(
                    source_lang, sources[: window.target_end], stats
                )
                # ── 边译边挂：把"到目前为止"的字幕挂给订阅方（不影响主流程）
                self._emit_partial(
                    on_partial, cue_list, translated_map, protected,
                    window.target_end, total,
                )
        else:
            if stop():
                cancelled = True
            else:
                stats.windows = 1
                translated_map.update(self._translate_some(texts, list(range(total)), source_lang, target_lang))
                if on_progress is not None:
                    on_progress(total, total)
                source_lang = self._resolve_auto_source(source_lang, sources, stats)
                self._emit_partial(on_partial, cue_list, translated_map, protected, total, total)

        # 3) 还原术语 + 校验
        finals: list[str] = [cue.text for cue in cue_list]
        statuses: list[str] = [CUE_SKIPPED] * total
        for position, cue in enumerate(cue_list):
            if cancelled and position not in translated_map:
                statuses[position] = CUE_SKIPPED
                continue
            candidate = translated_map.get(position, "")
            # 术语还原 + "未译出退回原文"走**同一个** helper（on_partial 的快照也用它），
            # 两条通路因此不可能给出不同的术语还原结果 —— 只有一份逻辑，不会分叉。
            candidate, missing = self._restore_cue_text(position, cue, candidate, protected)
            if missing:
                for placeholder in missing:
                    warnings.append(
                        f"第 {cue.index} 条术语占位符 {placeholder} 丢失，已重译该条（术语可能未生效）"
                    )
                retry = self._translate_some([sources[position]], [0], source_lang, target_lang).get(0, "")
                stats.retried += 1
                if retry:
                    candidate = retry
            if not sources[position]:
                finals[position] = cue.text
                statuses[position] = CUE_OK
                continue
            status = self._classify(sources[position], candidate, source_lang, target_lang) if opts.validate else (
                CUE_OK if candidate.strip() else CUE_FAILED
            )
            finals[position] = candidate if candidate.strip() else cue.text
            statuses[position] = status

        # 4) 失败条目单条重试
        if opts.retry > 0:
            for position, cue in enumerate(cue_list):
                if statuses[position] != CUE_FAILED or stop():
                    continue
                if not sources[position]:
                    continue
                protected_single = (
                    self._protect(sources[position]) if opts.use_glossary else ProtectedText(sources[position])
                )
                stats.retried += 1
                retry_map = self._translate_some([protected_single.text], [0], source_lang, target_lang)
                retry_text = retry_map.get(0, "")
                if opts.use_glossary and retry_text:
                    retry_text, _missing = self._glossary.restore(retry_text, protected_single.placeholders)
                if not retry_text.strip():
                    continue
                status = (
                    self._classify(sources[position], retry_text, source_lang, target_lang)
                    if opts.validate
                    else CUE_OK
                )
                if status != CUE_FAILED:
                    finals[position] = retry_text
                    statuses[position] = status

        # 5) 连续重复译文 → suspect（不砍内容，只标记）
        if opts.validate:
            previous = ""
            for position in range(total):
                current = finals[position].strip().lower()
                if (
                    current
                    and previous
                    and current == previous
                    and statuses[position] == CUE_OK
                    and cue_list[position].text.strip()
                ):
                    statuses[position] = CUE_SUSPECT
                    warnings.append(f"第 {cue_list[position].index} 条与上一条译文完全相同，已标记可疑")
                previous = current

        # 6) 统计 + 组装
        result_cues: list[TranslatedCue] = []
        for position, cue in enumerate(cue_list):
            status = statuses[position]
            if status == CUE_FAILED:
                stats.failed += 1
            elif status == CUE_SUSPECT:
                stats.suspect += 1
                stats.translated += 1
            elif status == CUE_SKIPPED:
                stats.skipped += 1
            else:
                stats.translated += 1
            result_cues.append(
                TranslatedCue(
                    cue=cue,
                    text=finals[position],
                    status=status,
                    degraded=position in degraded_positions,
                )
            )
        if cancelled:
            warnings.append("翻译被中止，未处理的条目保持原文并标记 skipped")
        if stats.degraded:
            warnings.insert(
                0, f"{stats.degraded} 个窗口标识映射失败已逐条兜底（没有错位写回时间轴）"
            )
        # 7) 降级统计回填（只有真正发生降级时非空；单后端时恒为空 dict）
        stats.fallback_used = self._fallback_counts()
        if on_progress is not None:
            on_progress(total, total)
        return TranslationResult(
            tuple(result_cues),
            stats,
            tuple(warnings),
            src=source_lang,
            dst=target_lang,
            backend=self.backend_name,
        )

    # ---- 内部 -----------------------------------------------------------
    def _protect(self, text: str) -> ProtectedText:
        return self._glossary.protect(text) if self._glossary else ProtectedText(text)

    # ---- 术语还原（唯一实现，finalize 与 on_partial 共用）---------------
    def _restore_cue_text(
        self,
        position: int,
        cue: SubtitleCue,
        candidate: str,
        protected: Sequence[ProtectedText],
    ) -> tuple[str, list[str]]:
        """把后端返回的原始译文变成"这一条该显示的文本"。

        Returns:
            ``(文本, 丢失的术语占位符)``。文本为空（没译出来）时**退回该条原文**
            —— 绝不留空、绝不编造。

        这是"还原术语"的**唯一实现**：第 3 步 finalize 与增量回调的快照
        (:meth:`_partial_cues`) 都调它，所以两条通路对同一条字幕给出的
        术语还原结果必定一致（想加规则只改这一处，不会出现两套逻辑各说各话）。
        """
        text = str(candidate or "")
        missing: list[str] = []
        if self._options.use_glossary and text:
            text, missing = self._glossary.restore(text, protected[position].placeholders)
        if not text.strip():
            return cue.text, missing
        return text, missing

    def _partial_cues(
        self,
        cue_list: Sequence[SubtitleCue],
        translated_map: Mapping[int, str],
        protected: Sequence[ProtectedText],
    ) -> list[SubtitleCue]:
        """构造"到目前为此"的字幕快照（边译边挂用）。

        * 已译条目 = 译文（术语已还原）；未译条目 = **原文**（不留空、不编造）；
        * 时间轴/时间轴行/序号一律来自原 cue —— 只 ``replace(text=...)``，
          时间轴一个字节都不动；未译条目直接返回**原对象**。
        * 最终结果仍以第 3 步 finalize 为准，这里只是"进度快照"。
        """
        snapshot: list[SubtitleCue] = []
        for position, cue in enumerate(cue_list):
            if position not in translated_map:
                snapshot.append(cue)  # 未译：原样给出原文（时间轴零改动）
                continue
            text, _missing = self._restore_cue_text(
                position, cue, translated_map[position], protected
            )
            snapshot.append(cue if text == cue.text else replace(cue, text=text))
        return snapshot

    def _emit_partial(
        self,
        callback: PartialCallback | None,
        cue_list: Sequence[SubtitleCue],
        translated_map: Mapping[int, str],
        protected: Sequence[ProtectedText],
        done: int,
        total: int,
    ) -> None:
        """调用增量回调；**回调抛异常绝不影响主流程**（只记 debug）。"""
        if callback is None:
            return
        try:
            callback(self._partial_cues(cue_list, translated_map, protected), done, total)
        except Exception as exc:  # noqa: BLE001 - 订阅方（UI/播放器）出错不得打断翻译
            _LOGGER.debug("on_partial 回调异常（已忽略，不影响翻译）：%s", exc)

    def _resolve_auto_source(
        self,
        source_lang: str,
        texts: Sequence[str],
        stats: TranslationStats,
    ) -> str:
        """``src="auto"`` 时**只判定一次**源语言，返回后续窗口该用的源语言。

        判出来的语言写进 ``stats.detected_src``，从此本次翻译的后续请求/校验都用它
        （不让每个窗口各自猜，否则同一份字幕会被当成不同语言）。
        判定不出来就保持 ``auto`` 并留空 ``detected_src``（不瞎猜）。
        """
        if str(source_lang or "").strip().lower() != "auto":
            return source_lang
        if stats.detected_src:
            return stats.detected_src  # 已经判定过，不再重复
        detected = detect_source_language(texts)
        if not detected:
            return source_lang
        stats.detected_src = detected
        return detected

    def _fallback_counts(self) -> dict[str, int]:
        """从 ``FallbackBackend.last_fallback`` 回填 ``stats.fallback_used``。"""
        raw = getattr(self._backend, "last_fallback", None)
        if not isinstance(raw, dict):
            return {}
        counts: dict[str, int] = {}
        for key, value in raw.items():
            try:
                counts[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return counts

    def _translate_window(
        self, texts: Sequence[str], window: Window, src: str, dst: str
    ) -> dict[int, str] | None:
        """翻译一个窗口，返回 ``{0 基位置: 译文}``；映射失败返回 ``None``。"""
        line_positions = list(window.lines)
        ids = [position + 1 for position in line_positions]
        payload = format_window_request(
            [texts[position] for position in line_positions], ids, self._options.marker_style
        )
        try:
            outputs = self._backend.translate([payload], src=src, dst=dst)
        except Exception as exc:  # noqa: BLE001 - 单窗口失败只影响该窗口
            _LOGGER.warning("窗口翻译失败，转逐条兜底：%s", exc)
            return None
        if len(outputs) != 1:
            _LOGGER.warning("窗口翻译返回条数异常：%d", len(outputs))
            return None
        target_ids = [position + 1 for position in window.targets]
        segments = parse_window_response(outputs[0], ids, target_ids, self._options.marker_style)
        if segments is None:
            return None
        # 标识是 1 基全局序号 → 换回 0 基位置，**这一步错了就是整份字幕错位**
        id_to_position = dict(zip(ids, line_positions))
        return {
            id_to_position[identifier]: text
            for identifier, text in segments.items()
            if identifier in id_to_position
        }

    def _translate_some(
        self, texts: Sequence[str], positions: Sequence[int], src: str, dst: str
    ) -> dict[int, str]:
        """对指定位置逐条翻译（无标识、无上下文）——退化与重试用它。"""
        wanted = [position for position in positions if 0 <= position < len(texts)]
        if not wanted:
            return {}
        items = [str(texts[position] or "") for position in wanted]
        if not any(item.strip() for item in items):
            return {}
        try:
            outputs = self._backend.translate(items, src=src, dst=dst)
        except Exception as exc:  # noqa: BLE001 - 失败保留原文，绝不抛给调用方
            _LOGGER.warning("逐条翻译失败，保留原文：%s", exc)
            return {}
        if len(outputs) != len(items):
            _LOGGER.warning("逐条翻译返回条数不匹配：%d != %d", len(outputs), len(items))
            return {}
        return {
            position: str(text or "")
            for position, text in zip(wanted, outputs)
        }

    def _classify(self, source: str, translated: str, src: str = "", dst: str = "") -> str:
        """判定一条译文：``ok`` / ``suspect`` / ``failed``。"""
        candidate = (translated or "").strip()
        original = (source or "").strip()
        if not candidate:
            return CUE_FAILED
        if candidate == original:
            return CUE_FAILED  # 未翻译（后端把原文原样吐回来）
        ratio = len(candidate) / max(1, len(original))
        high = self._options.high_for(src or self._src, dst or self._dst)
        if ratio > high or ratio < self._options.suspect_low:
            return CUE_SUSPECT
        return CUE_OK
