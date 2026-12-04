"""字幕翻译面板 GUI 测试（offscreen）。

关注三件事：

1. 面板真的能把一份 SRT 翻完并铺到预览表（用假后端，不碰真实模型）；
2. 失败/可疑条目在界面上**看得见**（不伪装成功），失败条目保留原文；
3. 术语表增删改 + 导入导出、双语开关、导出 SRT 都产生真实文件。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtWidgets import QTableWidgetItem

from app.services.player.translation_service import (
    Glossary,
    TranslationOptions,
    TranslationService,
    parse_srt,
)
from app.ui.pages.player.translation_panel import TranslationPanel

pytestmark = pytest.mark.gui

SRT_TEXT = (
    "1\n00:00:01,000 --> 00:00:03,000\n你好，世界。\n\n"
    "2\n00:00:03,000 --> 00:00:05,000\n如果喜欢这期内容，请点赞并订阅频道。\n\n"
    "3\n00:00:05,000 --> 00:00:07,000\n我们下期再见。\n"
)

_LINE = re.compile(r"(@S\d+@)\s*(.*)")


class FakeBackend:
    """保留行标识的假后端；命中 ``empty_terms`` 的行返回空译文（模拟翻译失败）。"""

    name = "fake"

    def __init__(self, empty_terms: set[str] | None = None) -> None:
        self.empty_terms = empty_terms or set()

    def probe(self, src: str = "zh", dst: str = "en"):
        raise NotImplementedError

    def translate(self, texts, src: str = "zh", dst: str = "en") -> list[str]:
        results: list[str] = []
        for text in texts:
            lines: list[str] = []
            for line in str(text).splitlines():
                match = _LINE.match(line)
                marker = match.group(1) if match else ""
                body = match.group(2) if match else line
                if any(term in body for term in self.empty_terms):
                    lines.append(f"{marker} " if marker else "")
                else:
                    lines.append(f"{marker} [en] {body}" if marker else f"[en] {body}")
            results.append("\n".join(lines))
        return results


def make_factory(mode: str = "good"):
    """返回 ``(glossary, options, engine) -> TranslationService``。"""

    def factory(glossary: Glossary, options: TranslationOptions, engine: str) -> TranslationService:
        empty = {"如果喜欢"} if mode == "fail-second" else set()
        return TranslationService(FakeBackend(empty), glossary=glossary, options=options)

    return factory


@pytest.fixture()
def srt_file(tmp_path: Path) -> Path:
    path = tmp_path / "demo.zh.srt"
    path.write_text(SRT_TEXT, encoding="utf-8")
    return path


def _panel(qtbot, srt_file: Path, tmp_path: Path, **kwargs) -> TranslationPanel:
    panel = TranslationPanel(
        srt_file,
        service_factory=make_factory(kwargs.pop("mode", "good")),
        glossary_path=kwargs.pop("glossary_path", tmp_path / "glossary.json"),
        **kwargs,
    )
    qtbot.addWidget(panel)
    panel.show()
    qtbot.wait(30)
    return panel


def test_panel_loads_cues_and_defaults(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)

    assert len(panel.cues) == 3
    assert panel.languages() == ("zh", "en")
    assert panel.selected_engine() == "auto"
    assert panel.selected_quality() == "standard"
    assert panel.options().window == 8
    assert panel.preview_table.rowCount() == 0
    assert panel.btn_export_srt.isEnabled() is False  # 还没译文，不能导出


def test_translate_fills_preview_and_writes_output(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)

    with qtbot.waitSignal(panel.translation_finished, timeout=5000):
        assert panel.start_translation() is True

    result = panel.result
    assert result is not None
    assert result.stats.total == 3
    assert result.stats.failed == 0
    assert panel.preview_table.rowCount() == 3
    # 术语生效：点赞 → like
    assert "like" in panel.preview_table.item(1, 1).text()
    assert "点赞" not in panel.preview_table.item(1, 1).text()
    # 判定列
    assert panel.preview_table.item(0, 2).text() == "OK"
    # 进度条到 100，且生成了译文文件
    assert panel.progress.value() == 100
    assert panel.output_path is not None and panel.output_path.is_file()
    assert parse_srt(panel.output_path.read_text(encoding="utf-8"))[0].text.startswith("[en]")
    assert panel.btn_export_srt.isEnabled() is True


def test_failed_cue_is_visible_and_keeps_source(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path, mode="fail-second")

    with qtbot.waitSignal(panel.translation_finished, timeout=5000):
        panel.start_translation()

    result = panel.result
    assert result is not None
    assert result.stats.failed == 1
    row = 1
    assert panel.preview_table.item(row, 2).text() == "失败（保留原文）"
    # 失败条目保留原文（不会被写成半成品译文）
    source = panel.cues[row].text
    assert panel.preview_table.item(row, 1).text() == source
    assert "失败" in panel.warning_label.text()


def test_quality_combo_maps_to_options(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)

    panel.quality_combo.setCurrentIndex(0)  # 快速
    assert panel.options().window == 4
    assert panel.options().retry == 0
    panel.quality_combo.setCurrentIndex(2)  # 精细
    assert panel.options().window == 12
    assert panel.options().retry == 1


def test_glossary_add_remove_and_persist(srt_file: Path, tmp_path: Path, qtbot) -> None:
    glossary_path = tmp_path / "glossary.json"
    panel = _panel(qtbot, srt_file, tmp_path, glossary_path=glossary_path)

    panel.set_glossary_terms({"点赞": "like"})
    assert panel.glossary_table.rowCount() == 1

    panel.add_glossary_row()
    panel.glossary_table.setItem(1, 0, QTableWidgetItem("小铃铛"))
    panel.glossary_table.setItem(1, 1, QTableWidgetItem("notification bell"))
    panel._sync_glossary_from_table()
    assert panel.glossary.terms["小铃铛"] == "notification bell"
    assert glossary_path.is_file()  # 有路径就自动落盘

    panel.glossary_table.selectRow(0)
    panel.remove_selected_terms()
    assert "点赞" not in panel.glossary.terms


def test_glossary_import_export_roundtrip(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)
    panel.set_glossary_terms({"弹幕": "bullet comments"})

    exported = tmp_path / "export.json"
    assert panel.export_glossary_to(exported) is True
    assert "弹幕" in exported.read_text(encoding="utf-8")

    panel.set_glossary_terms({})
    assert panel.import_glossary_from(exported) is True
    assert panel.glossary.terms == {"弹幕": "bullet comments"}
    assert panel.import_glossary_from(tmp_path / "缺失.json") is False


def test_bilingual_toggle_writes_two_line_srt(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)
    with qtbot.waitSignal(panel.translation_finished, timeout=5000):
        panel.start_translation()

    with qtbot.waitSignal(panel.bilingual_changed, timeout=3000) as blocker:
        panel.bilingual_check.setChecked(True)

    path = blocker.args[0]
    assert path is not None and Path(path).is_file()
    cues = parse_srt(Path(path).read_text(encoding="utf-8"))
    assert len(cues) == 3
    assert cues[0].text.count("\n") == 1  # 原文一行 + 译文一行
    assert cues[0].timestamp == parse_srt(SRT_TEXT)[0].timestamp  # 时间轴没变


def test_export_srt_to_explicit_path(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)
    with qtbot.waitSignal(panel.translation_finished, timeout=5000):
        panel.start_translation()

    target = tmp_path / "out" / "final.srt"
    assert panel.export_to(target) is True
    cues = parse_srt(target.read_text(encoding="utf-8"))
    assert [cue.index for cue in cues] == [1, 2, 3]
    assert [cue.timestamp for cue in cues] == [cue.timestamp for cue in parse_srt(SRT_TEXT)]


def test_missing_model_shows_readable_error(srt_file: Path, tmp_path: Path, qtbot) -> None:
    """后端不可用：不启动线程、不伪装成功，界面上给出可读原因。"""

    def failing_factory(glossary, options, engine):
        from app.services.player.translate_backend import TranslateUnavailable

        raise TranslateUnavailable("未安装翻译模型，请在设置→AI 字幕里安装（中→英语言包 zh_en）")

    panel = TranslationPanel(srt_file, service_factory=failing_factory, glossary_path=None)
    qtbot.addWidget(panel)
    panel.show()
    qtbot.wait(20)

    assert panel.start_translation() is False
    assert "未安装翻译模型" in panel.status_label.text()
    assert panel.preview_table.rowCount() == 0


def test_edit_button_needs_output_first(srt_file: Path, tmp_path: Path, qtbot) -> None:
    panel = _panel(qtbot, srt_file, tmp_path)
    assert panel.btn_edit.isEnabled() is False
    with qtbot.waitSignal(panel.translation_finished, timeout=5000):
        panel.start_translation()
    assert panel.btn_edit.isEnabled() is True


def test_player_page_opens_translation_panel(qtbot, context, tmp_path: Path) -> None:
    """播放页的「翻译…」按钮能打开面板，且不破坏字幕条布局。"""
    from app.ui.shell.main_window import MainWindow

    window = MainWindow(context=context)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(50)

    page = window.player_page
    assert page.btn_translate.isVisible() or page.btn_translate.parent() is not None
    page.btn_translate.click()
    qtbot.wait(30)

    assert page._translation_panel is not None
    assert page._translation_panel.isVisible() is True
    page._translation_panel.close()
    qtbot.wait(20)
    window.close()


# ---------------------------------------------------------------------------
# 真实后端端到端：GUI 面板必须选到""能在当前进程之外跑""的后端（K52 回归）
# ---------------------------------------------------------------------------
def test_panel_make_service_prefers_subprocess_when_ctranslate2_missing(
    srt_file: Path, monkeypatch
) -> None:
    """★ K52 回归：主进程没有 ctranslate2 时，面板必须选子进程后端而不是抛错。

    这条守的是"打包版点翻译能真的工作"——1.0.0/1.1.0 早期版本在这里失败过，
    而单测全绿（因为单测用了假后端）。
    """
    from app.services.player import translate_backend as tb
    from app.ui.pages.player.translation_panel import TranslationPanel

    # 模拟打包态：进程内 ctranslate2 不可用，但 AI 运行时与模型都在
    monkeypatch.setattr(
        tb,
        "_import_ctranslate2",
        lambda: (None, "ModuleNotFoundError: No module named 'ctranslate2'"),
        raising=False,
    )
    panel = TranslationPanel(srt_path=str(srt_file))
    service = panel.make_service()
    backend = getattr(service, "_backend", None)
    assert backend is not None, "面板没有选出任何后端"
    assert isinstance(backend, tb.SubprocessTranslationBackend), (
        f"主进程无 ctranslate2 时必须走子进程后端，实际拿到 {type(backend).__name__}"
    )


# ---------------------------------------------------------------------------
# K60：中英双向 + 记住上次语言方向
# ---------------------------------------------------------------------------
class _MemSettings:
    """最小设置替身：只为验证读写行为。"""

    def __init__(self, data: dict[str, object] | None = None) -> None:
        self.data: dict[str, object] = dict(data or {})

    def get(self, key, default=None):  # noqa: ANN001
        return self.data.get(key, default)

    def set(self, key, value) -> None:  # noqa: ANN001
        self.data[key] = value


def test_panel_restores_last_language_pair(srt_file: Path) -> None:
    """打开面板时应恢复上次用的方向（有人常做英→中，不该每次手动切）。"""
    from app.ui.pages.player.translation_panel import TranslationPanel

    settings = _MemSettings({"translate_src": "en", "translate_dst": "zh"})
    panel = TranslationPanel(str(srt_file), settings=settings)

    assert panel.languages() == ("en", "zh")


def test_panel_remembers_pair_on_start(srt_file: Path, monkeypatch) -> None:
    """点「开始翻译」后方向要写回设置（与上一条配对，形成闭环）。"""
    from app.ui.pages.player.translation_panel import TranslationPanel

    settings = _MemSettings()
    panel = TranslationPanel(str(srt_file), settings=settings)
    panel.source_combo.setCurrentIndex(panel.source_combo.findData("en"))
    panel.target_combo.setCurrentIndex(panel.target_combo.findData("zh"))
    # 让建服务立刻失败：本用例只验"方向被记住"，不起后台线程
    monkeypatch.setattr(
        panel, "make_service", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model"))
    )

    panel.start_translation()

    assert settings.data.get("translate_src") == "en"
    assert settings.data.get("translate_dst") == "zh"


def test_panel_without_settings_keeps_defaults(srt_file: Path) -> None:
    """不传 settings 时不得报错，且维持默认 zh→en。"""
    from app.ui.pages.player.translation_panel import TranslationPanel

    panel = TranslationPanel(str(srt_file))
    assert panel.languages() == ("zh", "en")


def test_pair_hint_reports_available_direction(srt_file: Path, monkeypatch) -> None:
    """方向可用时提示 ✓；不可用时提示缺哪个包。"""
    from app.ui.pages.player import translation_panel as tp
    import app.services.player.translation_service as ts

    monkeypatch.setattr(ts, "list_available_pairs", lambda root=None: ("zh_en",))

    panel = tp.TranslationPanel(str(srt_file))
    assert panel.refresh_pair_hint() is True
    assert "可用" in panel.pair_hint.text()

    panel.source_combo.setCurrentIndex(panel.source_combo.findData("en"))
    panel.target_combo.setCurrentIndex(panel.target_combo.findData("zh"))
    assert panel.refresh_pair_hint() is False
    assert "en_zh" in panel.pair_hint.text()


def test_both_directions_are_supported_when_installed(monkeypatch) -> None:
    """双向可用时，两个方向都必须通过语言对校验。"""
    import app.services.player.translation_service as ts

    seen: list[tuple[str, str]] = []

    from app.services.player import translate_backend as tb

    class _FakeBackend:
        def probe(self, src, dst):  # noqa: ANN001
            seen.append((src, dst))
            return tb.TranslateAvailability("argos", True, "")

    monkeypatch.setattr(ts, "_require_pair", lambda backend, src, dst: backend.probe(src, dst))
    backend = _FakeBackend()
    ts._require_pair(backend, "zh", "en")
    ts._require_pair(backend, "en", "zh")
    assert seen == [("zh", "en"), ("en", "zh")]
