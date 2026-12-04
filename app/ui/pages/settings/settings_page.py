"""设置页（V6 / I5）：可写、原子落盘、即时生效、重启保留。

与 V1 的"只读展示"不同：每个控件都是**可编辑**的，改动通过
`SettingsService.set()` + `save()`（原子写）落到 `config\\settings.json`，
并在 `apply_all()` 里把能即时生效的项立刻推给正在运行的服务。

约束：
- 不做业务逻辑（不下载、不播放），只读写配置；
- 敏感项（Cookie 路径 / API Key）展示时始终脱敏或用密码框；
- 代理提供"测试连通"按钮：格式校验同步做，DNS/TCP/SOCKS5 握手在后台线程做
  （不联网抓页面、不占 UI 线程），SOCKS5 不可用时自动降级到同端口 HTTP；
- 「在线翻译 API」分组只**复用** `translate_backend` 里已有的常量/预设/后端类，
  不在这里另立一套默认值（避免两处默认值漂移）。

隐私：``api_key`` 只落到本机 ``config\\settings.json``（不在仓库内），
不进日志、不进 git。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.bootstrap.paths import AppPaths
from app.services.downloader.instagram_scanner import (
    InstagramScanError,
    cookie_file_has_instagram_login,
    default_instagram_cookie_file,
    import_instagram_cookies,
)
from app.services.downloader.proxy_manager import (
    ProxyProbeResult,
    parse_proxy,
    validate_proxy,
)
from app.services.player import translate_backend as tb
from app.services.settings.settings_service import (
    CONCURRENCY_MAX,
    CONCURRENCY_MIN,
    QUALITY_CHOICES,
    SPEED_MAX_PERCENT,
    SPEED_MIN_PERCENT,
    SettingsService,
    _as_bool,
    default_settings,
    redact,
)
from app.ui.pages.player.translation_panel import (
    LANGUAGE_CHOICES as TRANSLATE_LANGUAGE_CHOICES,
    QUALITY_CHOICES as TRANSLATE_QUALITY_CHOICES,
)
from app.ui.widgets.section_header import SectionHeader

AI_MODEL_SIZES: tuple[str, ...] = ("tiny", "base", "small", "medium")
AI_DEVICES: tuple[str, ...] = ("auto", "cuda", "cpu")
AI_LANGUAGES: tuple[str, ...] = ("zh", "en", "auto")
TRANSLATE_MODES: tuple[str, ...] = ("语音级翻译（内置，质量有限）", "高精度翻译（需装模型）")
LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

#: 代理探测的单次连接/握手超时（秒）。探测在后台线程里跑，这个值只影响"多久出结论"。
PROXY_PROBE_TIMEOUT_S: float = 3.0

#: 正在跑的代理探测线程（强引用：QThread 被 GC 会让进程直接崩）。
_LIVE_PROBE_WORKERS: list["_ProxyProbeWorker"] = []


class _ProxyProbeWorker(QThread):
    """后台跑一次代理探测，结果通过信号回主线程。

    为什么必须有这一层：``validate_proxy`` 会做域名解析 + TCP 连接 + SOCKS5
    握手，最坏要等满超时；在 UI 线程里同步跑就是"点一下界面卡 3 秒"。
    """

    finished_with = Signal(object)

    def __init__(self, raw: str) -> None:
        super().__init__()
        self._raw = raw

    def run(self) -> None:  # noqa: D102 - QThread 接口
        try:
            result = validate_proxy(self._raw, timeout=PROXY_PROBE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - 探测异常也要给用户一句话
            result = ProxyProbeResult(
                ok=False,
                stage="error",
                message=f"代理探测异常：{type(exc).__name__}: {exc}",
                requested=self._raw,
            )
        self.finished_with.emit(result)

#: 文本翻译引擎（key, 界面文字）。key 与 ``translate_backend.BACKEND_*`` 对齐，
#: 默认 ``argos`` —— 与老版本 `auto`（先 argos 后 whisper）的实际结果一致，
#: 因此新增这一项**不改变已有用户的行为**。
TRANSLATE_ENGINES: tuple[tuple[str, str], ...] = (
    ("argos", "Argos（本地离线，默认）"),
    ("opus", "opus-mt（本地离线，质量更好）"),
    ("api", "在线 API（需联网 + Key，质量最好）"),
)
DEFAULT_TRANSLATE_ENGINE: str = "argos"
_TRANSLATE_ENGINE_KEYS: tuple[str, ...] = tuple(key for key, _label in TRANSLATE_ENGINES)

#: 在线 API 超时范围（秒）：推理模型单次实测 3–30s，给到 1 小时便于慢网关
API_TIMEOUT_MIN_S: int = 5
API_TIMEOUT_MAX_S: int = 3600

#: 隐私提示：在线翻译会把字幕全文外发，必须明说。
API_PRIVACY_HINT: str = (
    "字幕全文会发送到你配置的服务商，请注意内容隐私；纯离线请选 Argos 或 Opus。"
)

#: 失败降级到在线的隐私提示（默认**不勾**，勾了就是显式同意外发字幕）。
FALLBACK_ONLINE_PRIVACY_HINT: str = (
    "注意：勾选后本地翻译失败会把字幕内容发送到在线服务商"
)


def _default_provider_key() -> str:
    """默认服务商 = base_url 恰好是本机网关的那条预设（不另立硬编码 key）。"""
    for preset in tb.API_PROVIDER_PRESETS:
        if preset.base_url == tb.DEFAULT_API_BASE_URL:
            return preset.key
    return tb.API_PROVIDER_PRESETS[0].key if tb.API_PROVIDER_PRESETS else "custom"


API_DEFAULT_PROVIDER: str = _default_provider_key()


class SettingsPage(QWidget):
    """统一设置页（可写）。"""

    def __init__(
        self,
        settings: SettingsService | None = None,
        *,
        paths: AppPaths | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsPage")
        self._logger = logging.getLogger("unifiedmedia.ui.settings")
        self.settings = settings
        self.paths = paths
        # 载入时不要把用户已存的 Base URL / 模型覆盖成预设值（切换信号由程序触发）
        self._suspend_api_autofill: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        self.header = SectionHeader("设置", "所有改动立即保存（原子写），重启后保留", self)
        self.btn_apply = QPushButton("保存并应用", self)
        self.btn_apply.setObjectName("PrimaryButton")
        self.btn_apply.clicked.connect(self.apply_all)
        self.header.add_trailing(self.btn_apply)
        root.addWidget(self.header)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("PlaceholderHint")
        root.addWidget(self.status_label)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget(self.scroll)
        container.setObjectName("PageRoot")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(10)

        layout.addWidget(self._build_download_group())
        layout.addWidget(self._build_player_group())
        layout.addWidget(self._build_ai_group())
        layout.addWidget(self._build_api_group())
        layout.addWidget(self._build_appearance_group())
        layout.addStretch(1)
        self.scroll.setWidget(container)
        self.scroll_area = self.scroll  # V1 用例兼容别名
        root.addWidget(self.scroll, 1)

        self.reload_from_settings()

    # ---- 分组 -----------------------------------------------------------
    def _group(self, title: str) -> tuple[QFrame, QFormLayout]:
        frame = QFrame(self)
        frame.setObjectName("ContentPanel")
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(12, 8, 12, 10)
        outer.setSpacing(6)
        caption = QLabel(title, frame)
        caption.setObjectName("SectionTitle")
        outer.addWidget(caption)
        form = QFormLayout()
        form.setSpacing(6)
        outer.addLayout(form)
        return frame, form

    def _build_download_group(self) -> QWidget:
        frame, form = self._group("下载")

        row = QHBoxLayout()
        self.input_download_dir = QLineEdit(frame)
        self.input_download_dir.setMinimumWidth(180)
        row.addWidget(self.input_download_dir, 1)
        btn_browse = QPushButton("浏览…", frame)
        btn_browse.clicked.connect(self.browse_download_dir)
        row.addWidget(btn_browse)
        form.addRow("下载目录", self._wrap(row))

        self.spin_concurrency = QSpinBox(frame)
        self.spin_concurrency.setRange(CONCURRENCY_MIN, CONCURRENCY_MAX)
        form.addRow("并发任务数", self.spin_concurrency)

        self.combo_quality = QComboBox(frame)
        self.combo_quality.addItems(list(QUALITY_CHOICES))
        form.addRow("默认画质", self.combo_quality)

        proxy_row = QHBoxLayout()
        self.input_proxy = QLineEdit(frame)
        self.input_proxy.setPlaceholderText("http://127.0.0.1:7890 或 socks5://…")
        self.input_proxy.setMinimumWidth(160)
        proxy_row.addWidget(self.input_proxy, 1)
        self.btn_proxy_test = QPushButton("测试连通", frame)
        self.btn_proxy_test.clicked.connect(self.test_proxy)
        proxy_row.addWidget(self.btn_proxy_test)
        # 后台探测线程：DNS/TCP/SOCKS 握手都可能慢，不能占 UI 线程
        self._proxy_worker: _ProxyProbeWorker | None = None
        form.addRow("代理", self._wrap(proxy_row))

        self.proxy_status = QLabel("", frame)
        self.proxy_status.setObjectName("PlaceholderHint")
        form.addRow("", self.proxy_status)

        cookie_row = QHBoxLayout()
        self.input_cookie_file = QLineEdit(frame)
        self.input_cookie_file.setMinimumWidth(160)
        self.input_cookie_file.setPlaceholderText("cookies.txt 路径（留空不使用）")
        cookie_row.addWidget(self.input_cookie_file, 1)
        btn_cookie = QPushButton("选择…", frame)
        btn_cookie.clicked.connect(self.browse_cookie_file)
        cookie_row.addWidget(btn_cookie)
        form.addRow("Cookies（敏感）", self._wrap(cookie_row))

        self.cookie_masked = QLabel("", frame)
        self.cookie_masked.setObjectName("PlaceholderHint")
        form.addRow("", self.cookie_masked)

        # Instagram 登录态：只做「导入 cookies.txt」这条确定性路径（导入即校验）。
        # 目标路径固定为 <数据根>/cookies/instagram-cookies.txt，扫描器直接读它，
        # 不再让用户手填路径（填错会在扫描时才炸，且很难自诊断）。
        instagram_row = QHBoxLayout()
        self.instagram_status = QLabel("", frame)
        self.instagram_status.setObjectName("PlaceholderHint")
        self.instagram_status.setWordWrap(True)
        instagram_row.addWidget(self.instagram_status, 1)
        self.btn_instagram_login = QPushButton("导入 Instagram cookies.txt", frame)
        self.btn_instagram_login.clicked.connect(self.import_instagram_cookies)
        instagram_row.addWidget(self.btn_instagram_login)
        form.addRow("Instagram 登录", self._wrap(instagram_row))
        return frame

    def _build_player_group(self) -> QWidget:
        frame, form = self._group("播放器")

        self.combo_hwdec = QComboBox(frame)
        self.combo_hwdec.addItems(["auto-safe", "auto", "no", "d3d11va", "nvdec"])
        form.addRow("硬解", self.combo_hwdec)

        self.spin_volume = QSpinBox(frame)
        self.spin_volume.setRange(0, 100)
        form.addRow("默认音量", self.spin_volume)

        self.spin_speed = QSpinBox(frame)
        self.spin_speed.setRange(SPEED_MIN_PERCENT, SPEED_MAX_PERCENT)
        self.spin_speed.setSuffix(" %")
        form.addRow("默认倍速", self.spin_speed)

        self.spin_subtitle_scale = QSpinBox(frame)
        self.spin_subtitle_scale.setRange(50, 250)
        self.spin_subtitle_scale.setSuffix(" %")
        form.addRow("字幕字号", self.spin_subtitle_scale)

        self.check_remember_position = QCheckBox("记住每个文件的播放位置（断点续播）", frame)
        form.addRow("断点续播", self.check_remember_position)
        return frame

    def _build_ai_group(self) -> QWidget:
        frame, form = self._group("AI 字幕")

        self.combo_ai_model = QComboBox(frame)
        self.combo_ai_model.addItems(list(AI_MODEL_SIZES))
        form.addRow("模型档位", self.combo_ai_model)

        self.combo_ai_device = QComboBox(frame)
        self.combo_ai_device.addItems(list(AI_DEVICES))
        form.addRow("推理设备", self.combo_ai_device)

        self.combo_ai_language = QComboBox(frame)
        self.combo_ai_language.addItems(list(AI_LANGUAGES))
        form.addRow("识别语言", self.combo_ai_language)

        self.combo_translate_mode = QComboBox(frame)
        self.combo_translate_mode.addItems(list(TRANSLATE_MODES))
        form.addRow("翻译方式", self.combo_translate_mode)

        # 文本翻译引擎：**独立下拉**，不动上面「翻译方式」的既有序号语义
        # （translate_mode 只有 text/voice 两档，序号被既有测试与播放页依赖）。
        self.combo_translate_engine = QComboBox(frame)
        for engine_key, engine_label in TRANSLATE_ENGINES:
            self.combo_translate_engine.addItem(engine_label, engine_key)
        self.combo_translate_engine.setToolTip(
            "argos = 本地 Argos（离线，默认）；opus = 本地 opus-mt（离线，质量更好）；"
            "api = 在线大模型（需联网 + API Key，质量最好）"
        )
        form.addRow("文本翻译引擎", self.combo_translate_engine)

        # ---- 翻译方向 / 质量 / 术语词典 / 失败降级（1.3.0 从翻译面板搬进来）----
        # 语言表与翻译面板**共用同一份**（从 translation_panel import）：
        # 两处各写一份迟早会漂移，用户就会看到"设置里有印地语、面板里没有"。
        self.combo_translate_src = QComboBox(frame)
        for label, code in TRANSLATE_LANGUAGE_CHOICES:
            self.combo_translate_src.addItem(label, code)
        self.combo_translate_src.setToolTip(
            "auto = 自动识别；本地引擎（Argos/Opus）需要指定具体源语言"
        )
        form.addRow("源语言", self.combo_translate_src)

        self.combo_translate_dst = QComboBox(frame)
        for label, code in TRANSLATE_LANGUAGE_CHOICES:
            if code == "auto":
                continue  # 目标语言不能是"自动识别"
            self.combo_translate_dst.addItem(label, code)
        # 可手输：语言不设上限，下拉只是常用项（在线 API 能翻的方向远多于列表）
        self.combo_translate_dst.setEditable(True)
        self.combo_translate_dst.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_translate_dst.setToolTip("可直接输入任意语言码（如 ja / th / hi）")
        form.addRow("目标语言", self.combo_translate_dst)

        self.combo_translate_quality = QComboBox(frame)
        for label, code in TRANSLATE_QUALITY_CHOICES:
            self.combo_translate_quality.addItem(label, code)
        self.combo_translate_quality.setToolTip(
            "fast = 窗口 4（最快）；standard = 窗口 8 + 重试；fine = 窗口 12 + 重试"
        )
        form.addRow("翻译质量", self.combo_translate_quality)

        glossary_row = QHBoxLayout()
        self.input_glossary_path = QLineEdit(frame)
        self.input_glossary_path.setMinimumWidth(180)
        self.input_glossary_path.setPlaceholderText("术语词典 JSON 路径（留空不使用）")
        glossary_row.addWidget(self.input_glossary_path, 1)
        self.btn_glossary_browse = QPushButton("浏览…", frame)
        self.btn_glossary_browse.clicked.connect(self.browse_glossary_path)
        glossary_row.addWidget(self.btn_glossary_browse)
        form.addRow("术语词典", self._wrap(glossary_row))

        self.check_translate_bilingual = QCheckBox("双语字幕（原文在上、译文在下）", frame)
        self.check_translate_bilingual.setToolTip(
            "勾选后字幕显示两行；未译到的条目只显示原文一行（不会重复）。"
            "取消则只显示译文"
        )
        form.addRow("字幕显示", self.check_translate_bilingual)

        self.check_translate_fallback = QCheckBox("本地翻译失败时自动降级（换下一个可用后端）", frame)
        self.check_translate_fallback.setToolTip(
            "失败不伪装成功：降级会在结果里留下记录，仍失败的条目保留原文"
        )
        form.addRow("失败自动降级", self.check_translate_fallback)

        # 默认**不勾**：勾选等于允许把字幕全文发给在线服务商，必须是显式选择
        self.check_translate_fallback_online = QCheckBox("允许本地失败时改用在线服务", frame)
        self.check_translate_fallback_online.setToolTip(FALLBACK_ONLINE_PRIVACY_HINT)
        form.addRow("", self.check_translate_fallback_online)

        self.label_fallback_privacy = QLabel(FALLBACK_ONLINE_PRIVACY_HINT, frame)
        self.label_fallback_privacy.setObjectName("TranslateFallbackPrivacyHint")
        self.label_fallback_privacy.setWordWrap(True)
        form.addRow("", self.label_fallback_privacy)

        # 控件的初始状态也取 default_settings()：没有注入设置服务时（单测/预览），
        # 界面必须仍显示"真实默认值"，而不是 Qt 控件的默认（未勾选 + 第一项）。
        ui_defaults = default_settings()
        src_index = self.combo_translate_src.findData(ui_defaults["translate_src"])
        if src_index >= 0:
            self.combo_translate_src.setCurrentIndex(src_index)
        dst_index = self.combo_translate_dst.findData(ui_defaults["translate_dst"])
        if dst_index >= 0:
            self.combo_translate_dst.setCurrentIndex(dst_index)
        quality_index = self.combo_translate_quality.findData(ui_defaults["translate_quality"])
        if quality_index >= 0:
            self.combo_translate_quality.setCurrentIndex(quality_index)
        self.check_translate_bilingual.setChecked(ui_defaults["translate_bilingual"])
        self.check_translate_fallback.setChecked(ui_defaults["translate_fallback_enabled"])
        self.check_translate_fallback_online.setChecked(
            ui_defaults["translate_fallback_allow_online"]
        )

        self.input_ai_python = QLineEdit(frame)
        self.input_ai_python.setPlaceholderText("留空则自动探测 .venv_ai / ai_runtime")
        form.addRow("AI 运行时", self.input_ai_python)

        # ★ 缺陷 1：把**实际解析出的绝对路径**显示出来（打包态与源码态不同：
        #   打包态模型与 .venv_ai 随包放在 exe 同级），解析失败给可操作提示。
        self.label_ai_python_resolved = QLabel("", frame)
        self.label_ai_python_resolved.setObjectName("AiPythonResolved")
        self.label_ai_python_resolved.setWordWrap(True)
        self.label_ai_python_resolved.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("实际运行时", self.label_ai_python_resolved)

        self.label_ai_models_resolved = QLabel("", frame)
        self.label_ai_models_resolved.setObjectName("AiModelsResolved")
        self.label_ai_models_resolved.setWordWrap(True)
        self.label_ai_models_resolved.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("实际模型目录", self.label_ai_models_resolved)

        self.label_ai_hint = QLabel("", frame)
        self.label_ai_hint.setObjectName("AiPathHint")
        self.label_ai_hint.setWordWrap(True)
        self.label_ai_hint.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("", self.label_ai_hint)
        return frame

    def _build_api_group(self) -> QWidget:
        """「在线翻译 API」分组：服务商 / Base URL / 模型 / Key / 超时 / 测试连通。

        默认值、预设、探测逻辑全部复用 ``app.services.player.translate_backend``，
        本页只负责把界面值搬进设置字典（键名：``api_provider`` / ``api_base_url`` /
        ``api_model`` / ``api_key`` / ``api_timeout_s``）。
        """
        frame, form = self._group("在线翻译 API")

        self.combo_api_provider = QComboBox(frame)
        for preset in tb.API_PROVIDER_PRESETS:
            self.combo_api_provider.addItem(preset.label, preset.key)
        self.combo_api_provider.currentIndexChanged.connect(self._on_api_provider_changed)
        form.addRow("服务商", self.combo_api_provider)

        self.input_api_base_url = QLineEdit(frame)
        self.input_api_base_url.setPlaceholderText(tb.DEFAULT_API_BASE_URL)
        self.input_api_base_url.setMinimumWidth(200)
        form.addRow("Base URL", self.input_api_base_url)

        self.combo_api_model = QComboBox(frame)
        self.combo_api_model.setEditable(True)  # 允许手填服务商的任意模型名
        self.combo_api_model.addItems(list(tb.GATEWAY_MODELS))
        self.combo_api_model.setCurrentText(tb.DEFAULT_API_MODEL)
        form.addRow("模型", self.combo_api_model)

        key_row = QHBoxLayout()
        self.input_api_key = QLineEdit(frame)
        self.input_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_api_key.setPlaceholderText("留空则不发 Authorization（本机网关通常不需要）")
        self.input_api_key.setMinimumWidth(180)
        key_row.addWidget(self.input_api_key, 1)
        self.check_api_key_show = QCheckBox("显示", frame)
        self.check_api_key_show.setToolTip("临时明文显示 Key（只影响本窗口，不改已保存的值）")
        self.check_api_key_show.toggled.connect(self._toggle_api_key_visibility)
        key_row.addWidget(self.check_api_key_show)
        form.addRow("API Key", self._wrap(key_row))

        self.spin_api_timeout = QSpinBox(frame)
        self.spin_api_timeout.setRange(API_TIMEOUT_MIN_S, API_TIMEOUT_MAX_S)
        self.spin_api_timeout.setSuffix(" 秒")
        self.spin_api_timeout.setValue(int(tb.DEFAULT_API_TIMEOUT_S))
        form.addRow("超时", self.spin_api_timeout)

        test_row = QHBoxLayout()
        self.btn_api_test = QPushButton("测试连通", frame)
        self.btn_api_test.setToolTip("用当前界面值请求一次 /models，确认地址/Key/模型可用")
        self.btn_api_test.clicked.connect(self.test_api_connectivity)
        test_row.addWidget(self.btn_api_test)
        test_row.addStretch(1)
        form.addRow("连通性", self._wrap(test_row))

        self.api_status = QLabel("", frame)
        self.api_status.setObjectName("ApiStatus")
        self.api_status.setWordWrap(True)
        self.api_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("", self.api_status)

        self.label_api_privacy = QLabel(API_PRIVACY_HINT, frame)
        self.label_api_privacy.setObjectName("ApiPrivacyHint")
        self.label_api_privacy.setWordWrap(True)
        form.addRow("", self.label_api_privacy)
        return frame

    def _toggle_api_key_visibility(self, checked: bool) -> None:
        """「显示」复选框：临时切明文，不影响已保存的值。"""
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self.input_api_key.setEchoMode(mode)

    def _on_api_provider_changed(self, index: int) -> None:
        """切换服务商时自动填入该预设的 Base URL 与模型。

        ``custom`` 预设的两个字段是空串：这时**保留用户已填内容**（清空等于
        替他丢数据），只让预设非空的字段覆盖。
        """
        if self._suspend_api_autofill:
            return
        preset = tb.api_preset(str(self.combo_api_provider.itemData(index) or ""))
        if preset is None:
            return
        if preset.base_url:
            self.input_api_base_url.setText(preset.base_url)
        if preset.model:
            self.combo_api_model.setCurrentText(preset.model)

    def test_api_connectivity(self) -> None:
        """用当前界面值探测在线 API；**任何异常都只落到状态标签，不让点击崩界面**。"""
        base_url = self.input_api_base_url.text().strip()
        model = self.combo_api_model.currentText().strip()
        api_key = self.input_api_key.text().strip()
        timeout_s = float(self.spin_api_timeout.value())

        if not base_url:
            self.api_status.setText(
                f"未填写 Base URL：请先选择服务商，或手动填写（例如 {tb.DEFAULT_API_BASE_URL}）"
            )
            return

        self.api_status.setText("正在测试…")
        try:
            backend = tb.ApiTranslateBackend(
                base_url=base_url,
                model=model or None,
                api_key=api_key,
                timeout_s=timeout_s,
            )
            result = backend.probe(src="en", dst="zh")
            available = bool(getattr(result, "available", False))
            detail = str(getattr(result, "reason", "") or "").strip()
        except Exception as exc:  # noqa: BLE001 - 网络/依赖/配置千奇百怪，一律转成可读文字
            self._logger.exception("在线翻译 API 探测失败")
            self.api_status.setText(f"测试失败：{type(exc).__name__}: {exc}")
            return

        if available:
            self.api_status.setText(f"可用：{detail or model or '(未指定模型)'}")
        else:
            self.api_status.setText(f"不可用：{detail or '未知原因（未收到可读错误）'}")

    # ---- AI 路径解析展示（缺陷 1）----------------------------------------
    def refresh_ai_paths(self) -> None:
        """刷新"实际运行时 / 实际模型目录"两行（显示绝对路径，失败给提示）。"""
        from app.bootstrap import paths as app_paths

        settings = self.settings
        python_res = app_paths.ai_python(settings)
        models_res = app_paths.models_dir(settings)

        if python_res.found:
            self.label_ai_python_resolved.setText(
                f"{python_res.path}（来源：{python_res.source}）"
            )
            self.label_ai_python_resolved.setStyleSheet("")
        else:
            self.label_ai_python_resolved.setText("未找到 AI 运行时")
            self.label_ai_python_resolved.setStyleSheet("color: #f59e0b;")

        if models_res.found:
            translate = models_res.path / "translate"
            extra = "（含 translate 语言包）" if translate.is_dir() else "（未找到 translate 语言包）"
            self.label_ai_models_resolved.setText(
                f"{models_res.path}（来源：{models_res.source}）{extra}"
            )
            self.label_ai_models_resolved.setStyleSheet("")
        else:
            self.label_ai_models_resolved.setText("未找到模型目录")
            self.label_ai_models_resolved.setStyleSheet("color: #f59e0b;")

        hints: list[str] = []
        if not python_res.found:
            hints.append(python_res.hint)
        if not models_res.found:
            hints.append(models_res.hint)
        self.label_ai_hint.setText("；".join(hints))
        self.label_ai_hint.setVisible(bool(hints))

    def _build_appearance_group(self) -> QWidget:
        frame, form = self._group("外观与日志")

        self.combo_theme = QComboBox(frame)
        self.combo_theme.addItems(["dark", "light"])
        form.addRow("主题", self.combo_theme)

        self.combo_language = QComboBox(frame)
        self.combo_language.addItems(["zh_CN"])
        form.addRow("界面语言", self.combo_language)

        self.combo_log_level = QComboBox(frame)
        self.combo_log_level.addItems(list(LOG_LEVELS))
        form.addRow("日志级别", self.combo_log_level)

        log_row = QHBoxLayout()
        self.btn_open_logs = QPushButton("打开日志目录", frame)
        self.btn_open_logs.clicked.connect(self.open_log_dir)
        log_row.addWidget(self.btn_open_logs)
        self.btn_copy_diag = QPushButton("复制诊断信息", frame)
        self.btn_copy_diag.clicked.connect(self.copy_diagnostics)
        log_row.addWidget(self.btn_copy_diag)
        log_row.addStretch(1)
        form.addRow("日志", self._wrap(log_row))
        return frame

    def _wrap(self, layout) -> QWidget:  # noqa: ANN001
        holder = QWidget(self)
        holder.setLayout(layout)
        layout.setContentsMargins(0, 0, 0, 0)
        return holder

    @staticmethod
    def _combo_code(combo: QComboBox, fallback: str) -> str:
        """取下拉当前的语言码（editable 下拉手输时 ``currentData()`` 会失效）。

        Qt 6 实测：editable 下拉用 ``setCurrentText("ja")`` 设一个不在列表里的
        语言码时，``currentIndex`` / ``currentData()`` **仍停在旧项**上，
        只看 ``currentData()`` 会把用户手输的目标语言静默吞掉（存成 zh）。
        因此"显示文本 ≠ 当前项文本"时以文本为准。
        """
        text = combo.currentText().strip()
        index = combo.currentIndex()
        if combo.isEditable() and (index < 0 or text != combo.itemText(index)):
            return text or fallback
        data = combo.currentData()
        if data is not None and str(data).strip():
            return str(data).strip()
        return text or fallback

    # ---- 载入 / 保存 ----------------------------------------------------
    def reload_from_settings(self) -> None:
        """把配置读进控件（构造与外部修改后调用）。"""
        if self.settings is None:
            return
        get = self.settings.get
        self.input_download_dir.setText(str(get("download_dir", "") or ""))
        self.spin_concurrency.setValue(int(get("concurrency", 3) or 3))
        quality = str(get("quality", QUALITY_CHOICES[0]))
        if quality in QUALITY_CHOICES:
            self.combo_quality.setCurrentText(quality)
        self.input_proxy.setText(str(get("proxy", "") or ""))
        self.input_cookie_file.setText(str(get("cookie_file", "") or ""))
        self._refresh_cookie_mask()
        self._refresh_instagram_status()

        hwdec = str(get("hwdec", "auto-safe") or "auto-safe")
        if self.combo_hwdec.findText(hwdec) >= 0:
            self.combo_hwdec.setCurrentText(hwdec)
        self.spin_volume.setValue(int(get("volume", 100) or 0))
        self.spin_speed.setValue(int(get("speed_percent", 100) or 100))
        self.spin_subtitle_scale.setValue(int(get("subtitle_scale_percent", 100) or 100))
        self.check_remember_position.setChecked(bool(get("remember_position", True)))

        model = str(get("ai_model_size", "small"))
        if self.combo_ai_model.findText(model) >= 0:
            self.combo_ai_model.setCurrentText(model)
        device = str(get("ai_device", "auto"))
        if self.combo_ai_device.findText(device) >= 0:
            self.combo_ai_device.setCurrentText(device)
        language = str(get("ai_language", "zh"))
        if self.combo_ai_language.findText(language) >= 0:
            self.combo_ai_language.setCurrentText(language)

        # 翻译方式：以前只写不读（重启后总回到"语音级"），且默认值在已装文本级模型时
        # 仍选语音级 —— 等于开箱即用拿到较差的那条路。这里补上回读 + 智能默认。
        stored_mode = str(get("translate_mode", "") or "").strip().lower()
        if stored_mode in ("text", "voice"):
            self.combo_translate_mode.setCurrentIndex(1 if stored_mode == "text" else 0)
        else:
            try:
                from app.services.player.translate_backend import find_translate_models_dir

                has_text_model = find_translate_models_dir() is not None
            except Exception:  # noqa: BLE001 - 探测失败不应影响设置页渲染
                has_text_model = False
            self.combo_translate_mode.setCurrentIndex(1 if has_text_model else 0)

        self.input_ai_python.setText(str(get("ai_python", "") or ""))

        # 文本翻译引擎（新增键）：缺失/非法值一律回落 argos，老用户行为不变
        engine = str(get("translate_engine", "") or "").strip().lower()
        if engine not in _TRANSLATE_ENGINE_KEYS:
            engine = DEFAULT_TRANSLATE_ENGINE
        engine_index = self.combo_translate_engine.findData(engine)
        if engine_index >= 0:
            self.combo_translate_engine.setCurrentIndex(engine_index)

        # ---- 翻译方向 / 质量 / 术语词典 / 失败降级（1.3.0）----
        # 默认值一律取 default_settings()（与 settings_service 同一份），
        # 本页不写第二份默认值 —— 两份默认值漂移正是 1.2.0 的坑。
        translate_defaults = default_settings()

        src = str(
            get("translate_src", translate_defaults["translate_src"])
            or translate_defaults["translate_src"]
        ).strip()
        src_index = self.combo_translate_src.findData(src)
        if src_index >= 0:
            self.combo_translate_src.setCurrentIndex(src_index)

        dst = str(
            get("translate_dst", translate_defaults["translate_dst"])
            or translate_defaults["translate_dst"]
        ).strip()
        dst_index = self.combo_translate_dst.findData(dst)
        if dst_index >= 0:
            self.combo_translate_dst.setCurrentIndex(dst_index)
        elif dst:
            # 手输/旧配置里的语言码不在常用列表里：原样显示，而不是偷偷改成默认
            self.combo_translate_dst.setCurrentText(dst)

        quality = str(
            get("translate_quality", translate_defaults["translate_quality"])
            or translate_defaults["translate_quality"]
        ).strip()
        quality_index = self.combo_translate_quality.findData(quality)
        if quality_index >= 0:
            self.combo_translate_quality.setCurrentIndex(quality_index)

        self.input_glossary_path.setText(str(get("glossary_path", "") or ""))
        self.check_translate_bilingual.setChecked(
            _as_bool(
                get("translate_bilingual", translate_defaults["translate_bilingual"]),
                translate_defaults["translate_bilingual"],
            )
        )
        self.check_translate_fallback.setChecked(
            _as_bool(
                get("translate_fallback_enabled", translate_defaults["translate_fallback_enabled"]),
                translate_defaults["translate_fallback_enabled"],
            )
        )
        self.check_translate_fallback_online.setChecked(
            _as_bool(
                get(
                    "translate_fallback_allow_online",
                    translate_defaults["translate_fallback_allow_online"],
                ),
                translate_defaults["translate_fallback_allow_online"],
            )
        )

        # 在线翻译 API：缺失时用 translate_backend 的默认值（不在本页写死第二份）
        self._suspend_api_autofill = True  # 程序置位不得覆盖用户已存的服务商/地址/模型
        try:
            provider = str(get("api_provider", "") or "").strip()
            provider_index = self.combo_api_provider.findData(provider)
            if provider_index < 0:
                provider_index = max(self.combo_api_provider.findData(API_DEFAULT_PROVIDER), 0)
            self.combo_api_provider.setCurrentIndex(provider_index)

            self.input_api_base_url.setText(
                str(get("api_base_url", "") or "").strip() or tb.DEFAULT_API_BASE_URL
            )
            self.combo_api_model.setCurrentText(
                str(get("api_model", "") or "").strip() or tb.DEFAULT_API_MODEL
            )
            self.input_api_key.setText(str(get("api_key", "") or ""))
            try:
                timeout_s = int(
                    float(get("api_timeout_s", tb.DEFAULT_API_TIMEOUT_S) or tb.DEFAULT_API_TIMEOUT_S)
                )
            except (TypeError, ValueError):
                timeout_s = int(tb.DEFAULT_API_TIMEOUT_S)
            self.spin_api_timeout.setValue(timeout_s)
            self.check_api_key_show.setChecked(False)  # 重新载入后回到密码框
        finally:
            self._suspend_api_autofill = False

        theme = str(get("theme", "dark"))
        if self.combo_theme.findText(theme) >= 0:
            self.combo_theme.setCurrentText(theme)
        level = str(get("log_level", "INFO"))
        if self.combo_log_level.findText(level) >= 0:
            self.combo_log_level.setCurrentText(level)

        self.refresh_ai_paths()

    def collect(self) -> dict[str, object]:
        """把控件值收集成配置字典。"""
        translate_defaults = default_settings()
        return {
            "download_dir": self.input_download_dir.text().strip(),
            "concurrency": self.spin_concurrency.value(),
            "quality": self.combo_quality.currentText(),
            "proxy": self.input_proxy.text().strip(),
            "cookie_file": self.input_cookie_file.text().strip(),
            "hwdec": self.combo_hwdec.currentText(),
            "volume": self.spin_volume.value(),
            "speed_percent": self.spin_speed.value(),
            "subtitle_scale_percent": self.spin_subtitle_scale.value(),
            "remember_position": self.check_remember_position.isChecked(),
            "ai_model_size": self.combo_ai_model.currentText(),
            "ai_device": self.combo_ai_device.currentText(),
            "ai_language": self.combo_ai_language.currentText(),
            "translate_mode": "text" if self.combo_translate_mode.currentIndex() == 1 else "voice",
            "translate_engine": str(
                self.combo_translate_engine.currentData() or DEFAULT_TRANSLATE_ENGINE
            ),
            # 翻译方向 / 质量 / 术语词典 / 失败降级（1.3.0）
            "translate_src": self._combo_code(
                self.combo_translate_src, translate_defaults["translate_src"]
            ),
            "translate_dst": self._combo_code(
                self.combo_translate_dst, translate_defaults["translate_dst"]
            ),
            "translate_quality": str(
                self.combo_translate_quality.currentData()
                or translate_defaults["translate_quality"]
            ),
            "glossary_path": self.input_glossary_path.text().strip(),
            "translate_bilingual": self.check_translate_bilingual.isChecked(),
            "translate_fallback_enabled": self.check_translate_fallback.isChecked(),
            "translate_fallback_allow_online": self.check_translate_fallback_online.isChecked(),
            "ai_python": self.input_ai_python.text().strip(),
            # 在线翻译 API（api_key 只落本机 settings.json，不进日志/仓库）
            "api_provider": str(self.combo_api_provider.currentData() or API_DEFAULT_PROVIDER),
            "api_base_url": self.input_api_base_url.text().strip(),
            "api_model": self.combo_api_model.currentText().strip(),
            "api_key": self.input_api_key.text().strip(),
            "api_timeout_s": self.spin_api_timeout.value(),
            "theme": self.combo_theme.currentText(),
            "log_level": self.combo_log_level.currentText(),
        }

    def apply_all(self) -> bool:
        """保存到 settings.json（原子写）并更新提示。返回是否成功。"""
        if self.settings is None:
            self.status_label.setText("未注入设置服务")
            return False
        values = self.collect()
        try:
            self.settings.update(values)
            self.settings.save()
        except OSError as exc:
            self._logger.exception("保存设置失败")
            self.status_label.setText(f"保存失败：{exc}")
            return False
        self._refresh_cookie_mask()
        self.refresh_ai_paths()
        self.status_label.setText("已保存并应用（重启后仍保留）")
        return True

    # ---- 动作 -----------------------------------------------------------
    def set_download_dir(self, path: str) -> None:
        self.input_download_dir.setText(path)

    def browse_download_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择下载目录", self.input_download_dir.text())
        if folder:
            self.input_download_dir.setText(folder)

    def browse_cookie_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "选择 cookies.txt", "", "文本文件 (*.txt);;所有文件 (*.*)")
        if path:
            self.input_cookie_file.setText(path)
            self._refresh_cookie_mask()

    def browse_glossary_path(self) -> None:
        """选择术语词典 JSON（1.3.0 从翻译面板搬进设置）。"""
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择术语词典", "", "JSON (*.json);;所有文件 (*.*)"
        )
        if path:
            self.input_glossary_path.setText(path)

    def _refresh_cookie_mask(self) -> None:
        raw = self.input_cookie_file.text().strip()
        if not raw:
            self.cookie_masked.setText("未设置（不使用 Cookie）")
            return
        masked = str(redact({"cookie_file": raw})["cookie_file"])
        self.cookie_masked.setText(f"已设置：{masked}")

    # ---- Instagram 登录态（只做导入，不内嵌浏览器）----------------------
    def _refresh_instagram_status(self) -> None:
        """显示 Instagram 登录态现状（路径固定，不给用户手填错的机会）。"""
        target = default_instagram_cookie_file()
        if cookie_file_has_instagram_login(target):
            self.instagram_status.setText(f"已就绪：{target}")
        elif target.exists():
            self.instagram_status.setText(f"文件存在但缺 sessionid：{target}（请重新导出）")
        else:
            self.instagram_status.setText("未导入（Instagram 扫描 / 下载需要它，点右侧导入）")

    def import_instagram_cookies(self) -> None:
        """导入 Instagram cookies.txt → ``<数据根>/cookies/instagram-cookies.txt``。

        只做「导入 + 校验」：导出 / 登录由用户的浏览器完成。原因见移植报告 D 段——
        QtWebEngine 的 cookie 读取是异步信号且必须真的走一次 instagram.com 登录，
        离线测试覆盖不到；与其做一个可能悄悄失败的按钮，不如把这条确定性路径做扎实。
        """
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "选择 Instagram cookies.txt",
            "",
            "文本文件 (*.txt);;所有文件 (*.*)",
        )
        if not path:
            return
        try:
            target = import_instagram_cookies(path)
        except InstagramScanError as exc:
            self.instagram_status.setText(f"导入失败：{exc}")
            return
        self.instagram_status.setText(f"已导入：{target}")

    def test_proxy(self) -> None:
        """校验代理格式（同步）并探测连通（后台线程，不阻塞界面）。

        分工刻意的：
        - **格式**是纯本地判断（微秒级），同步给结论——点了就有反馈；
        - **DNS / TCP / SOCKS5 握手**放到 :class:`_ProxyProbeWorker`，最坏
          等满 ``PROXY_PROBE_TIMEOUT_S`` 也不会冻界面；
        - 探测结果用 ``validate_proxy`` 的结构化结果渲染，SOCKS5 被自动降级
          到同端口 HTTP 时会在文字里说清楚最终用的是哪个串。
        """
        raw = self.input_proxy.text().strip()
        if not raw:
            self.proxy_status.setText("未设置代理（直连）")
            return
        endpoint = parse_proxy(raw)
        if endpoint is None:
            self.proxy_status.setText(
                "无效的代理地址（需要 http://host:port 或 socks5://host:port）"
            )
            return
        if self._proxy_worker is not None and self._proxy_worker.isRunning():
            return
        self.btn_proxy_test.setEnabled(False)
        self.proxy_status.setText(f"正在测试代理连通：{endpoint.host}:{endpoint.port}…")
        worker = _ProxyProbeWorker(raw)
        worker.finished_with.connect(self._on_proxy_probe_done)
        worker.finished.connect(worker.deleteLater)
        _LIVE_PROBE_WORKERS.append(worker)
        worker.finished.connect(lambda: self._forget_probe_worker(worker))
        self._proxy_worker = worker
        worker.start()

    def _forget_probe_worker(self, worker: "_ProxyProbeWorker") -> None:
        if worker in _LIVE_PROBE_WORKERS:
            _LIVE_PROBE_WORKERS.remove(worker)

    def _on_proxy_probe_done(self, result: ProxyProbeResult) -> None:
        self._proxy_worker = None
        self.btn_proxy_test.setEnabled(True)
        if result.ok:
            head = "代理可用"
        else:
            head = f"代理不可用（{result.stage_label}阶段）"
        text = f"{head}：{result.message}"
        if result.downgraded:
            text += f"（实际使用 {result.effective_proxy}）"
        self.proxy_status.setText(text)

    def open_log_dir(self) -> None:
        target = Path(self.paths.logs_dir) if self.paths is not None else None
        if target is None or not target.is_dir():
            self.status_label.setText("日志目录不可用")
            return
        try:
            import os

            os.startfile(str(target))  # noqa: S606
        except OSError as exc:
            self.status_label.setText(f"打开失败：{exc}")

    def copy_diagnostics(self) -> None:
        """复制诊断信息（版本 + 最近 50 行日志）。"""
        from PySide6.QtGui import QGuiApplication

        from app.bootstrap.diagnostics import runtime_info

        lines = [f"{key}={value}" for key, value in runtime_info().items()]
        if self.paths is not None:
            log_file = Path(self.paths.log_file)
            if log_file.is_file():
                text = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
                lines.append("--- 最近日志 ---")
                lines.extend(text)
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText("\n".join(lines))
        self.status_label.setText("诊断信息已复制到剪贴板")
