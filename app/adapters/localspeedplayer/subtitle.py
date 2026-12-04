# 迁移来源：LocalSpeedPlayer/src/local_speed_player/services/subtitle.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""字幕文件处理：编码识别 / 转换 与"同目录同名"外挂字幕发现。

设计原则（与项目安全边界一致）：
- **只读用户字幕**：绝不修改、重命名或移动源字幕文件；
- 仅当源字幕不是 UTF-8 时，才把**文本内容**转写为 UTF-8 的缓存文件
  （写入应用数据目录 ``subs_cache/``），再交给播放内核，从而杜绝中文乱码；
- 同名匹配是纯文件系统判断，不扫描其它目录，也不会误加载同目录其它课程的字幕。

本模块不依赖 Qt、不依赖 mpv，可被单元测试 100% 覆盖。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .player_config import SUBTITLE_ENCODINGS, SUBTITLE_EXTENSIONS, SUBTITLE_PREFERRED_LANGS, data_dir
from .logging_util import get_logger

logger = get_logger("subtitle")

CACHE_KEEP_FILES = 80


# --------------------------------------------------------------------------- 基础
def is_subtitle_file(path: str | Path) -> bool:
    try:
        return Path(path).suffix.lower() in SUBTITLE_EXTENSIONS
    except (TypeError, ValueError):
        return False


def detect_encoding(raw: bytes) -> str:
    """按 BOM -> UTF-8 -> GB18030 -> Big5 的顺序判定文本编码。"""
    if not raw:
        return "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    for enc in ("gb18030", "big5"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    # GB18030 面向的是简体中文课程字幕，作为最终兜底最不容易乱码
    return "gb18030"


def read_subtitle_text(path: str | Path) -> tuple[str, str]:
    """读取字幕文本；返回 ``(text, encoding)``。无法解码时用替换字符兜底，不抛异常。"""
    raw = Path(path).read_bytes()
    enc = detect_encoding(raw)
    try:
        return raw.decode(enc), enc
    except (UnicodeDecodeError, LookupError):
        return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


