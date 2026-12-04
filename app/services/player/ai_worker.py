"""ASR 子进程 worker（在 AI 运行时里执行，**不在主进程 import faster_whisper**）。

设计照抄旧项目 `ai_subtitles/worker_main.py` 的核心决定：
**独立子进程 + 逐行 JSON 协议** —— AI 崩溃/占满显存不会拖垮播放器，
取消时直接终止进程即可回收资源。

协议（stdout 每行一个 JSON 对象）：
    {"type": "info",     "message": "..."}
    {"type": "progress", "percent": 42.0, "message": "..."}
    {"type": "done",     "srt": "...", "segments": 123, "model": "...", "language": "zh"}
    {"type": "error",    "message": "..."}

翻译（``--task translate``）走「配置优先级 → 可用性探测 → 回退」：

1. 有 Argos 语言包（``models/translate/zh_en``）→ **两段式**：
   Whisper 先 ``task="transcribe"`` 出中文，再用 CTranslate2 逐段译成英文
   （质量远好于 Whisper 语音级翻译）；
2. 没有语言包或翻译失败 → **回退** Whisper 自带 ``task="translate"``，
   并照常产出 SRT（**失败不报错**，只是质量降级）。

用法（由 ``ai_subtitle.SubprocessAsrBackend`` 调用）::

    <ai_python> -m app.services.player.ai_worker \
        --input video.mp4 --output out.srt --model-size small --language zh \
        --models-dir <models> --task transcribe

本文件只依赖标准库 + faster_whisper；被 AI 解释器以 ``-m`` 方式启动，
因此工程根目录需要在 ``PYTHONPATH`` 上（backend 已设置）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path


def emit(payload: dict) -> None:
    """向父进程输出一条 JSON（flush 保证即时可见）。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def format_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def segments_to_srt(segments) -> str:
    blocks: list[str] = []
    for index, segment in enumerate(segments, start=1):
        text = str(getattr(segment, "text", "") or "").strip()
        if not text:
            continue
        start = format_timestamp(float(getattr(segment, "start", 0.0)))
        end = format_timestamp(float(getattr(segment, "end", 0.0)))
        blocks.append(f"{index}\n{start} --> {end}\n{text}\n")
    return "\n".join(blocks)


@dataclass
class TextSegment:
    """只保留 SRT 需要的三个字段（翻译后替换 ``text``，时间轴不变）。"""

    text: str
    start: float
    end: float


def to_text_segments(segments) -> list[TextSegment]:
    """把 faster-whisper 的 Segment 投影成 :class:`TextSegment`（丢弃 token 等）。"""
    projected: list[TextSegment] = []
    for segment in segments:
        projected.append(
            TextSegment(
                text=str(getattr(segment, "text", "") or ""),
                start=float(getattr(segment, "start", 0.0) or 0.0),
                end=float(getattr(segment, "end", 0.0) or 0.0),
            )
        )
    return projected


def translate_segments(
    segments: list[TextSegment],
    *,
    requested_backend: str,
    src: str,
    dst: str,
    models_root: Path | None = None,
) -> tuple[list[TextSegment], str, dict]:
    """用 MT 后端翻译字幕段，返回 ``(新段落, 错误说明, 选择详情)``。

    错误说明非空时调用方应回退到 Whisper 语音级翻译；本函数**不抛异常**。
    """
    from app.services.player.translate_backend import (  # noqa: PLC0415 - 运行时才在
        resolve_backend,
        translate_or_passthrough,
    )

    selection = resolve_backend(requested_backend, models_root=models_root)
    detail = selection.describe()
    if not selection.is_machine_translation:
        detail["reason"] = f"未启用文本翻译：{selection.availability.reason}"
        return segments, "文本翻译后端不可用", detail

    backend = _backend_for(selection.backend, models_root)
    texts = [segment.text for segment in segments]
    translated, error = translate_or_passthrough(backend, texts, src=src, dst=dst)
    if error:
        detail["error"] = error
        return segments, error, detail

    merged: list[TextSegment] = []
    for segment, text in zip(segments, translated):
        merged.append(
            TextSegment(
                text=text or segment.text,
                start=segment.start,
                end=segment.end,
            )
        )
    return merged, "", detail


def _backend_for(name: str, models_root: Path | None):
    """按名字构造后端实例（``resolve_backend`` 只给名字，不返回实例）。"""
    from app.services.player import translate_backend as tb  # noqa: PLC0415

    if name == tb.BACKEND_ARGOS:
        return tb.ArgosBackend(models_root)
    if name == tb.BACKEND_OFF:
        return tb.NullBackend()
    return tb.WhisperSpeechBackend()


#: `os.add_dll_directory` 的句柄必须保活
_DLL_HANDLES: list[object] = []


