"""离线翻译 worker（在 AI 运行时里跑，**主进程不 import ctranslate2**）。

为什么需要它：打包版主进程不带 ctranslate2 / sentencepiece（体积与 CUDA 依赖），
而 Argos 翻译必须在有这两个依赖的进程里执行。沿用已验证的
「独立子进程 + JSON Lines」模式，把翻译这一格搬到 AI 运行时。

协议
----
请求（``--request <json 文件>``，避免命令行长度与转义问题）::

    {"cmd": "translate_cues",
     "src": "zh", "dst": "en", "window": 8,
     "glossary": {"点赞": "like"},          # ★ 仅为兼容负载形状，worker 不使用：
                                            #   术语占位/还原一律在主进程做
     "cues": [{"index": 1, "start_ms": 0, "end_ms": 2500, "text": "..."}]}

事件（stdout 每行一个 JSON 对象）::

    {"type": "progress", "done": 3, "total": 8}
    {"type": "done", "cues": [{"index": 1, "text": "...", "status": "ok", "degraded": false}],
     "stats": {"total": 8, "ok": 8, "failed": 0, "backend": "argos", "device": "cpu/int8"}}
    {"type": "error", "message": "可读中文原因"}

设计约束
--------
* **只做「占位符文本 → 译文文本」**：窗口切分、术语保护/还原、校验、重试、退化、
  ``to_cue`` 写回全在主进程，进程边界不影响它们。
* 单条失败**保留原文**并标 ``status="failed"``，绝不把失败写成成功。
* ``ctranslate2`` / ``sentencepiece`` 只在本文件顶部之后的函数内惰性导入。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

#: 与主进程共享的后端实现（同源文件，随包 _internal\app 一起分发）
from app.services.player.translate_backend import (  # noqa: E402
    BACKEND_OPUS,
    ArgosBackend,
    OpusMtBackend,
    TranslateUnavailable,
    argos_pair_dir,
    opus_pair_dir,
)

CUE_OK: str = "ok"
CUE_FAILED: str = "failed"
DEGRADED_BATCH: bool = True


def emit(payload: dict[str, Any]) -> None:
    """输出一条 JSON Lines 事件（立即 flush，父进程逐行读）。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _cuda_dll_dirs() -> list[str]:
    """把 ``nvidia/*/bin`` 注册到进程里（必须在 import ctranslate2 之前）。"""
    registered: list[str] = []
    nvidia_root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if not nvidia_root.is_dir():
        return registered
    add_dll_directory = getattr(os, "add_dll_directory", None)
    for package_dir in sorted(nvidia_root.iterdir()):
        bin_dir = package_dir / "bin"
        if not bin_dir.is_dir():
            continue
        registered.append(str(bin_dir))
        if add_dll_directory is not None:
            try:
                add_dll_directory(str(bin_dir))
            except OSError:
                pass
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    return registered


def _normalize_text(text: str) -> str:
    """译文压成单行（与主进程 ``single_line`` 语义一致）。"""
    return " ".join(str(text or "").split())


def _translate_batch(backend: object, texts: list[str], src: str, dst: str) -> list[str]:
    """一次批量翻译；整体失败时抛 :class:`TranslateUnavailable`。"""
    if not texts:
        return []
    try:
        return backend.translate(texts, src=src, dst=dst)  # type: ignore[attr-defined]
    except TranslateUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 转成可读原因给父进程
        raise TranslateUnavailable(
            f"{getattr(backend, 'name', '翻译')} 批量翻译失败：{type(exc).__name__}: {exc}"
        ) from exc


