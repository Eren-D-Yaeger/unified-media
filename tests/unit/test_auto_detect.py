"""``src="auto"``（源语言自动识别）单测。

锁四件事：

1. **prompt**：``src="auto"`` 只把首句换成"源语言自动判断"，7 条硬规则**一字不改**
   （标识 / 占位符 / 无前缀 / 口语 / 行数 / 无 markdown）——规则是输出可用性的
   唯一保障，不能因为自动识别就放松；
2. **本地引擎拒绝**：argos / opus 必须先有语言包，``create(src="auto")`` 直接抛
   ``TranslateUnavailable`` 且文案含"必须指定源语言"；
3. **语言名表**：``_API_LANG_NAMES`` ≥ 20 种且含 th / vi / ar（少一个名字，
   prompt 里就会退化成一个裸语言码，模型跟着瞎猜）；
4. **只判定一次**：第一个窗口译完后判定一次，写进 ``stats.detected_src``，
   后续窗口都按它请求（不让每个窗口各自猜）。
"""

from __future__ import annotations

import re

import pytest

from app.services.player import translate_backend as tb
from app.services.player import translation_service as ts
from app.services.player.translate_backend import (
    ApiTranslateBackend,
    BACKEND_API,
    BackendSelection,
    TranslateAvailability,
    TranslateUnavailable,
    _API_LANG_NAMES,
    build_api_prompt,
)
from app.services.player.translation_service import (
    parse_srt,
    Glossary,
    SubtitleCue,
    TranslationOptions,
    TranslationService,
    detect_source_language,
)

pytestmark = pytest.mark.unit

_LINE = re.compile(r"(@S\d+@)\s*(.*)")


class RecordingBackend:
    """保留行标识的假后端，并记录每次调用拿到的 ``src``。"""

    name = "fake"

    def __init__(self) -> None:
        self.srcs: list[str] = []
        self.calls: list[list[str]] = []

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(self.name, True, "")

    def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
        self.srcs.append(src)
        self.calls.append(list(texts))
        results: list[str] = []
        for text in texts:
            lines: list[str] = []
            for line in str(text).splitlines():
                match = _LINE.match(line)
                lines.append(f"{match.group(1)} [en] {match.group(2)}" if match else f"[en] {line}")
            results.append("\n".join(lines))
        return results


def _cues(texts: list[str]) -> list[SubtitleCue]:
    return [
        SubtitleCue(
            index=position + 1,
            start_ms=position * 1000,
            end_ms=position * 1000 + 900,
            text=text,
            timestamp=f"00:00:{position:02d},000 --> 00:00:{position:02d},900",
        )
        for position, text in enumerate(texts)
    ]


# ---------------------------------------------------------------------------
# 1. prompt：只换首句，硬规则不动
# ---------------------------------------------------------------------------
def _rules_block(prompt: str) -> str:
    """截出"硬性规则…待翻译内容"之间那一段（首句之外的 7 条）。"""
    start = prompt.index("硬性规则")
    end = prompt.index("待翻译内容：")
    return prompt[start:end]


def test_auto_prompt_says_source_is_detected_automatically() -> None:
    prompt = build_api_prompt("@S1@ hello", "auto", "en")
    assert "自动判断" in prompt
    assert "英文" in prompt, "目标语言名必须照常出现"


def test_auto_prompt_keeps_all_seven_hard_rules() -> None:
    auto = build_api_prompt("@S1@ hello", "auto", "en")
    explicit = build_api_prompt("@S1@ hello", "zh", "en")

    assert _rules_block(auto) == _rules_block(explicit), "7 条硬规则必须一字不改"
    for keyword in ("@S", "@G", "禁止", "输入几行就输出几行", "markdown", "译文："):
        assert keyword in auto


def test_explicit_source_prompt_unchanged() -> None:
    """显式指定源语言时首句还是老样子（不引入回归）。"""
    prompt = build_api_prompt("@S1@ hello", "zh", "en")
    assert prompt.startswith("把下面每行中文字幕翻译成英文。")


# ---------------------------------------------------------------------------
# 2. 语言名表 ≥ 20 种
# ---------------------------------------------------------------------------
def test_language_name_table_is_complete_enough() -> None:
    assert len(_API_LANG_NAMES) >= 20
    for code, name in {"th": "泰文", "vi": "越南文", "ar": "阿拉伯文"}.items():
        assert code in _API_LANG_NAMES
        assert _API_LANG_NAMES[code] == name
    for code in ("zh", "en", "ja", "ko", "fr", "de", "es", "ru", "pt", "it",
                 "id", "tr", "pl", "nl", "sv", "uk", "hi"):
        assert code in _API_LANG_NAMES, f"缺语言名：{code}"
    assert all(isinstance(name, str) and name for name in _API_LANG_NAMES.values())