def prepare_cuda_dll_dirs() -> list[str]:
    """把 ``nvidia/*/bin`` 里的 CUDA DLL 目录注册到进程里。

    **必须在 ``import ctranslate2`` / ``import faster_whisper`` 之前调用**——
    否则首次 GPU 推理会报 ``Library cublas64_12.dll is not found or cannot be loaded``
    （旧项目 ``ai_subtitles/runtime.py::prepare_cuda_dll_dirs`` 踩过同一个坑）。
    """
    registered: list[str] = []
    nvidia_root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if not nvidia_root.is_dir():
        return registered
    for package_dir in sorted(nvidia_root.iterdir()):
        bin_dir = package_dir / "bin"
        if not bin_dir.is_dir():
            continue
        registered.append(str(bin_dir))
        add_dll_directory = getattr(os, "add_dll_directory", None)
        if add_dll_directory is not None:
            try:
                _DLL_HANDLES.append(add_dll_directory(str(bin_dir)))
            except OSError:
                pass
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    return registered


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="UnifiedMedia ASR worker")
    parser.add_argument("--input", required=True, help="音视频文件路径")
    parser.add_argument("--output", required=True, help="输出 SRT 路径")
    parser.add_argument(
        "--models-dir",
        default=None,
        help=(
            "模型根目录（父进程会显式传入；缺省时读 UNIFIEDMEDIA_AI_MODELS_DIR / "
            "LSP_AI_MODELS_DIR —— 子进程不自己猜路径）"
        ),
    )
    parser.add_argument("--model-size", default="small", help="模型名（tiny/base/small/medium）")
    parser.add_argument("--language", default="zh", help="语言代码，auto 为自动")
    parser.add_argument("--task", default="transcribe", choices=("transcribe", "translate"))
    parser.add_argument("--device", default="auto", help="auto/cpu/cuda")
    parser.add_argument("--compute-type", default="auto", help="float16/int8_float16/int8/auto")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--vad", action="store_true", help="启用 VAD 过滤静音")
    parser.add_argument(
        "--translate-backend",
        default="auto",
        choices=("auto", "argos", "whisper", "off"),
        help="翻译后端：auto=优先 Argos 神经翻译，不可用则回退 whisper 语音级翻译",
    )
    parser.add_argument(
        "--translate-models-dir",
        default=None,
        help=(
            "翻译语言包根目录（父进程显式传入；缺省读 UNIFIEDMEDIA_AI_TRANSLATE_DIR，"
            "再缺省为 <models-dir>/translate）"
        ),
    )
    parser.add_argument("--target-language", default="en", help="目标语言（默认 en）")
    return parser.parse_args(argv)


#: 父进程显式传入模型目录的环境变量（兼容旧项目 ``LSP_AI_MODELS_DIR``）
ENV_MODELS_DIR: str = "UNIFIEDMEDIA_AI_MODELS_DIR"
ENV_LEGACY_MODELS_DIR: str = "LSP_AI_MODELS_DIR"
ENV_TRANSLATE_DIR: str = "UNIFIEDMEDIA_AI_TRANSLATE_DIR"


def _resolve_models_dir(cli_value: str | None) -> Path | None:
    """模型根目录：命令行 > 环境变量（父进程显式传给我们的）。"""
    for value in (
        cli_value,
        os.environ.get(ENV_MODELS_DIR),
        os.environ.get(ENV_LEGACY_MODELS_DIR),
    ):
        text = (value or "").strip()
        if text:
            return Path(text)
    return None


