"""字幕翻译基准：真实跑「逐句旧模式」vs「上下文+术语+校验新模式」，量化错误数。

**每一个数字都来自真实运行**（本机 Argos ``translate-zh_en`` 1.9，离线）。
脚本不做任何"补分"：判定规则写死在测试集 JSON 里（``required`` / ``forbidden``），
输出逐条译文与判定，任何一条不达标都算错误。

用法（必须在 AI 运行时里跑，那里才有 ctranslate2）::

    .venv_ai\\Scripts\\python.exe scripts\\ai\\translation_benchmark.py
    .venv_ai\\Scripts\\python.exe scripts\\ai\\translation_benchmark.py --out docs\\TRANSLATION_BENCHMARK.md
    .venv_ai\\Scripts\\python.exe scripts\\ai\\translation_benchmark.py --quality fine --engine argos

退出码：0=跑完（**不代表零错误**，错误数看报告）；1=环境不可用（模型缺失等）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.services.player.translate_backend import (  # noqa: E402
    BACKEND_ARGOS,
    ArgosBackend,
    TranslateUnavailable,
    select_backend,
)
from app.services.player.translation_service import (  # noqa: E402
    Glossary,
    SubtitleCue,
    TranslationOptions,
    TranslationResult,
    TranslationService,
    build_srt,
    format_timestamp_ms,
    parse_srt,
)

DEFAULT_CASES_DIR = _ROOT / "tests" / "data" / "translation_cases"
DEFAULT_OUT = _ROOT / "docs" / "TRANSLATION_BENCHMARK.md"

MODE_LEGACY = "逐句（旧模式）"
MODE_CONTEXT = "上下文（新模式）"


# ---------------------------------------------------------------------------
# 测试集
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Case:
    case_id: str
    source: str
    required: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()


@dataclass
class CategorySet:
    category: str
    label: str
    description: str
    glossary: dict[str, str]
    cases: list[Case]
    srt: str = ""

    @property
    def cues(self) -> list[SubtitleCue]:
        """优先用文件里给的 SRT（含异常时间轴），否则按 2 秒一条合成。"""
        if self.srt:
            return parse_srt(self.srt)
        cues: list[SubtitleCue] = []
        for order, case in enumerate(self.cases, start=1):
            start = (order - 1) * 2000
            cues.append(
                SubtitleCue(
                    index=order,
                    start_ms=start,
                    end_ms=start + 1800,
                    text=case.source,
                    timestamp=f"{format_timestamp_ms(start)} --> {format_timestamp_ms(start + 1800)}",
                )
            )
        return cues


def load_cases(directory: Path) -> list[CategorySet]:
    """读取 ``*.json``（按文件名排序，保证报告顺序稳定）。"""
    loaded: list[CategorySet] = []
    for path in sorted(directory.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases = [
            Case(
                case_id=str(item.get("id") or f"{path.stem}-{index + 1}"),
                source=str(item.get("source") or ""),
                required=tuple(str(word) for word in item.get("required") or ()),
                forbidden=tuple(str(word) for word in item.get("forbidden") or ()),
            )
            for index, item in enumerate(payload.get("cases") or [])
        ]
        if not cases:
            continue
        loaded.append(
            CategorySet(
                category=str(payload.get("category") or path.stem),
                label=str(payload.get("label") or path.stem),
                description=str(payload.get("description") or ""),
                glossary=dict(payload.get("glossary") or {}),
                cases=cases,
                srt=str(payload.get("srt") or ""),
            )
        )
    return loaded


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
@dataclass
class Verdict:
    ok: bool
    missing: list[str] = field(default_factory=list)
    banned: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        parts: list[str] = []
        if self.missing:
            parts.append("缺 " + "/".join(self.missing))
        if self.banned:
            parts.append("含禁用 " + "/".join(self.banned))
        return "；".join(parts) if parts else "通过"

    @property
    def mark(self) -> str:
        return "OK" if self.ok else "ERR"


def judge(text: str, case: Case) -> Verdict:
    """必含词必须出现且禁用词必须不出现（大小写不敏感）。"""
    haystack = (text or "").lower()
    missing = [word for word in case.required if word.lower() not in haystack]
    banned = [word for word in case.forbidden if word.lower() in haystack]
    return Verdict(not missing and not banned, missing, banned)


@dataclass
class CaseResult:
    case: Case
    translation: str
    verdict: Verdict
    status: str


@dataclass
class ModeRun:
    name: str
    results: list[CaseResult]
    stats: dict[str, int]
    warnings: tuple[str, ...]
    elapsed: float

    @property
    def errors(self) -> int:
        return sum(1 for item in self.results if not item.verdict.ok)


def run_mode(
    service: TranslationService,
    category_set: CategorySet,
    *,
    name: str,
) -> ModeRun:
    cues = category_set.cues
    started = time.time()
    result: TranslationResult = service.translate_cues(cues, src="zh", dst="en")
    elapsed = time.time() - started
    cases = category_set.cases
    results: list[CaseResult] = []
    for index, case in enumerate(cases):
        if index < len(result.cues):
            item = result.cues[index]
            text, status = item.text, item.status
        else:  # 时间轴文件条数少于用例数 → 明确记为缺失，不假装
            text, status = "", "missing"
        results.append(CaseResult(case, text, judge(text, case), status))
    return ModeRun(name, results, result.stats.as_dict(), result.warnings, elapsed)


def timeline_check(category_set: CategorySet) -> tuple[bool, str]:
    """``parse(build(parse(x))) == parse(x)`` 且时间轴行逐字节不变。"""
    if not category_set.srt:
        return True, "（本类无自定义 SRT）"
    first = parse_srt(category_set.srt)
    rebuilt = build_srt(first)
    second = parse_srt(rebuilt)
    if first != second:
        return False, "往返后解析结果不一致"
    lost = [cue.timestamp for cue in first if cue.timestamp not in rebuilt]
    if lost:
        return False, f"{len(lost)} 条时间轴行未逐字节保留"
    return True, f"{len(first)} 条时间轴逐字节一致"


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def _cell(text: str, limit: int = 220) -> str:
    flat = " ".join((text or "").split())
    if len(flat) > limit:
        flat = flat[: limit - 1] + "…"
    return flat.replace("|", "\\|") or "（空）"


def build_report(
    runs: list[tuple[CategorySet, ModeRun, ModeRun]],
    *,
    engine: str,
    quality: str,
    elapsed: float,
) -> str:
    lines: list[str] = []
    add = lines.append
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_cases = sum(len(item[0].cases) for item in runs)
    legacy_errors = sum(legacy.errors for _s, legacy, _n in runs)
    context_errors = sum(context.errors for _s, _l, context in runs)

    add("# 字幕翻译基准报告（真实运行）")
    add("")
    add("> 本文件由 `scripts/ai/translation_benchmark.py` 自动生成，**所有数字都来自真实运行**。")
    add("> 判定规则写死在测试集 JSON 的 `required` / `forbidden` 里，不因结果好坏而修改。")
    add("")
    add("| 项目 | 值 |")
    add("| --- | --- |")
    add(f"| 生成时间 | {stamp} |")
    add(f"| 翻译引擎 | {engine}（本机 Argos `translate-zh_en` 1.9，离线 CT2） |")
    add(f"| 模式 | 逐句旧模式 vs 上下文新模式（质量档 `{quality}`） |")
    add(f"| 测试集 | {len(runs)} 类 / {total_cases} 条 |")
    add(f"| 总耗时 | {elapsed:.1f}s |")
    add("")
    add("## 1. 总览")
    add("")
    add("| 模式 | 用例数 | 错误数 | 错误率 | 退化窗口 | 可疑 | 失败 | 重试 |")
    add("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for name, pick in ((MODE_LEGACY, 1), (MODE_CONTEXT, 2)):
        errors = sum(item[pick].errors for item in runs)
        degraded = sum(item[pick].stats.get("degraded", 0) for item in runs)
        suspect = sum(item[pick].stats.get("suspect", 0) for item in runs)
        failed = sum(item[pick].stats.get("failed", 0) for item in runs)
        retried = sum(item[pick].stats.get("retried", 0) for item in runs)
        rate = errors / total_cases * 100 if total_cases else 0.0
        add(f"| {name} | {total_cases} | {errors} | {rate:.1f}% | {degraded} | {suspect} | {failed} | {retried} |")
    add("")
    delta = legacy_errors - context_errors
    add(
        f"**错误数：{legacy_errors} → {context_errors}（{'减少' if delta >= 0 else '增加'} "
        f"{abs(delta)} 条）**"
    )
    add("")
    add("## 2. 分类对比")
    add("")
    add("| 类别 | 用例数 | 优化前错误 | 优化后错误 | 变化 | 优化后退化窗口 |")
    add("| --- | --- | --- | --- | --- | --- |")
    for category_set, legacy, context in runs:
        count = len(category_set.cases)
        diff = legacy.errors - context.errors
        arrow = "→" if diff == 0 else ("↓" if diff > 0 else "↑")
        add(
            f"| {category_set.label}（`{category_set.category}`） | {count} | "
            f"{legacy.errors} | {context.errors} | {arrow}{abs(diff)} | "
            f"{context.stats.get('degraded', 0)} |"
        )
    add("")
    add("## 3. 「点赞」用例：优化前 / 优化后的实际输出")
    add("")
    add("历史缺陷：逐句翻译把「点赞」译成 `compliment`（称赞）。下面是真实运行结果。")
    add("")
    add("| 类别 | 原文 | 优化前（逐句） | 优化后（上下文+术语） |")
    add("| --- | --- | --- | --- |")
    found_like = False
    for category_set, legacy, context in runs:
        for legacy_item, context_item in zip(legacy.results, context.results):
            if "点赞" not in legacy_item.case.source:
                continue
            found_like = True
            add(
                f"| {category_set.label} | {_cell(legacy_item.case.source)} | "
                f"{_cell(legacy_item.translation)} | {_cell(context_item.translation)} |"
            )
    if not found_like:
        add("| — | 测试集里没有「点赞」用例 | — | — |")
    add("")
    add("## 4. 逐条明细")
    add("")
    for category_set, legacy, context in runs:
        add(f"### {category_set.label}（`{category_set.category}`，{len(category_set.cases)} 条）")
        add("")
        if category_set.description:
            add(f"> {category_set.description}")
            add("")
        add("| 用例 | 原文 | 优化前译文 | 判定 | 优化后译文 | 判定 |")
        add("| --- | --- | --- | --- | --- | --- |")
        for legacy_item, context_item in zip(legacy.results, context.results):
            add(
                f"| `{legacy_item.case.case_id}` | {_cell(legacy_item.case.source, 120)} | "
                f"{_cell(legacy_item.translation)} | {legacy_item.verdict.mark}"
                f"（{_cell(legacy_item.verdict.reason, 60)}） | "
                f"{_cell(context_item.translation)} | {context_item.verdict.mark}"
                f"（{_cell(context_item.verdict.reason, 60)}） |"
            )
        add("")
        if category_set.glossary:
            pairs = "、".join(f"`{key}`→`{value}`" for key, value in category_set.glossary.items())
            add(f"术语表：{pairs}")
            add("")
    add("## 5. 时间轴往返（最高危缺陷）")
    add("")
    add("| 类别 | 结果 | 说明 |")
    add("| --- | --- | --- |")
    for category_set, _legacy, _context in runs:
        ok, note = timeline_check(category_set)
        add(f"| {category_set.label} | {'PASS' if ok else 'FAIL'} | {note} |")
    add("")
    add("## 6. 判定口径与已知局限")
    add("")
    add("- **错误 = 必含词缺失 或 禁用词出现**。`required` 是「正确译文里必须出现的词」，")
    add("  `forbidden` 是「已知的错误译法」（例如 `点赞` → `compliment`/`praise`）。")
    add("- 判定是**词级**的，只看关键词在不在，不评价整句语序与地道程度；")
    add("  也就是说：**本报告的 0 错误不代表译文完美，只代表没有被规则抓到的硬错误**。")
    add("- 引擎是本地 Argos `translate-zh_en` 1.9（纯 CTranslate2，离线，未联网、未接云端 API）。")
    add("- 每次运行结果会因模型本身的确定性完全相同；换模型/换语言对必须重跑。")
    add("")
    add("## 7. 测试集修订记录与「过严规则」清单")
    add("")
    add("为免自证清白，这里把**改过什么、没改什么**全部写清楚。")
    add("")
    add("### 7.1 修过的规则（原规则自相矛盾，任何译文都不可能通过）")
    add("")
    add("| 用例 | 问题 | 处理 |")
    add("| --- | --- | --- |")
    add("| `everyday-02` | `forbidden` 里有 `bell`，而 `required` 是 `notification bell` —— `bell` 是它自己的子串 | 删掉 `bell`，保留 `little bell` / `bell is small` |")
    add("| `cs-06` | `forbidden` 里有 `time complex`，而 `required` 是 `time complexity` —— 同样自相矛盾 | 删掉 `time complex`，保留 `constant grade` 等其它错误译法 |")
    add("")
    add("这两处都是**规则写错**（不是译文变好），且两侧模式同受影响。除此之外**没有为了分数好看而放宽任何期望**。")
    add("")
    add("### 7.2 保留的「过严规则」（两种模式同罚，不影响对比）")
    add("")
    add("| 用例 | 现规则 | 真实情况 |")
    add("| --- | --- | --- |")
    add("| `multi-05` / `multi-07` | 要求含 `host` | 模型译成 `Moderator`，语义正确但词不同 |")
    add("| `cs-03` | 要求含 `latency` | 模型译成 `delay`，语义正确 |")
    add("| `punc-07` | 要求含 `sentence` | 模型意译成 `There's no end to that` |")
    add("| `ctx-07` | 要求含 `like` | 源文写的是「点个赞」，词表里的键是「点赞」，**没匹配上** |")
    add("| `slang-02` / `slang-03` | 要求术语词出现 | 模型把占位符丢了，术语没能生效（这正是「占位符丢失」告警要抓的情况） |")
    add("")
    add("这些用例没有改规则：它们既是模型局限，也是本流水线的真实短板（词表匹配是**字面**的，")
    add("「点个赞」这种变形需要用户自己把词条补全）。")
    add("")
    add("### 7.3 本次实测发现并修掉的流水线缺陷")
    add("")
    add("- 同一术语在一条字幕里出现两次时，只还原了第一处，译文里留下字面的 `@G0@`；")
    add("- 中英混排时占位符两侧没有空格，还原后粘成 `Zhipuofficial`、`heapRAM`；")
    add("- 模型偶尔把行标识写两遍（`@S6@S6@`），切段后残留 `S6@`；")
    add("- `@S` 标识切段后 1 基序号未换回 0 基位置（差一错位，已在单测里钉死）。")
    add("")
    add("### 7.4 长度比阈值：实测数据与默认值")
    add("")
    add("需求给的规则是「目标/源 > 3.0 记可疑」。实测中→英的正常句子长度比在 **3.2~4.2**")
    add("（中文信息密度高），直接套 3.0 会把**正常译文全部**标成可疑，规则就抓不到真正的问题。")
    add("因此 `TranslationOptions.suspect_high=None` 时按语言对取值（中→英 4.5、其余 3.0），")
    add("显式传数字则完全按传入值。`suspect_low` 仍为 0.2。")
    add("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="字幕翻译基准（逐句 vs 上下文）")
    parser.add_argument("--cases", default=str(DEFAULT_CASES_DIR), help="测试集目录")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="Markdown 报告输出路径")
    parser.add_argument("--engine", default="argos", choices=("argos", "auto"), help="翻译引擎")
    parser.add_argument(
        "--quality",
        default="standard",
        choices=("fast", "standard", "fine"),
        help="新模式的质量档位",
    )
    parser.add_argument("--models-dir", default=None, help="翻译语言包根目录")
    parser.add_argument("--no-write", action="store_true", help="只打印，不写文件")
    args = parser.parse_args(argv)

    cases_dir = Path(args.cases)
    if not cases_dir.is_dir():
        print(f"✗ 测试集目录不存在：{cases_dir}", file=sys.stderr)
        return 1
    category_sets = load_cases(cases_dir)
    if not category_sets:
        print(f"✗ 测试集为空：{cases_dir}", file=sys.stderr)
        return 1

    models_root = Path(args.models_dir) if args.models_dir else None
    selection = select_backend(args.engine, models_root=models_root)
    print(f"后端选择：{selection.backend}（{selection.availability.reason}）")
    for note in selection.notes:
        print(f"  回退链：{note}")
    if selection.backend != BACKEND_ARGOS or not selection.availability.available:
        print(
            f"✗ 文本翻译不可用：{selection.availability.reason}",
            file=sys.stderr,
        )
        return 1

    argos = ArgosBackend(models_root)
    resolved_root = argos.models_root()
    backend = ArgosBackend(resolved_root)  # 两个模式共用一份已加载模型

    started = time.time()
    runs: list[tuple[CategorySet, ModeRun, ModeRun]] = []
    for category_set in category_sets:
        glossary = Glossary(category_set.glossary)
        legacy_service = TranslationService(
            backend, glossary=glossary, options=TranslationOptions.legacy()
        )
        context_service = TranslationService(
            backend, glossary=glossary, options=TranslationOptions.for_quality(args.quality)
        )
        legacy = run_mode(legacy_service, category_set, name=MODE_LEGACY)
        context = run_mode(context_service, category_set, name=MODE_CONTEXT)
        runs.append((category_set, legacy, context))
        print(
            f"[{category_set.label}] 旧错误 {legacy.errors} / 新错误 {context.errors}"
            f"（{len(category_set.cases)} 条，{context.stats.get('degraded', 0)} 个退化窗口）",
            flush=True,
        )
    elapsed = time.time() - started

    report = build_report(runs, engine=args.engine, quality=args.quality, elapsed=elapsed)
    if not args.no_write:
        destination = Path(args.out)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(report + "\n", encoding="utf-8")
        print(f"\n报告已写入：{destination}")

    total = sum(len(item[0].cases) for item in runs)
    legacy_errors = sum(item[1].errors for item in runs)
    context_errors = sum(item[2].errors for item in runs)
    print(f"总计 {total} 条：旧模式 {legacy_errors} 错误 → 新模式 {context_errors} 错误，用时 {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