def _pair_dir(engine: str, models_root, src: str, dst: str):  # noqa: ANN001, ANN202
    """按引擎类型解析语言对目录（opus 用 ``opus_<src>_<dst>``，与 Argos 并存）。"""
    if engine == BACKEND_OPUS:
        return opus_pair_dir(models_root, src, dst)
    return argos_pair_dir(models_root, src, dst)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="UnifiedMedia 离线翻译 worker")
    parser.add_argument("--request", required=True, help="请求 JSON 文件路径")
    parser.add_argument("--models-dir", default="", help="翻译语言包根目录（含 zh_en/、opus_zh_en/）")
    parser.add_argument("--engine", default="argos", choices=("argos", "opus"),
                        help="argos（单 sentencepiece.model）/ opus（双 source.spm + target.spm）")
    parser.add_argument("--device", default="cpu", help="cpu / cuda")
    parser.add_argument("--compute-type", default="int8", help="int8 / float16 / int8_float16")
    parser.add_argument("--beam-size", type=int, default=4)
    args = parser.parse_args(argv)

    try:
        request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        emit({"type": "error", "message": f"读不到请求 JSON：{exc}"})
        return 2

    cues = request.get("cues")
    if not isinstance(cues, list) or not cues:
        emit({"type": "error", "message": "请求里没有 cues（空批次）"})
        return 2

    src = str(request.get("src") or "zh")
    dst = str(request.get("dst") or "en")
    models_root = Path(args.models_dir) if args.models_dir else None
    if models_root is None:
        from app.bootstrap.paths import models_dir as _models_dir

        resolved = _models_dir()
        models_root = (resolved.path / "translate") if resolved.path else None

    if models_root is None or not _pair_dir(args.engine, models_root, src, dst).is_dir():
        layout = (
            f"opus_{src}_{dst}（model.bin + source.spm + target.spm）"
            if args.engine == BACKEND_OPUS
            else f"{src}_{dst}（model/model.bin + sentencepiece.model）"
        )
        emit(
            {
                "type": "error",
                "message": f"找不到 {src}→{dst} 的 {args.engine} 模型（应为 <models>/translate/"
                f"{layout}）；请先安装翻译模型",
            }
        )
        return 1

    cuda_dirs = _cuda_dll_dirs() if args.device == "cuda" else []
    if cuda_dirs:
        emit({"type": "info", "message": f"已注册 CUDA DLL 目录 {len(cuda_dirs)} 个"})

    started = time.monotonic()
    backend: object
    if args.engine == BACKEND_OPUS:
        backend = OpusMtBackend(
            models_root,
            device=args.device,
            compute_type=args.compute_type,
            beam_size=args.beam_size,
        )
    else:
        backend = ArgosBackend(
            models_root,
            device=args.device,
            compute_type=args.compute_type,
            beam_size=args.beam_size,
        )
    availability = backend.probe(src, dst)  # type: ignore[attr-defined]
    if not availability.available:
        emit({"type": "error", "message": availability.reason or "翻译后端不可用"})
        return 1

    texts = [str(cue.get("text") or "") for cue in cues]
    indexes = [cue.get("index") for cue in cues]
    total = len(texts)
    emit({"type": "progress", "done": 0, "total": total})

    try:
        outs = _translate_batch(backend, texts, src, dst)
    except TranslateUnavailable as exc:
        emit({"type": "error", "message": str(exc)})
        return 1

    if len(outs) != total:
        emit({"type": "error", "message": f"后端返回条数不匹配：{len(outs)} != {total}"})
        return 1

    results: list[dict[str, Any]] = []
    ok = failed = 0
    for index, source, translated in zip(indexes, texts, outs):
        text = _normalize_text(translated)
        source_text = _normalize_text(source)
        if not text or text == source_text:
            # 未翻译 / 空译文：保留原文并标 failed（不伪装成功）
            results.append({"index": index, "text": source_text, "status": CUE_FAILED, "degraded": False})
            failed += 1
        else:
            results.append({"index": index, "text": text, "status": CUE_OK, "degraded": False})
            ok += 1
        emit({"type": "progress", "done": ok + failed, "total": total})

    emit(
        {
            "type": "done",
            "cues": results,
            "stats": {
                "total": total,
                "ok": ok,
                "failed": failed,
                "backend": backend.name,
                "device": f"{args.device}/{args.compute_type}",
                "elapsed_s": round(time.monotonic() - started, 2),
            },
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())