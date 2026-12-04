"""翻译后端冒烟：把 3 句中文翻成英文，直接打印结果供人工判读质量。

**不需要音频**，只验证文本级翻译通路（模型加载 + 分词 + 推理 + 解码）。

用法（必须在 AI 运行时里跑，那里才有 ctranslate2）::

    .venv_ai\\Scripts\\python.exe scripts\\ai\\translate_smoke.py
    .venv_ai\\Scripts\\python.exe scripts\\ai\\translate_smoke.py --backend whisper
    .venv_ai\\Scripts\\python.exe scripts\\ai\\translate_smoke.py --text "你好" --text "世界"

退出码：0=通路可用且翻译成功；1=后端不可用或翻译失败（原因打印在 stderr）。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

#: 允许直接 `python scripts/ai/translate_smoke.py`（不装包）时也能 import app
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

DEFAULT_SENTENCES: tuple[str, ...] = (
    "欢迎来到本期的科技观察节目。",
    "人工智能正在改变我们制作字幕的方式。",
    "如果你喜欢这期内容，请点赞并订阅频道。",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="中→英 翻译后端冒烟")
    parser.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "argos", "whisper", "off"),
        help="翻译后端（默认 auto：优先 argos）",
    )
    parser.add_argument(
        "--models-dir",
        default=None,
        help="翻译语言包根目录（默认 <工程>/models/translate）",
    )
    parser.add_argument(
        "--text",
        action="append",
        default=None,
        help="要翻译的文本，可重复；不给则用内置 3 句中文",
    )
    parser.add_argument("--src", default="zh")
    parser.add_argument("--dst", default="en")
    args = parser.parse_args(argv)

    from app.services.player.translate_backend import (
        ArgosBackend,
        select_backend,
        translate_or_passthrough,
    )

    models_root = Path(args.models_dir) if args.models_dir else None
    selection = select_backend(args.backend, models_root=models_root)

    print(f"后端选择：{selection.backend}（{selection.availability.reason}）")
    for note in selection.notes:
        print(f"  回退链：{note}")

    if not selection.is_machine_translation:
        print(
            f"✗ 文本级翻译不可用：{selection.backend} 只能翻音频，无法翻文本。\n"
            f"  原因：{selection.availability.reason}",
            file=sys.stderr,
        )
        return 1

    backend = ArgosBackend(models_root) if selection.backend == "argos" else None
    if backend is None:
        print(f"✗ 冒烟脚本暂只实现 argos 后端，当前选中 {selection.backend}", file=sys.stderr)
        return 1

    texts = list(args.text) if args.text else list(DEFAULT_SENTENCES)
    started = time.time()
    translated, error = translate_or_passthrough(backend, texts, src=args.src, dst=args.dst)
    elapsed = time.time() - started

    if error:
        print(f"✗ 翻译失败（已保留原文）：{error}", file=sys.stderr)
        return 1

    print(f"\n完成 {len(texts)} 句，用时 {elapsed:.2f}s\n" + "=" * 60)
    for index, (source, target) in enumerate(zip(texts, translated), start=1):
        print(f"[{index}] {args.src.upper()}: {source}")
        print(f"    {args.dst.upper()}: {target}")
        print("-" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
