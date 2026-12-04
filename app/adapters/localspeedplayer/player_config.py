# 迁移来源：LocalSpeedPlayer/src/local_speed_player/config.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""全局常量与应用目录解析。

本模块只存放常量与路径工具，不依赖 Qt，便于单元测试。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "LocalSpeedPlayer"
APP_DISPLAY_NAME = "LocalSpeedPlayer 本地视频倍速播放器"
APP_VERSION = "1.2.1"

# ---------------------------------------------------------------------------
# 倍速核心常量（全部以"百分之一倍"为单位的整数为唯一真相来源）
# ---------------------------------------------------------------------------
SPEED_MIN = 0.25
SPEED_MAX = 6.00
SPEED_DEFAULT = 1.00
SPEED_STEP = 0.10

SPEED_UNITS_MIN = int(round(SPEED_MIN * 100))   # 25
SPEED_UNITS_MAX = int(round(SPEED_MAX * 100))   # 600
SPEED_UNITS_STEP = int(round(SPEED_STEP * 100))  # 10

# 常用预设档位
SPEED_PRESETS = [0.5, 0.8, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0]

# 支持的视频后缀（仅用于文件选择器过滤与拖拽判断，不代表一定能解码）
VIDEO_EXTENSIONS = [
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".m4v", ".mpg", ".mpeg", ".ts", ".m2ts", ".rmvb", ".3gp", ".ogv",
]
SUBTITLE_EXTENSIONS = [".srt", ".ass", ".ssa", ".sub", ".vtt"]
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS + [".mp3", ".aac", ".flac", ".wav", ".m4a", ".ogg"]

SEEK_STEP_SECONDS = 5.0
VOLUME_STEP = 5

# ---------------------------------------------------------------------------
# V1.1 字幕常量
# ---------------------------------------------------------------------------
# 字幕时间偏移步长（秒）与范围
SUB_DELAY_STEP = 0.1
SUB_DELAY_MIN = -30.0
SUB_DELAY_MAX = 30.0

# 文字字幕缩放（mpv sub-scale）；ASS 内部样式可能覆盖该值
SUB_SCALE_MIN = 0.5
SUB_SCALE_MAX = 2.5
SUB_SCALE_STEP = 0.1
SUB_SCALE_DEFAULT = 1.0

# 文件名语言后缀（用于"同目录同名"外挂字幕匹配时的排序偏好）
SUBTITLE_PREFERRED_LANGS = ("zh", "chi", "chs", "sc", "cn", "zh-cn", "zh-hans", "zh-hant", "cht", "tc")

# 外挂字幕编码候选（顺序即尝试顺序）
SUBTITLE_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16")

# 播放列表：视频扩展名用于目录导入过滤（不含音频）
PLAYLIST_EXTENSIONS = VIDEO_EXTENSIONS

# ---------------------------------------------------------------------------
# V1.2 本地 AI 字幕常量
# ---------------------------------------------------------------------------
# 支持的模型档位（faster-whisper 多语言模型名）
AI_MODEL_SIZES = ("tiny", "base", "small", "medium", "large-v3")
AI_DEFAULT_MODEL = "small"
AI_ALLOWED_LANGUAGES = ("auto", "zh", "en")
AI_DEFAULT_LANGUAGE = "auto"
AI_ALLOWED_DEVICES = ("auto", "cuda", "cpu")
AI_DEFAULT_DEVICE = "auto"

# 实时模式的音频分片（秒）与相邻分片重叠（秒）
AI_CHUNK_SECONDS = 12.0
AI_CHUNK_OVERLAP_SECONDS = 1.0
# 实时模式向前预读目标（秒）——"尽可能提前识别后续片段"
AI_READAHEAD_SECONDS = 20.0
# 音频采样率（Whisper 要求 16k 单声道）
AI_SAMPLE_RATE = 16000
# 相邻分片合并时，若文本相同且时间重叠超过该比例则去重
AI_MERGE_DEDUP_IOU = 0.6
# 单条字幕最短/最长时长（秒），过滤掉异常碎片
AI_SEGMENT_MIN_SECONDS = 0.30
AI_SEGMENT_MAX_SECONDS = 30.0
# 低于该 no-speech 概率的片段直接丢弃（避免把静音识别成文字）
AI_NO_SPEECH_THRESHOLD = 0.60

