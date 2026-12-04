"""yt-dlp 命令行构造（纯函数，零副作用）。

照抄旧项目 `batch_downloader.py:1855-1905` 的**设计**（不是逐字复制）：
- 一律用 ``[sys.executable, "-m", "yt_dlp", ...]`` 子进程，不内嵌 yt-dlp Python API
  （API 会在进程内抛异常/占内存，且升级影响面大）；
- 用 ``--print after_move:__DOWNLOADED_FILE__:%(filepath)s`` 拿**后处理之后**的真实路径；
- ``-o`` 模板带 ``[%(id)s]`` 作为第三重保险（前两重：marker 打印、already-downloaded 正则）；
- 画质用显式 format selector，拿不到就降级到 ``bestvideo*+bestaudio/best``。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from app.bootstrap.resources import ffmpeg_path
from app.services.downloader.models import (
    AUDIO_QUALITY,
    FINAL_PATH_MARKER,
    OUTPUT_TEMPLATE,
    DownloadKind,
    DownloadOptions,
    QUALITY_FORMAT_SELECTORS,
)


def format_selector(quality: str) -> str:
    """画质名 → yt-dlp ``-f`` 选择器（未知画质自动降级到最佳）。"""
    return QUALITY_FORMAT_SELECTORS.get(quality, QUALITY_FORMAT_SELECTORS["最佳画质"])


def build_download_command(url: str, options: DownloadOptions) -> list[str]:
    """构造一次下载的完整命令（``list[str]``，可直接交给 ``subprocess``）。

    Raises:
        ValueError: ``kind == DownloadKind.IMAGE``。图片**不走 yt-dlp**
            （generic 提取器只能兜住直链图片，作品页/图集会直接失败），
            真正的实现在 :mod:`app.services.downloader.image_pipeline`，
            由 :class:`~app.services.downloader.download_service.DownloaderService`
            在调用本函数之前分派。
    """
    options = options.normalized()
    if options.kind is DownloadKind.DIRECT:
        # ★ 直链任务必须走 http_downloader：把它拼成 yt-dlp 命令只会让
        #   generic 提取器去解析一个已经带签名的媒体地址（而且地址会过期）。
        raise ValueError(
            "直链下载不走 yt-dlp：请以 DownloadKind.DIRECT 提交任务，"
            "由 DownloaderService 分派到 app.services.downloader.http_downloader。"
        )
    if options.kind is DownloadKind.IMAGE:
        # ★ 旧缺陷修复点：这里以前没有 IMAGE 分支，图片请求会被拼成
        #   `-f bestvideo*+bestaudio/best --merge-output-format mp4` 的视频命令，
        #   只是碰巧被 yt-dlp generic 提取器兜住直链图片。现在显式拒绝。
        raise ValueError(
            "图片下载不走 yt-dlp：请以 DownloadKind.IMAGE 提交任务，"
            "由 DownloaderService 分派到 app.services.downloader.image_pipeline。"
        )
    output_dir = Path(options.output_dir)
    audio_mode = options.audio_only or options.quality == AUDIO_QUALITY

    # 冻结（PyInstaller）后 sys.executable 是 UnifiedMedia.exe，`-m yt_dlp` 会被
    # 自己的 argparse 拒绝。因此冻结态改为 "exe --yt-dlp ..."，由 main.py 在
    # argparse 之前拦截并用同进程 yt_dlp CLI 执行（见 app/main.py）。
    launcher = _ytdlp_launcher()

    command: list[str] = [
        *launcher,
        "--no-colors",
        "--newline",                      # 每行一条进度，便于正则解析
        "--progress",
        "--no-warnings",
        "--continue",                     # 断点续传（已下部分不重下）
        "--windows-filenames",
        "--paths", str(output_dir),
        "-o", options.output_template or OUTPUT_TEMPLATE,
        # ★ 第一重保险：后处理完成后打印最终真实路径
        "--print", f"after_move:{FINAL_PATH_MARKER}:%(filepath)s",
        "--retries", str(options.retries),
        "--fragment-retries", str(options.retries),
        "--concurrent-fragments", str(options.concurrent_fragments),
    ]

    if audio_mode:
        command += ["-f", format_selector(AUDIO_QUALITY), "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        command += ["-f", format_selector(options.quality), "--merge-output-format", "mp4"]

    if options.kind in (DownloadKind.PROFILE, DownloadKind.PLAYLIST):
        # ★ G3：课程**不能**用 --yes-playlist —— 课程视频是"单条 m3u8/mp4"，
        #   --yes-playlist 会让 yt-dlp 把 m3u8 里的多档位当成播放列表重复下载。
        command.append("--yes-playlist")
        if options.playlist_limit > 0:
            command += ["--playlist-end", str(options.playlist_limit)]
    else:
        command.append("--no-playlist")

    # ★ G4：防盗链 Referer（课程 CDN 必须带，普通站点留空则不加该参数）
    if options.referer:
        command += ["--referer", str(options.referer)]

    if options.write_thumbnail:
        command.append("--write-thumbnail")
    if options.write_metadata:
        command += ["--write-info-json"]
    if options.write_subtitles:
        command += ["--write-subs", "--write-auto-subs", "--sub-langs", "zh.*,en.*", "--convert-subs", "srt"]
    if options.cookie_file:
        command += ["--cookies", str(options.cookie_file)]
    if options.proxy:
        command += ["--proxy", str(options.proxy)]
    if options.keep_original:
        command.append("--keep-video")

    command.append(str(url))
    return command


def build_listing_command(url: str, *, limit: int = 0) -> list[str]:
    """列出播放列表/频道条目（不做下载，用于 V4 的"扫描"预览）。"""
    launcher = [sys.executable, "--yt-dlp"] if getattr(sys, "frozen", False) else [sys.executable, "-m", "yt_dlp"]
    command: list[str] = [
        *launcher,
        "--no-colors", "--no-warnings", "--flat-playlist",
        "--print", "%(id)s\t%(title)s\t%(url)s",
    ]
    if limit > 0:
        command += ["--playlist-end", str(limit)]
    command.append(str(url))
    return command


def build_connectivity_command() -> list[str]:
    """连通性自检用的最小命令（不下载）。"""
    return [sys.executable, "-m", "yt_dlp", "--version"]


def ytdlp_launcher() -> list[str]:
    """公开别名：扫描 / 列举这类只读命令复用同一套启动器解析。

    冻结态（PyInstaller）下 ``sys.executable -m yt_dlp`` 不可用，
    必须走 ``ytdlp_runner.exe``；把解析集中在一处，避免扫描路径写第二份。
    """
    return _ytdlp_launcher()


def build_scan_command(
    url: str,
    *,
    limit: int = 0,
    reverse: bool = False,
    cookie_file: str = "",
    proxy: str = "",
) -> list[str]:
    """枚举主页/频道/合集条目（``--flat-playlist --dump-single-json``，不下载）。

    ``--playlist-end`` 让**站点侧**只返回前 N 条：实测 NASA 频道有 5556 条视频，
    先全量拉回再本地截断会白等几十秒。
    ``--playlist-reverse`` 用于"最早优先"：只有反转取数方向，窗口里才是最早的 N 条。
    """
    command: list[str] = [
        *ytdlp_launcher(),
        "--no-colors",
        "--no-warnings",
        "--ignore-errors",          # 单条坏掉不要整页失败
        "--flat-playlist",
        "--dump-single-json",
        "--socket-timeout", "20",
    ]
    if limit and int(limit) > 0:
        command += ["--playlist-end", str(int(limit))]
    if reverse:
        command.append("--playlist-reverse")
    if cookie_file:
        command += ["--cookies", str(cookie_file)]
    if proxy:
        command += ["--proxy", str(proxy)]
    command.append(str(url))
    return command


def build_scan_enrich_command(
    urls: Sequence[str], *, cookie_file: str = "", proxy: str = ""
) -> list[str]:
    """批量补全元数据（``-j --skip-download``，多 URL → 一行一条 JSON）。

    一次子进程补齐 N 条，而不是每条一次：B 站 UP 主 flat 模式只返回 id + url，
    没有标题和时长，必须补；N 次进程启动的开销比 N 次页面抓取还贵。
    """
    command: list[str] = [
        *ytdlp_launcher(),
        "--no-colors",
        "--no-warnings",
        "--ignore-errors",
        "--skip-download",
        "--dump-json",
        "--socket-timeout", "20",
    ]
    if cookie_file:
        command += ["--cookies", str(cookie_file)]
    if proxy:
        command += ["--proxy", str(proxy)]
    command.extend(str(url) for url in urls)
    return command


#: 转换目标（可选）：``pr`` = 现有 PR 兼容版（默认，命令逐字未改）；
#: ``shortvideo`` = 短视频上传目标：H.264 8bit yuv420p + 显式 SDR（bt709）+ AAC。
CONVERT_PROFILE_PR: str = "pr"
CONVERT_PROFILE_SHORTVIDEO: str = "shortvideo"

#: 允许的别名 → 规范名。未知值直接报错，不静默按 PR 跑（写错枚举却悄悄
#: 产出另一种文件，比报错更难查）。
_CONVERT_PROFILE_ALIASES: dict[str, str] = {
    "": CONVERT_PROFILE_PR,
    "pr": CONVERT_PROFILE_PR,
    "pr_compatible": CONVERT_PROFILE_PR,
    "pr-compatible": CONVERT_PROFILE_PR,
    "shortvideo": CONVERT_PROFILE_SHORTVIDEO,
    "short-video": CONVERT_PROFILE_SHORTVIDEO,
    "short_video": CONVERT_PROFILE_SHORTVIDEO,
    "sv": CONVERT_PROFILE_SHORTVIDEO,
}


def normalize_convert_profile(profile: str | None) -> str:
    """把 ``profile`` 收敛成规范名；无法识别时抛 ``ValueError``。"""
    key = str(profile or "").strip().casefold()
    if key in _CONVERT_PROFILE_ALIASES:
        return _CONVERT_PROFILE_ALIASES[key]
    allowed = "、".join(sorted({CONVERT_PROFILE_PR, CONVERT_PROFILE_SHORTVIDEO}))
    raise ValueError(f"未知的转换目标：{profile!r}（可选：{allowed}）")


def build_ffmpeg_convert_command(
    source: str | Path,
    target: str | Path,
    *,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    profile: str = CONVERT_PROFILE_PR,
) -> list[str]:
    """格式转换（H.264/AAC，兼容短视频平台与 PR）。

    ``profile`` 是**可选**增强，默认 ``"pr"`` 走与 1.5.2 完全相同的命令：

    - ``"pr"``：H.264 + ``yuv420p`` + AAC（原样，参数一个没动）；
    - ``"shortvideo"``：短视频上传目标。同样 H.264 8bit ``yuv420p`` + AAC，
      但**显式打 bt709 色彩标签**——短视频平台只接受 SDR，源若是
      bt2020/PQ，不打标签 ffmpeg 会把 HDR 元数据带进输出，上传后转码失败或发灰。
    """
    effective = normalize_convert_profile(profile)
    command: list[str] = [
        # 冻结环境坑：打包后必须用随包 bin\ffmpeg.exe，不能依赖 PATH
        ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
    ]
    if effective == CONVERT_PROFILE_SHORTVIDEO:
        command.extend(
            [
                "-c:v", video_codec, "-crf", str(crf), "-preset", preset,
                "-pix_fmt", "yuv420p",
                # ★ SDR：显式标 bt709，源里的 HDR 元数据不会跟到输出
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-colorspace", "bt709",
                "-c:a", audio_codec, "-b:a", "192k",
                "-movflags", "+faststart",
                str(target),
            ]
        )
        return command
    command.extend(
        [
            "-c:v", video_codec, "-crf", str(crf), "-preset", preset, "-pix_fmt", "yuv420p",
            "-c:a", audio_codec, "-b:a", "192k",
            "-movflags", "+faststart",
            str(target),
        ]
    )
    return command


def sums_to_command(command: Sequence[str]) -> str:
    """把命令拼成可复制到终端的字符串（日志/诊断用，含空格路径加引号）。"""
    parts: list[str] = []
    for token in command:
        parts.append(f'"{token}"' if " " in token else token)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# 启动器解析（打包版验证发现的真实缺陷修复）
# ---------------------------------------------------------------------------
YTDLP_RUNNER_NAME: str = "ytdlp_runner.exe" if os.name == "nt" else "ytdlp_runner"


def _ytdlp_launcher() -> list[str]:
    """返回调用 yt-dlp 的前缀命令。

    源码：``<venv python> -m yt_dlp``
    冻结：``<bin>/ytdlp_runner.exe``（控制台子程序 → stdout 可写，进度正则可解析）
    兜底：``sys.executable --yt-dlp``（windowed 下 stdout 为 None，仅最后兜底）
    """
    if not getattr(sys, "frozen", False):
        return [sys.executable, "-m", "yt_dlp"]
    candidates = []
    try:
        from app.bootstrap import resources

        candidates.append(Path(resources.bin_dir()) / YTDLP_RUNNER_NAME)
        base = Path(sys.executable).resolve().parent
        candidates.append(base / "_internal" / "bin" / YTDLP_RUNNER_NAME)
        candidates.append(base / "bin" / YTDLP_RUNNER_NAME)
    except Exception:  # noqa: BLE001
        pass
    for candidate in candidates:
        try:
            if candidate.is_file():
                return [str(candidate)]
        except OSError:
            continue
    return [sys.executable, "--yt-dlp"]


def describe_launcher() -> str:
    """返回启动器解析结果的绝对路径（日志/诊断用，不构造完整命令）。

    打包版排查"到底调了谁"时，这一行是唯一可靠依据：冻结态若解析失败会回退到
    ``<exe> --yt-dlp``，日志里能直接看出来。
    """
    return " ".join(_ytdlp_launcher())