# --------------------------------------------------------------------------- 交给 mpv
def _cache_dir() -> Path:
    d = data_dir() / "subs_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prune_cache(directory: Path) -> int:
    """把缓存目录裁剪到 ``CACHE_KEEP_FILES`` 个以内；返回**删除失败的个数**。

    为什么要返回失败数：Windows 上文件被杀软扫描/仍被句柄占用时 ``unlink`` 会
    抛 ``OSError``。原实现把异常静默吞掉，于是"裁剪没做到位"这件事在日志里
    完全看不见，缓存会无声膨胀。返回值让调用方能把这种情况报出来
    （V1.2.2 由此修掉一处"单测偶发失败、真机静默膨胀"的问题）。
    """
    failed = 0
    try:
        files = sorted(
            (p for p in directory.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[CACHE_KEEP_FILES:]:
            try:
                old.unlink()
            except OSError as exc:
                failed += 1
                logger.debug("清理字幕缓存失败 %s: %s", old, exc)
    except OSError as exc:
        failed += 1
        logger.debug("扫描字幕缓存目录失败 %s: %s", directory, exc)
    return failed


def prepare_for_mpv(path: str | Path, cache_dir: Path | None = None) -> str:
    """返回可直接交给 mpv 的字幕路径。

    - UTF-8 / UTF-8-BOM：原样返回原文件路径（不产生任何副本）；
    - 其它编码（GBK / GB18030 / Big5 …）：转成 UTF-8 写入缓存目录后返回缓存路径。
    """
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError as exc:
        logger.warning("读取字幕失败 %s: %s", p, exc)
        return str(p)

    enc = detect_encoding(raw)
    if enc in ("utf-8", "utf-8-sig"):
        # BOM 会干扰部分字幕解析器，去掉 BOM 后落到缓存
        if enc == "utf-8":
            return str(p)

    text, enc = read_subtitle_text(p)
    if enc == "utf-8":
        return str(p)

    directory = Path(cache_dir) if cache_dir else _cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(
        os.path.normcase(str(p.resolve())).encode("utf-8", "replace") + raw[:4096]
    ).hexdigest()[:8]
    out = directory / f"{p.stem}.{digest}.utf8{p.suffix}"
    try:
        out.write_text(text.lstrip("\ufeff"), encoding="utf-8")
    except OSError as exc:
        logger.warning("写入字幕缓存失败 %s: %s", out, exc)
        return str(p)
    left = _prune_cache(directory)
    if left:
        # 不假装成功：删不掉就说出来（多为文件仍被占用/被杀软扫描）
        logger.warning("字幕缓存清理未完成，仍有 %d 个文件无法删除（可能被占用）", left)
    logger.info("字幕编码 %s -> UTF-8 缓存：%s", enc, out.name)
    return str(out)


# --------------------------------------------------------------------------- 同名匹配
def _suffix_rank(sub_path: Path, video_stem: str) -> tuple[int, int, str]:
    """排序键：完全同名优先，其次优先语言（zh/chi/...），最后按名称。"""
    sub_stem = sub_path.stem
    lower = sub_stem.lower()
    vs = video_stem.lower()
    exact = 0 if lower == vs else 1
    lang_part = lower[len(vs):].lstrip(".").split(".")[0] if lower.startswith(vs) else ""
    if exact == 0:
        lang_rank = 0
    elif lang_part in SUBTITLE_PREFERRED_LANGS:
        lang_rank = 1
    else:
        lang_rank = 2
    return (exact, lang_rank, lower)


# 语言后缀 -> mpv 语言标签（用于让字幕菜单显示可读的语言）
_LANG_TAGS = {
    "zh": "chi", "chs": "chi", "cht": "chi", "chi": "chi", "sc": "chi", "tc": "chi",
    "cn": "chi", "zh-cn": "chi", "zh-tw": "chi", "zh-hans": "chi", "zh-hant": "chi",
    "en": "eng", "eng": "eng", "ja": "jpn", "jp": "jpn", "ko": "kor", "kr": "kor",
    "fr": "fra", "de": "deu", "es": "spa", "ru": "rus", "pt": "por",
}


def guess_language(path: str | Path) -> str | None:
    """从字幕文件名的语言后缀推断语言标签（如 ``xxx.zh.srt`` -> ``chi``）。"""
    try:
        parts = Path(path).stem.split(".")
        if len(parts) >= 2:
            return _LANG_TAGS.get(parts[-1].lower())
    except (TypeError, ValueError):
        pass
    return None


def find_matching_subtitles(video_path: str | Path) -> list[str]:
    """在视频**同目录**中查找同名外挂字幕（支持 ``.zh`` / ``.zh-CN`` 等语言后缀）。

    - 只接受"字幕名 == 视频名"或"字幕名以 ``视频名.`` 开头"的文件；
    - 因此同目录其它课程/其它剧集的字幕不会被误加载；
    - 返回按"完全同名 > 中文语言后缀 > 其它"排序的**规范化绝对路径**列表。
    """
    video = Path(video_path)
    if not video.name:
        return []
    try:
        parent = video.parent
        if not parent.is_dir():
            return []
        candidates: list[Path] = []
        vs = video.stem
        vs_lower = vs.lower()
        for entry in parent.iterdir():
            try:
                if not entry.is_file() or not is_subtitle_file(entry):
                    continue
            except OSError:
                continue
            es = entry.stem.lower()
            if es == vs_lower or es.startswith(vs_lower + "."):
                candidates.append(entry)
        candidates.sort(key=lambda p: _suffix_rank(p, vs))
        return [str(p) for p in candidates]
    except OSError as exc:
        logger.debug("查找同名字幕失败 %s: %s", video, exc)
        return []