# ---------------------------------------------------------------------------
# V1.2.1 字幕显示模式 / 样式 / 字幕库
# ---------------------------------------------------------------------------
# 字幕语言显示模式（真正切换"显示什么"，而不是只改按钮文字）
SUB_MODE_OFF = "off"
SUB_MODE_ZH = "zh"
SUB_MODE_EN = "en"
SUB_MODE_BILINGUAL = "zh-en"
SUB_MODES = (SUB_MODE_OFF, SUB_MODE_ZH, SUB_MODE_EN, SUB_MODE_BILINGUAL)
SUB_MODE_LABELS = {
    SUB_MODE_OFF: "关闭字幕",
    SUB_MODE_ZH: "中文",
    SUB_MODE_EN: "英文",
    SUB_MODE_BILINGUAL: "中英双语",
}
SUB_MODE_DEFAULT = SUB_MODE_ZH

# 字幕生成状态（写入缓存，供"自动加载/继续识别"判断）
SUB_STATUS_EMPTY = "empty"          # 还没开始
SUB_STATUS_PARTIAL = "partial"      # 部分完成（可继续识别）
SUB_STATUS_COMPLETE = "complete"    # 完整完成
SUB_STATUS_FAILED = "failed"        # 生成失败

# 字幕样式取值范围（存进 settings.json 的 subtitle_style 段）
SUB_FONT_SIZE_ZH_MIN, SUB_FONT_SIZE_ZH_MAX, SUB_FONT_SIZE_ZH_DEFAULT = 20, 96, 42
SUB_FONT_SIZE_EN_MIN, SUB_FONT_SIZE_EN_MAX, SUB_FONT_SIZE_EN_DEFAULT = 16, 80, 32
# 垂直位置：0 = 贴住画面底部，100 = 贴住画面顶部（默认贴近底部）
SUB_POSITION_MIN, SUB_POSITION_MAX, SUB_POSITION_DEFAULT = 0, 100, 6
# 行间距（双语两行之间额外空隙，按中文字号的百分比计）
SUB_LINE_SPACING_MIN, SUB_LINE_SPACING_MAX, SUB_LINE_SPACING_DEFAULT = 0.0, 1.5, 0.15
# 背景不透明度：0 = 全透明（只有描边），1 = 纯黑背景
SUB_BG_OPACITY_MIN, SUB_BG_OPACITY_MAX, SUB_BG_OPACITY_DEFAULT = 0.0, 1.0, 0.45
# 描边宽度（像素，随视频高度缩放；0 = 无描边）
SUB_OUTLINE_MIN, SUB_OUTLINE_MAX, SUB_OUTLINE_DEFAULT = 0, 8, 3
# 字体大小随视频高度缩放的基准高度（在此高度下 1 号 = 1 px）
SUB_STYLE_BASE_HEIGHT = 720

# V1.2.2 中/英字幕**各自独立**的位置偏移（相对视频显示区域的百分比）
#   * *_x > 0 = 向右，< 0 = 向左（相对水平居中位置）
#   * *_y > 0 = 向上，< 0 = 向下（相对"垂直位置 position"确定的基准线）
# 四种偏移互不影响：动中文不会动英文，反之亦然。
# 最终渲染时统一换算到 1280x720 的 ASS 虚拟坐标空间，并收敛到可见区域内。
SUB_POS_OFFSET_MIN, SUB_POS_OFFSET_MAX, SUB_POS_OFFSET_DEFAULT = -50, 50, 0
# 方向按钮/单步微调的步长（百分比）
SUB_POS_OFFSET_STEP = 2

