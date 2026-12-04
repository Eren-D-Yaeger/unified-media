"""命令行入口：**不启动任何 GUI**，直接跑下载服务。

这是 V3 验收"下载核心可脱离 GUI 独立运行"的可执行证据：

    .venv\\Scripts\\python.exe -m app.services.downloader https://example.com/v.mp4 --dir downloads
    .venv\\Scripts\\python.exe -m app.services.downloader --self-check

退出码：0 = 全部成功；1 = 有任务失败；2 = 参数/环境错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.services.downloader.download_service import DownloaderService, supported_qualities
from app.services.downloader.models import DownloadKind, DownloadOptions
from app.services.downloader.ytdlp_commands import build_connectivity_command, sums_to_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.services.downloader",
        description="UnifiedMedia 下载服务（无 GUI）",
    )
    parser.add_argument("urls", nargs="*", help="要下载的链接（可多个）")
    parser.add_argument("--dir", default="downloads", help="下载目录（默认 ./downloads）")
    parser.add_argument("--quality", default="最佳画质", choices=supported_qualities(), help="画质档位")
    parser.add_argument("--audio", action="store_true", help="仅音频（mp3）")
    parser.add_argument("--concurrency", type=int, default=1, help="并发任务数")
    parser.add_argument("--proxy", default="", help="代理地址")
    parser.add_argument("--cookies", default="", help="cookies.txt 路径")
    parser.add_argument("--limit", type=int, default=0, help="播放列表最多前 N 条（0 = 不限）")
    parser.add_argument("--json", action="store_true", help="以 JSON Lines 输出进度（供上层程序消费）")
    parser.add_argument("--self-check", action="store_true", help="只检查 yt-dlp 可用性并打印构造出的命令")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    output_dir = Path(args.dir).expanduser()

    options = DownloadOptions(
        output_dir=output_dir,
        quality=args.quality,
        concurrency=args.concurrency,
        proxy=args.proxy,
        cookie_file=args.cookies,
        audio_only=args.audio,
        playlist_limit=args.limit,
        kind=DownloadKind.VIDEO,
    ).normalized()

    if args.self_check:
        command = build_connectivity_command()
        print("yt-dlp version check:", sums_to_command(command))
        service = DownloaderService()
        if not args.urls:
            sample = DownloadOptions(output_dir=output_dir, quality=options.quality).normalized()
            from app.services.downloader.ytdlp_commands import build_download_command

            print("示例下载命令：")
            print("  " + sums_to_command(build_download_command("<URL>", sample)))
            return 0
        for task in service.submit_many(args.urls, options):
            from app.services.downloader.ytdlp_commands import build_download_command

            print(f"[{task.task_id}] " + sums_to_command(build_download_command(task.url, options)))
        return 0

    if not args.urls:
        print("错误：没有给出链接（或用 --self-check 查看命令）", file=sys.stderr)
        return 2

    service = DownloaderService()

    def on_progress(task, progress) -> None:
        if args.json:
            print(json.dumps({"task": task.task_id, "state": task.state.value,
                              "percent": round(progress.percent, 2), "speed": progress.speed}, ensure_ascii=False))
        else:
            sys.stdout.write(f"\r[{task.task_id}] {progress.percent:5.1f}% {progress.speed:>10}  eta {progress.eta}")
            sys.stdout.flush()

    def on_completed(task, result) -> None:
        if args.json:
            print(json.dumps({"task": task.task_id, "state": "completed", "final_path": result.final_path,
                              "verified": result.verified}, ensure_ascii=False))
        else:
            print(f"\n完成：{result.final_path}（存在性校验={result.verified}）")

    def on_failed(task, error) -> None:
        print(json.dumps({"task": task.task_id, "state": "failed", "error": error}, ensure_ascii=False)
              if args.json else f"\n失败：{error}", file=sys.stderr)

    service.on_progress = on_progress
    service.on_completed = on_completed
    service.on_failed = on_failed

    tasks = service.submit_many(args.urls, options)
    service.wait(timeout=3600)
    results = service.results()

    ok_all = all(result.ok for result in results.values()) and len(results) == len(tasks)
    if args.json:
        print(json.dumps({"summary": [r.as_dict() for r in results.values()]}, ensure_ascii=False))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