# ---------------------------------------------------------------------------
# 3. create()：本地引擎**也接受** auto（1.3.0 契约变更）
# ---------------------------------------------------------------------------
def test_create_accepts_auto_for_local_engine(tmp_path, monkeypatch) -> None:
    """1.3.0 契约变更：本地引擎**也接受** ``src="auto"``。

    为什么改：``translate_src`` 默认已是 ``auto``、``translate_engine`` 默认 ``argos``，
    若这里继续拒绝，**默认设置下一键翻译开箱即报错**（实测过）。
    现在源语言在 ``translate_cues`` 里用本地启发式先判一次再选语言包，
    语言对校验因此推迟到判出语言之后。
    """
    monkeypatch.setattr(
        ts,
        "select_backend",
        lambda config=None, **kwargs: BackendSelection(
            "argos",
            TranslateAvailability("argos", True, "假探测：可用"),
            requested="argos",
            notes=(),
        ),
    )
    service = TranslationService.create(backend="argos", src="auto", models_root=tmp_path)
    assert service is not None


def test_translate_with_auto_and_undetectable_text_raises_for_local_engine(tmp_path, monkeypatch) -> None:
    """判不出源语言 + 本地引擎 → 必须给可读错误（不能硬跑成"每条都失败"）。"""
    monkeypatch.setattr(
        ts,
        "select_backend",
        lambda config=None, **kwargs: BackendSelection(
            "argos",
            TranslateAvailability("argos", True, "假探测：可用"),
            requested="argos",
            notes=(),
        ),
    )
    service = TranslationService.create(backend="argos", src="auto", models_root=tmp_path)
    cues = parse_srt("1\n00:00:00,000 --> 00:00:01,000\n123 ...\n")
    with pytest.raises(TranslateUnavailable) as excinfo:
        service.translate_cues(cues, src="auto")

    message = str(excinfo.value)
    assert "自动识别" in message
    assert "手动指定源语言" in message


def test_create_allows_auto_for_api_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """在线 API 没有语言包概念 → 允许 ``src="auto"``。"""
    monkeypatch.setattr(
        ts,
        "select_backend",
        lambda config=None, **kwargs: BackendSelection(
            BACKEND_API,
            TranslateAvailability(BACKEND_API, True, "假探测：可用"),
            requested="api",
            notes=(),
        ),
    )
    monkeypatch.setattr(ts, "_require_api_ready", lambda *args, **kwargs: None)

    service = TranslationService.create(
        config={"translate_backend": "api", "translate_fallback_enabled": False},
        src="auto",
    )

    assert isinstance(service.backend, ApiTranslateBackend)
    assert service.describe()["src"] == "auto"


# ---------------------------------------------------------------------------
# 4. 检测函数本身（粗判，返回语言码或空串）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("こんにちは、世界。", "ja"),
        ("你好，世界。", "zh"),
        ("안녕하세요 세계", "ko"),
        ("Привет, мир", "ru"),
        ("สวัสดีชาวโลก", "th"),
        ("Hello world, how are you", "en"),
        ("12345 67890", ""),
        ("", ""),
    ],
)
def test_detect_source_language(text: str, expected: str) -> None:
    assert detect_source_language([text]) == expected


# ---------------------------------------------------------------------------
# 5. 只判定一次：写进 stats.detected_src，后续窗口都用它
# ---------------------------------------------------------------------------
def test_detected_src_recorded_and_reused_for_later_windows() -> None:
    backend = RecordingBackend()
    service = TranslationService(
        backend,
        glossary=Glossary({}),
        options=TranslationOptions(window=4, context_lines=0),
        src="auto",
    )
    japanese = _cues(["こんにちは", "お元気ですか", "ありがとう", "さようなら",
                      "またね", "おはよう", "こんばんは", "おやすみ"])

    result = service.translate_cues(japanese)

    assert result.stats.detected_src == "ja"
    # 1.3.0：改为**开跑前**用本地启发式判定一次，所以首个窗口就已经是 "ja"，
    # 不再有"首窗口发 auto"这一步（那样本地引擎根本选不出语言包）。
    assert backend.srcs == ["ja"] * len(backend.srcs)
    assert result.src == "ja"


def test_detected_src_for_chinese_sample() -> None:
    backend = RecordingBackend()
    service = TranslationService(
        backend,
        glossary=Glossary({}),
        options=TranslationOptions(window=4, context_lines=0),
        src="auto",
    )
    chinese = _cues(["你好世界", "今天天气不错", "我们去看电影", "然后回家"])

    result = service.translate_cues(chinese)

    assert result.stats.detected_src == "zh"
    assert result.stats.translated == 4


def test_undetectable_sample_leaves_detected_src_empty() -> None:
    """判定不出来就留空（不瞎猜），译文照常产出。"""
    backend = RecordingBackend()
    service = TranslationService(
        backend,
        glossary=Glossary({}),
        options=TranslationOptions(window=4, context_lines=0),
        src="auto",
    )

    result = service.translate_cues(_cues(["12345", "67890"]))

    assert result.stats.detected_src == ""
    assert result.stats.translated == 2


def test_detected_src_in_stats_dict() -> None:
    backend = RecordingBackend()
    service = TranslationService(backend, glossary=Glossary({}), src="auto")
    stats = service.translate_cues(_cues(["こんにちは"])).stats

    payload = stats.as_dict()
    assert payload["detected_src"] == "ja"
    assert "fallback_used" in payload