# --------------------------------------------------------------------------- #
# AI 字幕覆盖层的**坐标空间**（V1.2.1 修复"生成了却不显示"）
#
# mpv 的 ``osd-overlay <id> ass-events <data>`` 在不显式给出 res_x/res_y 时，
# ASS 坐标空间**不是**视频分辨率、也**不是** osd-dimensions 报出来的尺寸，
# 而是一个固定的 1280x720 虚拟空间；mpv 再把整个虚拟空间等比缩放到视频显示区。
#
# 实测证据（1920x1080 视频、DPR 1.5、视频控件 998x550 逻辑像素）：
#   mpv.osd_dimensions        = {'w': 1497, 'h': 825}   <- 物理像素，**不是**坐标空间
#   \an5\pos(  0,   0)  -> 渲染帧 (  15,   16) 左右
#   \an5\pos(748, 412)  -> 渲染帧 (1121,  616)
#   \an5\pos(960, 540)  -> 渲染帧 (1439,  808)
#   两点拟合：渲染帧坐标 = 1.5 x pos （且 offset ~0），即坐标空间 = 1920/1.5 x 1080/1.5
#                                                          = 1280 x 720
#   \an5\pos(1400,800) / \an5\pos(1497,825) -> 完全不可见（超出 1280x720）
#
# 换一个窗口尺寸（osd_dimensions 变成 1920x825）实测坐标空间仍是 1280x720，
# 说明它是**与窗口无关的固定默认值**。
#
# 结论：所有 \pos() 坐标与字号都必须按这个 1280x720 空间计算，再由 mpv 缩放。
# 好处是"字号/位置随窗口与全屏自动等比缩放"，正是需求所要的行为。
SUB_OSD_SPACE_W = 1280
SUB_OSD_SPACE_H = 720
# 可选字体（Windows 常见中文字体优先）
SUB_FONT_CHOICES = (
    "Microsoft YaHei", "Microsoft YaHei UI", "SimHei", "SimSun",
    "Noto Sans CJK SC", "Source Han Sans SC", "Arial",
)
SUB_FONT_DEFAULT = "Microsoft YaHei"
SUB_TEXT_COLOR_DEFAULT = "#FFFFFF"
SUB_OUTLINE_COLOR_DEFAULT = "#000000"

# 字幕库文件名的语言后缀（导出时使用）
SUB_FILE_SUFFIX = {
    SUB_MODE_ZH: "zh",
    SUB_MODE_EN: "en",
    SUB_MODE_BILINGUAL: "zh-en",
}


def is_frozen() -> bool:
    """是否运行在 PyInstaller 冻结环境。"""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """返回程序根目录（源码运行时为项目根，打包后为 exe 所在目录）。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    # [迁移修正 QA S3] 新位置：app/adapters/localspeedplayer/player_config.py
    #   parents[0]=localspeedplayer  [1]=adapters  [2]=app  [3]=项目根
    # 旧项目层级是 config.py->local_speed_player->src->根（parents[2]），
    # 直接搬过来会少一级，导致 vendor_dir 指到 app\vendor\mpv（假路径）。
    return Path(__file__).resolve().parents[3]


def resource_dir() -> Path:
    """返回只读资源目录（打包后为 _MEIPASS）。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", app_root()))
    return app_root()


def is_portable_mode() -> bool:
    """便携模式：程序目录下存在 portable.flag 时，配置与日志写在程序目录。"""
    try:
        return (app_root() / "portable.flag").exists()
    except OSError:
        return False


def data_dir() -> Path:
    """配置/日志/历史记录所在目录。

    [迁移] UnifiedMedia 改动点（本文件唯一改动）：
    数据根改由与 ``app.bootstrap.paths`` 一致的规则决定
    （``UNIFIEDMEDIA_HOME`` > ``%LOCALAPPDATA%\\UnifiedMedia``），
    不再写入旧项目的 ``LocalSpeedPlayer`` 目录，避免两套程序互相污染配置。
    便携模式（``portable.flag``）语义保持不变。
    """
    if is_portable_mode():
        base = app_root() / "userdata"
    else:
        override = os.environ.get("UNIFIEDMEDIA_HOME")
        if override:
            base = Path(override)
        else:
            local = os.environ.get("LOCALAPPDATA") or str(Path.home())
            base = Path(local) / "UnifiedMedia"
    base.mkdir(parents=True, exist_ok=True)
    return base


def log_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_file() -> Path:
    """设置文件路径。

    可用环境变量 ``LSP_SETTINGS_FILE`` 覆盖 —— **测试/验收脚本必须用它**：
    否则脚本会把 ``subtitle_dir`` 之类的临时值写进用户真实配置，导致用户
    原有字幕库"凭空消失"（V1.2.1 验收脚本踩过这个坑，见 DECISIONS D-039）。
    """
    override = os.environ.get("LSP_SETTINGS_FILE")
    if override:
        return Path(override)
    return data_dir() / "settings.json"