def _resolve_translate_dir(cli_value: str | None, models_dir: Path | None) -> Path | None:
    """翻译语言包根目录：命令行 > 环境变量 > ``<models-dir>/translate``。"""
    for value in (cli_value, os.environ.get(ENV_TRANSLATE_DIR)):
        text = (value or "").strip()
        if text:
            return Path(text)
    if models_dir is not None:
        return models_dir / "translate"
    return None


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    input_path = Path(args.input)
    if not input_path.is_file():
        emit({"type": "error", "message": f"文件不存在：{input_path}"})
        return 2

    models_dir = _resolve_models_dir(args.models_dir)
    if models_dir is None:
        emit(
            {
                "type": "error",
                "message": (
                    "没有收到模型根目录：--models-dir / UNIFIEDMEDIA_AI_MODELS_DIR 都为空"
                    "（父进程应显式传入，子进程不自己猜）"
                ),
            }
        )
        return 3
    model_dir = models_dir / args.model_size
    if not model_dir.is_dir():
        emit({"type": "error", "message": f"模型目录不存在：{model_dir}"})
        return 3
    emit({"type": "info", "message": f"模型根目录：{models_dir}"})

    # ★ 必须先注册 CUDA DLL 目录，再 import faster_whisper（它内部会 import ctranslate2）
    cuda_dirs = prepare_cuda_dll_dirs()
    if cuda_dirs:
        emit({"type": "info", "message": f"已注册 CUDA DLL 目录 {len(cuda_dirs)} 个"})

    try:
        from faster_whisper import WhisperModel  # noqa: PLC0415 - 只在 AI 运行时里有
    except Exception as exc:  # noqa: BLE001
        emit({"type": "error", "message": f"缺少 faster_whisper：{exc}"})
        return 4

    emit({"type": "info", "message": f"加载模型 {model_dir.name}"})

    # ---- 翻译后端选择（只对 --task translate 生效）-------------------------
    translate_models_root = _resolve_translate_dir(args.translate_models_dir, models_dir)
    selection = None
    if args.task == "translate":
        from app.services.player.translate_backend import select_backend  # noqa: PLC0415

        # select_backend 永不抛异常：探测/依赖出问题一律回退 whisper 并记进 notes
        selection = select_backend(
            args.translate_backend,
            models_root=translate_models_root,
        )
        emit(
            {
                "type": "info",
                "message": f"翻译后端：{selection.backend}（{selection.availability.reason}）",
            }
        )
        for note in selection.notes:
            emit({"type": "info", "message": f"翻译回退链：{note}"})

    use_mt = selection is not None and selection.is_machine_translation
    if args.task == "translate" and not use_mt and args.target_language != "en":
        emit(
            {
                "type": "error",
                "message": (
                    f"目标语言 {args.target_language} 需要神经翻译后端，当前不可用"
                    f"（{selection.availability.reason if selection else '未知'}）"
                ),
            }
        )
        return 7

    # 两段式时 Whisper 只负责转写，翻译交给 MT 后端
    whisper_task = "transcribe" if use_mt else args.task

    # 设备回退链（旧项目 asr_backend.py 的实测顺序：cuda float16 → cuda int8 → cpu int8）
    plans: list[tuple[str, str]] = []
    if args.device in ("auto", "cuda"):
        plans.extend([("cuda", "float16"), ("cuda", "int8_float16")])
    plans.append(("cpu", "int8"))

    started = time.time()
    collected = None
    info = None
    used_plan = ""
    #: 翻译通路：argos=文本级神经翻译 / whisper=语音级回退 / off=关闭 / none=未请求翻译
    if args.task == "translate":
        used_backend = "" if use_mt else selection.backend
    else:
        used_backend = "none"
    last_error = ""

    def _run_whisper(model, task: str):
        """跑一次 Whisper；segments 是惰性生成器，**必须在 try 内物化**。"""
        stream, candidate_info = model.transcribe(
            str(input_path),
            language=None if args.language in ("", "auto") else args.language,
            task=task,
            beam_size=args.beam_size,
            vad_filter=bool(args.vad),
        )
        return list(stream), candidate_info

    for device, compute_type in plans:
        try:
            model = WhisperModel(str(model_dir), device=device, compute_type=compute_type)
            emit({"type": "info", "message": f"识别中（设备 {device}/{compute_type}）"})
            candidate_segments, candidate_info = _run_whisper(model, whisper_task)
        except Exception as exc:  # noqa: BLE001 - 逐级降级
            last_error = f"{device}/{compute_type}: {exc}"
            emit({"type": "info", "message": f"回退：{last_error}"})
            continue

        if use_mt:
            detected = str(getattr(candidate_info, "language", "") or "")
            src_lang = detected if detected and detected != "auto" else args.language
            projected = to_text_segments(candidate_segments)
            translated, mt_error, detail = translate_segments(
                projected,
                requested_backend=args.translate_backend,
                src=src_lang,
                dst=args.target_language,
                models_root=translate_models_root,
            )
            if mt_error:
                emit(
                    {
                        "type": "info",
                        "message": f"神经翻译失败，回退 Whisper 语音级翻译：{mt_error}",
                    }
                )
                try:
                    candidate_segments, candidate_info = _run_whisper(model, "translate")
                    used_backend = "whisper"
                except Exception as exc:  # noqa: BLE001 - 连回退都失败才算这个档位失败
                    last_error = f"{device}/{compute_type} 回退翻译: {exc}"
                    emit({"type": "info", "message": f"回退：{last_error}"})
                    continue
            else:
                candidate_segments = translated
                used_backend = str(detail.get("backend", "argos"))
                emit(
                    {
                        "type": "info",
                        "message": f"神经翻译完成：{len(translated)} 段 {src_lang}→{args.target_language}",
                    }
                )

        collected = candidate_segments
        info = candidate_info
        used_plan = f"{device}/{compute_type}"
        break

    if collected is None:
        emit({"type": "error", "message": f"识别失败（所有设备档位都失败）：{last_error}"})
        return 6

    duration = float(getattr(info, "duration", 0.0) or 0.0)
    emit({"type": "progress", "percent": 100.0 if duration <= 0 else 99.0})

    srt_text = segments_to_srt(collected)
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp_path.write_text(srt_text, encoding="utf-8")
    os.replace(tmp_path, output_path)

    emit(
        {
            "type": "done",
            "srt": str(output_path),
            "segments": len([s for s in collected if str(getattr(s, "text", "")).strip()]),
            "model": model_dir.name,
            "language": str(getattr(info, "language", args.language) or args.language),
            "device": used_plan,
            "translation_backend": used_backend or "none",
            "elapsed_sec": round(time.time() - started, 2),
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
