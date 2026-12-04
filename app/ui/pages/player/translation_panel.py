"""字幕翻译面板（对话框）：语言/引擎/质量 → 词表 → 翻译 → 预览 → 导出/修正。

界面只做编排，**所有翻译逻辑在** :mod:`app.services.player.translation_service`
（零 Qt，可单测）。这里的重点是：

* 翻译在 :class:`_TranslateThread` 里跑，UI 线程只更新进度条，不卡界面；
* 预览是"原文 / 译文 / 判定"三列，``failed`` 与 ``suspect`` 直接标色 ——
  **失败不会伪装成成功**；
* 术语表可增删改、可导入导出 JSON；
* 双语字幕开关会生成"原文 + 译文"两行的 SRT 并挂到播放器；
* 手动修正复用已有的 :class:`SubtitleEditDialog`（不另造一套编辑器）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.services.player.translate_backend import (
    API_BACKEND_NAMES as API_ENGINE_NAMES,
    BACKEND_OPUS,
    BACKEND_WHISPER,
)
from app.services.player.translation_service import (
    BUILTIN_GLOSSARY,
    MSG_NO_MODEL,
    QUALITY_LABELS,
    Glossary,
    SubtitleCue,
    TranslationOptions,
    TranslationResult,
    TranslationService,
    cues_from_srt_file,
    write_text_atomic,
)

_LOGGER = logging.getLogger("unifiedmedia.ui.translation")

#: 语言选项（值是 Argos / Whisper / 在线 API 共用的 ISO 639-1 语言码）。
#: 第一项 ``auto`` = 自动识别（**源语言**用；目标语言必须是一个具体语言）。
#: 这两个列表同时被 设置 → AI 字幕 复用（settings_page 从这里 import），
#: 不要在设置页再抄一份 —— 两份语言表迟早会漂移。
LANGUAGE_CHOICES: tuple[tuple[str, str], ...] = (
    ("自动识别", "auto"),
    ("中文", "zh"),
    ("英语", "en"),
    ("日语", "ja"),
    ("韩语", "ko"),
    ("法语", "fr"),
    ("德语", "de"),
    ("西班牙语", "es"),
    ("俄语", "ru"),
    ("葡萄牙语", "pt"),
    ("意大利语", "it"),
    ("泰语", "th"),
    ("越南语", "vi"),
    ("印尼语", "id"),
    ("阿拉伯语", "ar"),
    ("土耳其语", "tr"),
    ("波兰语", "pl"),
    ("荷兰语", "nl"),
    ("瑞典语", "sv"),
    ("乌克兰语", "uk"),
    ("印地语", "hi"),
)

#: 语言码 → 中文名（提示文案用；不在表里的手输语言码原样显示）。
LANGUAGE_LABELS: dict[str, str] = {code: label for label, code in LANGUAGE_CHOICES}

#: 源/目标语言的默认选择：中文 → 英语（``auto`` 只是选项，不是默认，
#: 否则"不传 settings 时保持 zh→en 的旧行为"会被破坏）。
DEFAULT_SOURCE_LANGUAGE: str = "zh"
DEFAULT_TARGET_LANGUAGE: str = "en"
ENGINE_CHOICES: tuple[tuple[str, str], ...] = (
    ("自动（跟随设置）", "auto"),
    ("在线 API（质量最好，需联网）", "api"),
    ("Argos 神经翻译（本地）", "argos"),
    ("本地 opus-mt（需装模型）", "opus"),
    ("Whisper 语音级（回退）", "whisper"),
)
QUALITY_CHOICES: tuple[tuple[str, str], ...] = (
    (QUALITY_LABELS["fast"], "fast"),
    (QUALITY_LABELS["standard"], "standard"),
    (QUALITY_LABELS["fine"], "fine"),
)

#: 预览表列：原文 / 译文 / 判定
PREVIEW_HEADERS: tuple[str, ...] = ("原文", "译文", "判定")
GLOSSARY_HEADERS: tuple[str, ...] = ("源词", "目标词")

STATUS_LABELS: dict[str, str] = {
    "ok": "OK",
    "suspect": "可疑",
    "failed": "失败（保留原文）",
    "skipped": "已中止",
}
COLOR_FAILED = QColor("#d9534f")
COLOR_SUSPECT = QColor("#c08a00")


class _TranslateThread(QThread):
    """后台跑翻译；进度/结果/失败通过信号回 UI 线程。"""

    progressed = Signal(int, int)
    translated = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        service: TranslationService,
        cues: list[SubtitleCue],
        src: str,
        dst: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._cues = list(cues)
        self._src = src
        self._dst = dst
        self._stop = False

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> None:  # noqa: D102 - QThread 约定
        try:
            result = self._service.translate_cues(
                self._cues,
                src=self._src,
                dst=self._dst,
                on_progress=lambda done, total: self.progressed.emit(int(done), int(total)),
                should_stop=lambda: self._stop,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要显示出来，不是静默吞掉
            _LOGGER.exception("翻译失败")
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.translated.emit(result)


class TranslationPanel(QDialog):
    """字幕翻译面板。

    Args:
        srt_path: 源字幕（.srt）。为 ``None`` 时从 ``cues`` 直接工作（测试用）。
        service_factory: 可注入的服务工厂（测试用假后端）；
            默认 :meth:`TranslationService.create`（argos 不可用会抛可读错误）。
        glossary_path: 术语表 JSON 落盘位置；``None`` 表示只在内存里。
        on_saved: 手动修正保存后的回调（播放页用它重新挂载字幕）。
        on_bilingual: 双语开关生成文件后的回调（播放页用它挂载双语轨）。
    """

    translation_finished = Signal(object)
    bilingual_changed = Signal(object)

    def __init__(
        self,
        srt_path: str | Path | None = None,
        *,
        cues: list[SubtitleCue] | None = None,
        service_factory=None,
        glossary_path: str | Path | None = None,
        settings=None,
        on_saved=None,
        on_bilingual=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TranslationPanel")
        self.setWindowTitle("字幕翻译")
        self.resize(960, 660)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self.path = Path(srt_path) if srt_path else None
        self._service_factory = service_factory
        #: 构造参数给的术语表路径（向后兼容，**不删参数**）
        self._glossary_path_param = Path(glossary_path) if glossary_path else None
        self._settings = settings
        #: 实际生效的术语表路径：设置里的 ``glossary_path`` 优先（1.3.0 把这项
        #  搬到设置页），没配或读不到才回落到构造参数。
        self._glossary_path = self._resolve_glossary_path()
        self._on_saved = on_saved
        self._on_bilingual = on_bilingual

        self._cues: list[SubtitleCue] = list(cues or [])
        self._result: TranslationResult | None = None
        self._thread: _TranslateThread | None = None
        self._output_path: Path | None = None
        self.glossary = Glossary(BUILTIN_GLOSSARY)
        if self._glossary_path is not None and self._glossary_path.is_file():
            self.glossary.load(self._glossary_path)

        self._build_ui()
        self._load_source()
        self._refresh_glossary_table()

    # ---- 构建 -----------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        # 第一行：语言 / 引擎 / 质量
        options = QHBoxLayout()
        options.setSpacing(6)
        self.source_combo = QComboBox(self)
        for label, code in LANGUAGE_CHOICES:
            self.source_combo.addItem(label, code)
        # 源语言保持"只能选"：``auto`` 之外的码必须是明确的（本地引擎按码查语言包）
        self.source_combo.setCurrentIndex(
            max(self.source_combo.findData(DEFAULT_SOURCE_LANGUAGE), 0)
        )
        self.target_combo = QComboBox(self)
        for label, code in LANGUAGE_CHOICES:
            self.target_combo.addItem(label, code)
        # 目标语言可手输：语言不设上限（本地语言包/在线 API 能翻的方向远比 20 种多），
        # 下拉只是常用项，不拦人。
        self.target_combo.setEditable(True)
        self.target_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.target_combo.setCurrentIndex(
            max(self.target_combo.findData(DEFAULT_TARGET_LANGUAGE), 0)
        )
        # 恢复上次用过的方向（有人常做 英→中，有人常做 中→英；
        # 每次都要手动切是纯粹的摩擦，实测用户就是因为切了方向才发现"没装语言包"）
        self._restore_last_pair()
        self.engine_combo = QComboBox(self)
        for label, code in ENGINE_CHOICES:
            self.engine_combo.addItem(label, code)
        self.quality_combo = QComboBox(self)
        for label, code in QUALITY_CHOICES:
            self.quality_combo.addItem(label, code)
        self.quality_combo.setCurrentIndex(1)  # 标准
        self._restore_quality()

        for text, widget in (
            ("源语言", self.source_combo),
            ("目标语言", self.target_combo),
            ("翻译引擎", self.engine_combo),
            ("质量档位", self.quality_combo),
        ):
            options.addWidget(QLabel(text, self))
            options.addWidget(widget)
        options.addStretch(1)

        self.btn_start = QPushButton("开始翻译", self)
        self.btn_start.setObjectName("PrimaryButton")
        self.btn_start.clicked.connect(self.start_translation)
        options.addWidget(self.btn_start)
        layout.addLayout(options)

        # 语言方向可用性提示：一打开面板就先说清"这个方向有没有语言包"，
        # 而不是等用户点了「开始翻译」、跑完 68 条失败才知道（实测踩过）。
        self.pair_hint = QLabel("", self)
        self.pair_hint.setObjectName("PlaceholderHint")
        self.pair_hint.setWordWrap(True)
        layout.addWidget(self.pair_hint)
        self.source_combo.currentIndexChanged.connect(lambda *_: self.refresh_pair_hint())
        self.target_combo.currentIndexChanged.connect(lambda *_: self.refresh_pair_hint())
        # 目标语言可手输：文本变化（而非序号变化）同样要刷新提示
        self.target_combo.currentTextChanged.connect(lambda *_: self.refresh_pair_hint())
        self.refresh_pair_hint()

        # 术语词典
        layout.addWidget(QLabel("术语词典（源词 → 目标词，翻译前替换成占位符，翻译后还原）", self))
        self.glossary_table = QTableWidget(0, len(GLOSSARY_HEADERS), self)
        self.glossary_table.setHorizontalHeaderLabels(list(GLOSSARY_HEADERS))
        self.glossary_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.glossary_table.setMaximumHeight(150)
        layout.addWidget(self.glossary_table)

        glossary_buttons = QHBoxLayout()
        glossary_buttons.setSpacing(6)
        self.btn_add_term = QPushButton("添加词条", self)
        self.btn_add_term.clicked.connect(self.add_glossary_row)
        self.btn_remove_term = QPushButton("删除选中", self)
        self.btn_remove_term.clicked.connect(self.remove_selected_terms)
        self.btn_import = QPushButton("导入 JSON", self)
        self.btn_import.clicked.connect(self.import_glossary)
        self.btn_export = QPushButton("导出 JSON", self)
        self.btn_export.clicked.connect(self.export_glossary)
        for button in (
            self.btn_add_term,
            self.btn_remove_term,
            self.btn_import,
            self.btn_export,
        ):
            glossary_buttons.addWidget(button)
        glossary_buttons.addStretch(1)
        self.glossary_hint = QLabel("", self)
        self.glossary_hint.setObjectName("PlaceholderHint")
        glossary_buttons.addWidget(self.glossary_hint)
        layout.addLayout(glossary_buttons)

        # 进度
        progress_row = QHBoxLayout()
        progress_row.setSpacing(6)
        self.progress = QProgressBar(self)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        progress_row.addWidget(self.progress, 1)
        self.status_label = QLabel("尚未翻译", self)
        self.status_label.setObjectName("PlaceholderHint")
        progress_row.addWidget(self.status_label)
        layout.addLayout(progress_row)

        # 预览
        self.preview_table = QTableWidget(0, len(PREVIEW_HEADERS), self)
        self.preview_table.setHorizontalHeaderLabels(list(PREVIEW_HEADERS))
        header = self.preview_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.preview_table, 1)

        self.warning_label = QLabel("", self)
        self.warning_label.setObjectName("PlaceholderHint")
        self.warning_label.setWordWrap(True)
        layout.addWidget(self.warning_label)

        # 底部动作
        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.bilingual_check = QCheckBox("双语字幕（原文 + 译文）", self)
        self.bilingual_check.setToolTip("勾选后生成两行字幕并挂到播放器")
        self.bilingual_check.toggled.connect(self._on_bilingual_toggled)
        # 初始状态跟设置同步：否则"设置里开了双语、一键翻译出两行，面板里却显示未勾选"，
        # 用户会以为是两个不相干的开关。不传 settings 时保持未勾选（向后兼容）。
        if self._settings is not None:
            try:
                self.bilingual_check.setChecked(bool(self._settings.get("translate_bilingual", True)))
            except Exception:  # noqa: BLE001 - 读不到设置就不动默认
                pass
        actions.addWidget(self.bilingual_check)
        actions.addStretch(1)

        self.btn_retranslate = QPushButton("重新翻译", self)
        self.btn_retranslate.clicked.connect(self.start_translation)
        self.btn_edit = QPushButton("手动修正…", self)
        self.btn_edit.setToolTip("打开字幕编辑窗口修正译文，保存后立即生效")
        self.btn_edit.clicked.connect(self.edit_translation)
        self.btn_export_srt = QPushButton("导出 SRT…", self)
        self.btn_export_srt.clicked.connect(self.export_srt)
        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.accept)
        for button in (self.btn_retranslate, self.btn_edit, self.btn_export_srt, self.btn_close):
            actions.addWidget(button)
        layout.addLayout(actions)
        self._update_action_state()

    # ---- 数据 -----------------------------------------------------------
    def _load_source(self) -> None:
        if self.path is not None and not self._cues:
            self._cues = cues_from_srt_file(self.path)
        if self._cues:
            self.status_label.setText(f"共 {len(self._cues)} 条字幕，等待翻译")
        elif self.path is not None:
            self.status_label.setText("字幕文件里没有可解析的条目")

    @property
    def cues(self) -> list[SubtitleCue]:
        return list(self._cues)

    @property
    def result(self) -> TranslationResult | None:
        return self._result

    @property
    def output_path(self) -> Path | None:
        return self._output_path

    @staticmethod
    def _combo_code(combo: QComboBox) -> str:
        """取下拉当前的语言码。

        目标语言是 **editable** 下拉：用户手输（或在 editable 上用
        ``setCurrentText`` 设一个不在列表里的码）时，``currentIndex`` /
        ``currentData()`` **仍停在旧项上**（实测 Qt 6：``setCurrentText("th")``
        后 ``currentData()`` 还是上一项的 ``"en"``）。所以必须比较
        "显示文本 == 当前项的文本"，不一致就以文本为准 ——
        否则会把用户手输的语言码静默丢掉，或把 ``"None"`` 当语言码传给后端。
        """
        text = combo.currentText().strip()
        index = combo.currentIndex()
        if combo.isEditable() and (index < 0 or text != combo.itemText(index)):
            return text
        data = combo.currentData()
        if data is not None and str(data).strip():
            return str(data).strip()
        return text

    def languages(self) -> tuple[str, str]:
        return (
            self._combo_code(self.source_combo),
            self._combo_code(self.target_combo),
        )

    def selected_engine(self) -> str:
        return str(self.engine_combo.currentData())

    def selected_quality(self) -> str:
        return str(self.quality_combo.currentData())

    def options(self) -> TranslationOptions:
        return TranslationOptions.for_quality(self.selected_quality())

    # ---- 术语表 ---------------------------------------------------------
    def _refresh_glossary_table(self) -> None:
        terms = self.glossary.terms
        self.glossary_table.setRowCount(len(terms))
        for row, (source, target) in enumerate(terms.items()):
            self.glossary_table.setItem(row, 0, QTableWidgetItem(source))
            self.glossary_table.setItem(row, 1, QTableWidgetItem(target))
        self.glossary_hint.setText(f"共 {len(terms)} 条词条")

    def add_glossary_row(self) -> None:
        row = self.glossary_table.rowCount()
        self.glossary_table.insertRow(row)
        self.glossary_table.setItem(row, 0, QTableWidgetItem(""))
        self.glossary_table.setItem(row, 1, QTableWidgetItem(""))
        self.glossary_table.setCurrentCell(row, 0)
        self.glossary_hint.setText("填好源词/目标词后点「开始翻译」即生效")

    def remove_selected_terms(self) -> None:
        rows = sorted({index.row() for index in self.glossary_table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.glossary_table.removeRow(row)
        self._sync_glossary_from_table()

    def _sync_glossary_from_table(self) -> None:
        """把表格内容写回 :class:`Glossary`（忽略空行）。"""
        terms: dict[str, str] = {}
        for row in range(self.glossary_table.rowCount()):
            source_item = self.glossary_table.item(row, 0)
            target_item = self.glossary_table.item(row, 1)
            source = source_item.text().strip() if source_item is not None else ""
            target = target_item.text().strip() if target_item is not None else ""
            if source and target:
                terms[source] = target
        self.glossary = Glossary(terms)
        self.glossary_hint.setText(f"共 {len(terms)} 条词条")
        if self._glossary_path is not None:
            try:
                self.glossary.save(self._glossary_path)
            except OSError:
                _LOGGER.warning("术语表保存失败", exc_info=True)

    def set_glossary_terms(self, terms: dict[str, str]) -> None:
        """外部注入词表（测试/导入用）。"""
        self.glossary = Glossary(terms)
        self._refresh_glossary_table()

    def import_glossary(self) -> bool:
        path, _filter = QFileDialog.getOpenFileName(self, "导入术语表", "", "JSON (*.json)")
        return self.import_glossary_from(path) if path else False

    def import_glossary_from(self, path: str | Path) -> bool:
        loaded = Glossary()
        if not loaded.load(path):
            self.glossary_hint.setText(f"导入失败：{path}")
            return False
        self.set_glossary_terms(loaded.terms)
        self.glossary_hint.setText(f"已导入 {len(loaded)} 条词条")
        return True

    def export_glossary(self) -> bool:
        path, _filter = QFileDialog.getSaveFileName(self, "导出术语表", "glossary.json", "JSON (*.json)")
        return self.export_glossary_to(path) if path else False

    def export_glossary_to(self, path: str | Path) -> bool:
        self._sync_glossary_from_table()
        try:
            self.glossary.save(path)
        except OSError:
            self.glossary_hint.setText("导出失败（无法写入）")
            return False
        self.glossary_hint.setText(f"已导出到 {Path(path).name}")
        return True

    # ---- 翻译 -----------------------------------------------------------
    def resolved_engine(self) -> str:
        """面板下拉 + 设置合并后的**实际引擎**（``argos``/``opus``/``api``/``auto``…）。

        口径与 :meth:`make_service` 完全一致：面板显式选了具体引擎就用它，
        否则尊重设置页的 ``translate_engine``。两处共用这一个函数，
        避免"选服务按一套规则、界面提示按另一套规则"（那正是误报的来源）。
        """
        engine = self.selected_engine()
        configured = ""
        if self._settings is not None:
            try:
                configured = str(self._settings.get("translate_engine", "") or "").strip().lower()
            except Exception:  # noqa: BLE001 - 读不到就按面板选择
                configured = ""
        return engine if engine not in ("", "auto") else (configured or "auto")

    def make_service(self) -> TranslationService:
        """按当前界面状态建服务；后端不可用时抛可读错误。

        引擎来源优先级：面板下拉（显式选了 argos/whisper）→ 设置里的
        ``translate_engine``（argo``/opus``/api）→ ``auto``。
        面板下拉是"自动（优先 Argos）"时**不会覆盖**设置页的选择，
        否则用户在设置里选了"在线 API"却在面板被静默改回 argos。
        """
        if self._service_factory is not None:
            return self._service_factory(self.glossary, self.options(), self.selected_engine())
        src, dst = self.languages()
        backend = self.resolved_engine()
        return TranslationService.create(
            backend=backend,
            config=self._settings,
            glossary=self.glossary,
            options=self.options(),
            src=src,
            dst=dst,
        )

    def _resolve_glossary_path(self) -> Path | None:
        """决定术语表落盘路径：设置里的 ``glossary_path`` 优先，其次构造参数。

        1.3.0 把「术语词典」从面板搬到了 设置 → AI 字幕，所以设置是权威来源；
        但构造参数 ``glossary_path`` 必须继续生效（播放页仍在传它），因此这里
        是"设置非空才覆盖"，而不是替换掉参数。
        """
        configured = ""
        if self._settings is not None:
            try:
                configured = str(self._settings.get("glossary_path", "") or "").strip()
            except Exception:  # noqa: BLE001 - 设置不可读就沿用参数
                configured = ""
        if configured:
            return Path(configured)
        return self._glossary_path_param

    def _restore_last_pair(self) -> None:
        """从设置恢复上次的源/目标语言（不可用或没记录时保持默认）。"""
        if self._settings is None:
            return
        try:
            src = str(self._settings.get("translate_src", "") or "").strip()
            dst = str(self._settings.get("translate_dst", "") or "").strip()
        except Exception:  # noqa: BLE001 - 设置不可读就保持默认
            return
        for code, combo in ((src, self.source_combo), (dst, self.target_combo)):
            if not code:
                continue
            index = combo.findData(code)
            if index >= 0:
                combo.setCurrentIndex(index)
            elif combo.isEditable():
                # 手输过的语言码（不在 20 种常用语言里）也要能恢复
                combo.setCurrentText(code)

    def _restore_quality(self) -> None:
        """从设置恢复翻译质量档位（``translate_quality``，1.3.0 搬到设置页）。"""
        if self._settings is None:
            return
        try:
            quality = str(self._settings.get("translate_quality", "") or "").strip()
        except Exception:  # noqa: BLE001
            return
        index = self.quality_combo.findData(quality) if quality else -1
        if index >= 0:
            self.quality_combo.setCurrentIndex(index)

    def _remember_pair(self) -> None:
        """把当前方向写回设置，下次打开直接用。"""
        if self._settings is None:
            return
        src, dst = self.languages()
        if src == dst:
            return  # 同语言无意义，不记
        try:
            self._settings.set("translate_src", src)
            self._settings.set("translate_dst", dst)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("记住语言方向失败", exc_info=True)

    # ---- 方向可用性提示 -------------------------------------------------
    @staticmethod
    def _label(code: str) -> str:
        return LANGUAGE_LABELS.get(code, code)

    def _set_hint(self, text: str) -> None:
        self.pair_hint.setText(text)

    def refresh_pair_hint(self) -> bool:
        """检查当前语言方向**按实际引擎**是否可用，并把结果显示在面板上。

        返回 ``True`` 表示方向可用。

        为什么要按引擎判断（1.3.0 修的真实误报）：旧实现无条件用
        :func:`list_available_pairs`（只认 Argos 的 ``zh_en`` 目录）判断，
        于是选了「英语→日语 + 在线 API」也会提示"未安装 en_ja 语言包"——
        **在线 API 根本没有语言包概念**，这条提示把用户引到错误的修法上。

        现在的口径：
        * ``api``/``api-openai`` → 在线服务支持任意方向，直接 ✓（不查语言包）；
        * ``opus*`` → 查 ``opus_<src>_<dst>``（opus 的清单口径与 Argos 不同）；
        * ``whisper`` → 语音级翻译不需要语言包；
        * ``argos*``/``auto`` → 保持原有的 Argos 语言包检查（``auto`` 按 Argos
          判断，并在文案里写明，避免又变成"看不见的假设"）；
        * ``src == "auto"`` → 不拿 ``auto_xx`` 去查语言包，本地引擎要求先指定源语言。

        为什么要在打开面板/切语言时就算：实测用户选了 英语→中文（本机只装了
        zh_en），点「开始翻译」后跑完 68 条全失败，报错里一句都没提
        "语言包没装" —— 这是纯误导。
        """
        src, dst = self.languages()
        engine = self.resolved_engine()

        if engine in API_ENGINE_NAMES:
            if src == "auto":
                self._set_hint("✓ 在线 API 支持源语言自动识别（无需语言包）")
            else:
                self._set_hint(
                    f"✓ 在线 API 支持该方向（无需语言包）：{self._label(src)}→{self._label(dst)}"
                )
            return True

        if src == "auto":
            # 本地引擎必须先知道源语言才能选语言包；不要拿 "auto_xx" 去查目录
            self._set_hint(
                "源语言自动识别：本地引擎需要先指定源语言。"
                "请在「源语言」里选一个具体语言，或把引擎改成在线 API。"
            )
            return False

        if engine == BACKEND_WHISPER:
            self._set_hint(
                f"✓ 语音级翻译（Whisper）不需要语言包：{self._label(src)}→{self._label(dst)}"
                "（质量有限）"
            )
            return True

        if engine.startswith(BACKEND_OPUS):
            return self._refresh_opus_hint(src, dst)
        return self._refresh_argos_hint(src, dst, engine)

    def _refresh_argos_hint(self, src: str, dst: str, engine: str) -> bool:
        """Argos 语言包检查（原逻辑；``auto`` 也走这里并在文案里说明）。"""
        try:
            from app.services.player.translation_service import list_available_pairs

            installed = list_available_pairs()
        except Exception:  # noqa: BLE001 - 探测失败不应阻断面板
            self._set_hint("")
            return True

        suffix = "（引擎为自动，按本地 Argos 语言包判断）" if engine == "auto" else ""
        wanted = f"{src}_{dst}"
        if not installed:
            self._set_hint(
                "⚠ 本机还没有安装任何文本翻译语言包。请先在 设置 → AI 字幕 里安装，"
                "或把引擎改成在线 API / Whisper 语音级翻译（质量有限）。" + suffix
            )
            return False
        if wanted in installed:
            self._set_hint(f"✓ 语言方向可用：{wanted}（已装：{'、'.join(installed)}）{suffix}")
            return True

        self._set_hint(
            f"⚠ 未安装 {self._label(src)}→{self._label(dst)}（{wanted}）语言包。"
            f"已装的只有：{'、'.join(installed)}。"
            f"请安装 {wanted}，或把上面两个语言改成已装的方向。{suffix}"
        )
        return False

    def _refresh_opus_hint(self, src: str, dst: str) -> bool:
        """opus-mt 语言对检查：清单口径是 ``opus_<src>_<dst>``，**不是** Argos 的。"""
        try:
            from app.services.player.translate_backend import installed_opus_pairs

            installed = installed_opus_pairs()
        except Exception:  # noqa: BLE001 - 老版本没有该函数/探测失败：不阻断面板
            _LOGGER.debug("opus 语言对探测失败，跳过提示", exc_info=True)
            self._set_hint("")
            return True

        wanted = f"opus_{src}_{dst}"
        if wanted in installed:
            self._set_hint(
                f"✓ opus 语言方向可用：{wanted}（已装：{'、'.join(installed)}）"
            )
            return True

        have = f"已装的只有：{'、'.join(installed)}。" if installed else "本机还没有安装任何 opus 模型。"
        self._set_hint(
            f"⚠ 未安装 {self._label(src)}→{self._label(dst)}（{wanted}）本地模型。{have}"
            f"请把 opus-mt（CT2）模型放到 models/translate/{wanted}，"
            f"或把引擎改成在线 API / Argos。"
        )
        return False

    def start_translation(self) -> bool:
        """启动后台翻译。返回是否真的启动了（没有字幕/正在跑 → False）。"""
        if not self._cues:
            self.status_label.setText("没有可翻译的字幕")
            return False
        if self._thread is not None and self._thread.isRunning():
            self.status_label.setText("翻译进行中…")
            return False
        self._sync_glossary_from_table()
        self._remember_pair()
        try:
            service = self.make_service()
        except Exception as exc:  # noqa: BLE001 - 缺模型要让用户看到原因
            self.status_label.setText(str(exc) if str(exc) else MSG_NO_MODEL)
            self.warning_label.setText(str(exc))
            self._update_action_state()
            return False

        src, dst = self.languages()
        self.progress.setValue(0)
        self.status_label.setText(f"翻译中：0/{len(self._cues)} 条")
        self.btn_start.setEnabled(False)
        self.btn_retranslate.setEnabled(False)

        thread = _TranslateThread(service, self._cues, src, dst, self)
        thread.progressed.connect(self._on_progress)
        thread.translated.connect(self._on_translated)
        thread.failed.connect(self._on_failed)
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        thread.start()
        return True

    def _on_progress(self, done: int, total: int) -> None:
        percent = int(done / total * 100) if total else 0
        self.progress.setValue(max(0, min(100, percent)))
        self.status_label.setText(f"翻译中：{done}/{total} 条")

    def _on_translated(self, result: object) -> None:
        if isinstance(result, TranslationResult):
            self.apply_result(result)

    def _on_failed(self, message: str) -> None:
        self.status_label.setText("翻译失败")
        self.warning_label.setText(message)
        self._update_action_state()

    def _on_thread_finished(self) -> None:
        self._thread = None
        self._update_action_state()

    def apply_result(self, result: TranslationResult) -> None:
        """把结果铺到预览表（线程回调和测试都走这里）。"""
        self._result = result
        self.progress.setValue(100)
        self.status_label.setText(f"完成：{result.stats.summary()}")
        self._rebuild_preview()
        warnings = list(result.warnings)
        if result.stats.failed:
            warnings.insert(0, f"{result.stats.failed} 条失败（已保留原文，可手动修正后再导出）")
        self.warning_label.setText("；".join(warnings[:6]))
        self._write_output()
        self._update_action_state()
        self.translation_finished.emit(result)

    def _rebuild_preview(self) -> None:
        rows = self._result.pairs() if self._result is not None else []
        self.preview_table.setRowCount(len(rows))
        for index, (source, target, status) in enumerate(rows):
            source_item = QTableWidgetItem(source)
            target_item = QTableWidgetItem(target)
            status_item = QTableWidgetItem(STATUS_LABELS.get(status, status))
            if status == "failed":
                for item in (source_item, target_item, status_item):
                    item.setForeground(COLOR_FAILED)
            elif status == "suspect":
                for item in (source_item, target_item, status_item):
                    item.setForeground(COLOR_SUSPECT)
            self.preview_table.setItem(index, 0, source_item)
            self.preview_table.setItem(index, 1, target_item)
            self.preview_table.setItem(index, 2, status_item)

    # ---- 产出 -----------------------------------------------------------
    def default_output_path(self) -> Path | None:
        if self.path is None:
            return None
        _src, dst = self.languages()
        return self.path.with_suffix(f".{dst}.srt")

    def _write_output(self) -> None:
        """落一份译文 SRT 到默认路径（导出/手动修正都以它为工作文件）。"""
        if self._result is None or self.path is None:
            return
        target = self.default_output_path()
        if target is None:
            return
        try:
            write_text_atomic(target, self._result.to_srt(renumber=True))
            self._output_path = target
        except OSError:
            _LOGGER.warning("写译文 SRT 失败", exc_info=True)

    def export_srt(self) -> bool:
        if self._result is None:
            self.status_label.setText("还没有译文可导出")
            return False
        default = self.default_output_path() or Path("translated.srt")
        path, _filter = QFileDialog.getSaveFileName(self, "导出译文 SRT", str(default), "SRT (*.srt)")
        return self.export_to(path) if path else False

    def export_to(self, path: str | Path) -> bool:
        if self._result is None:
            return False
        try:
            destination = write_text_atomic(path, self._result.to_srt(renumber=True))
        except OSError:
            self.status_label.setText("导出失败（无法写入）")
            return False
        self._output_path = destination
        self.status_label.setText(f"已导出：{destination.name}")
        return True

    def bilingual_text(self) -> str:
        return self._result.bilingual_srt(renumber=True) if self._result is not None else ""

    def bilingual_path(self) -> Path | None:
        if self.path is None or self._result is None:
            return None
        return self.path.with_suffix(".bilingual.srt")

    def _remember_bilingual(self, checked: bool) -> None:
        """把双语开关写回设置，让"一键翻译"和面板共用同一个选择。"""
        if self._settings is None:
            return
        try:
            self._settings.set("translate_bilingual", bool(checked))
        except Exception:  # noqa: BLE001 - 保存失败不影响本次勾选
            pass

    def _on_bilingual_toggled(self, checked: bool) -> None:
        self._remember_bilingual(checked)
        path = self.bilingual_path()
        if not checked:
            self.bilingual_changed.emit(None)
            return
        if path is None:
            self.bilingual_check.setChecked(False)
            return
        try:
            write_text_atomic(path, self.bilingual_text())
        except OSError:
            self.warning_label.setText("双语字幕写入失败")
            return
        self.bilingual_changed.emit(str(path))

    def edit_translation(self) -> None:
        """手动修正：打开已有的字幕编辑窗口（改完回调重新挂载）。"""
        from app.ui.pages.player.subtitle_edit_dialog import SubtitleEditDialog

        target = self._output_path or self.default_output_path()
        if target is None or not Path(target).is_file():
            self.warning_label.setText("还没有译文文件可编辑，请先翻译")
            return
        dialog = SubtitleEditDialog(str(target), on_saved=self._on_saved, parent=self)
        dialog.show()

    def _update_action_state(self) -> None:
        has_result = self._result is not None
        running = self._thread is not None and self._thread.isRunning()
        self.btn_start.setEnabled(not running)
        self.btn_retranslate.setEnabled(not running and bool(self._cues))
        self.btn_export_srt.setEnabled(has_result)
        self.btn_edit.setEnabled(bool(self._output_path))
        self.bilingual_check.setEnabled(has_result)

    # ---- 关闭 -----------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._thread is not None and self._thread.isRunning():
            self._thread.request_stop()
            self._thread.wait(2000)
        super().closeEvent(event)