def history_file() -> Path:
    return data_dir() / "history.json"


def vendor_dir() -> Path:
    r"""第三方二进制（libmpv-2.dll 等）所在目录。

    [迁移修正 QA S3/S4] 新工程把 DLL 放在 ``<项目根>\lib\mpv``（见
    ``app/bootstrap/libmpv_env.py`` 与 docs/ENVIRONMENT.md）。
    这里优先返回真实位置，``vendor`` 仅作向后兼容回退。
    """
    candidate = app_root() / "lib" / "mpv"
    if candidate.is_dir():
        return candidate
    legacy = app_root() / "vendor"
    if legacy.is_dir():
        return legacy
    return candidate


# ---------------------------------------------------------------------------
# V1.2 AI 字幕路径解析
# ---------------------------------------------------------------------------
def ai_models_dir() -> Path:
    """AI 模型缓存目录。

    默认放在程序目录下的 ``models/``（便于便携与离线复用）；
    可用设置项 ``ai_models_dir`` 覆盖到其它磁盘。
    """
    override = os.environ.get("LSP_AI_MODELS_DIR")
    if override:
        return Path(override)
    return app_root() / "models"


def ai_cache_dir() -> Path:
    """AI 字幕片段缓存目录（默认在应用数据目录下）。"""
    d = data_dir() / "ai_subtitles"
    d.mkdir(parents=True, exist_ok=True)
    return d


# V1.2.1：统一字幕数据目录。默认放 D 盘，便于与播放器程序目录分离；
# D 盘不可用时自动回退到应用数据目录（绝不因为路径不可写而让功能失效）。
SUBTITLE_LIBRARY_PREFERRED = r"D:\Data\MediaTools\LocalSpeedPlayer\Subtitles"


def subtitle_library_dir() -> Path:
    """AI 生成字幕的统一存储目录（可用设置项 ``subtitle_dir`` 覆盖）。"""
    override = os.environ.get("LSP_SUBTITLE_DIR")
    if override:
        try:
            p = Path(override)
            p.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass
    preferred = Path(SUBTITLE_LIBRARY_PREFERRED)
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = data_dir() / "Subtitles"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def resolve_subtitle_dir(override: str = "") -> Path:
    """按用户设置在统一目录与自定义目录之间选择（覆盖值不可写时回退）。"""
    text = (override or "").strip()
    if text:
        try:
            p = Path(text)
            p.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass
    return subtitle_library_dir()


def translate_models_dir() -> Path:
    """**可选中→英文本翻译模型**的存放目录（AI 模型目录下的独立子目录）。

    注意：这是"可选增强"组件（见 ``ai_subtitles/textmodel.py``）。
    默认英文字幕方案复用 Whisper 语音翻译，**不需要**本目录存在。
    """
    return ai_models_dir() / "translate" / "opus-mt-zh-en-ct2-int8"


def ai_runtime_dir() -> Path:
    """打包后随程序分发的 AI worker 运行时目录（含 asr_worker.exe）。"""
    return app_root() / "ai_runtime"


def find_ai_python() -> str | None:
    """定位运行 AI worker 的 Python 解释器。

    顺序：
    1. 环境变量 ``LSP_AI_PYTHON``（显式指定，最高优先级）；
    2. 程序目录旁的便携 AI 运行时（``ai_runtime/python.exe``）；
    3. 开发环境下的项目内隔离虚拟环境 ``.venv_ai``。

    没有找到时返回 ``None``，由上层给出"需要安装 AI 运行时"的提示。
    """
    env = os.environ.get("LSP_AI_PYTHON")
    if env and Path(env).is_file():
        return env
    root = app_root()
    for candidate in (
        root / "ai_runtime" / "python.exe",
        root.parent / "ai_runtime" / "python.exe",
        root / ".venv_ai" / "Scripts" / "python.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def find_ai_worker_exe() -> str | None:
    """定位打包好的独立 ASR worker 可执行文件（onedir）。"""
    root = app_root()
    for candidate in (
        root / "ai_runtime" / "asr_worker" / "asr_worker.exe",
        root / "ai_runtime" / "asr_worker.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None
