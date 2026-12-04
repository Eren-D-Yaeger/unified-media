#!/usr/bin/env python
"""最小可用的本地 AI 字幕（faster-whisper）调用封装 + 冒烟测试。

设计目标
--------
1. **单文件、零项目依赖**：只 import 标准库 + `.venv_ai` 里已安装的包
   （faster-whisper / ctranslate2 / av / numpy / huggingface_hub / tokenizers），
   **不** import UnifiedMedia 的 `app` 包，可以被主开发工程师整段复制。
2. 同时是**可执行的自检工具**：给一段音频，真实跑一次转写并打印 segments。

用法（必须用 .venv_ai 的解释器）
--------------------------------
    D:\\Projects\\app\\UnifiedMedia\\.venv_ai\\Scripts\\python.exe `
        D:\\Projects\\app\\UnifiedMedia\\scripts\\ai\\transcribe_smoke.py `
        C:\\path\\to\\speech.wav

    # 英文字幕（Whisper 原生语音翻译 X -> en）
    ... transcribe_smoke.py speech.wav --task translate --language en

    # 指定模型目录 / 设备 / 输出 SRT
    ... transcribe_smoke.py video.mp4 --model-dir D:\\...\\models\\small --device cpu --srt out.srt

退出码：0 成功；2 参数/文件问题；3 模型或推理失败。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

# --------------------------------------------------------------------------- 环境
# 必须在 import ctranslate2 / faster_whisper 之前注册 CUDA 运行时 DLL 目录，
# 否则 GPU 会在首次 encode 时报 `Library cublas64_12.dll is not found`。
# （旧项目 LocalSpeedPlayer 的实测结论，见 ai_subtitles/runtime.py:81-98）
_dll_dirs_registered = False


def prepare_cuda_dll_dirs() -> list[str]:
    """把 `<venv>/Lib/site-packages/nvidia/*/bin` 与 `ctranslate2` 目录注册进 DLL 搜索路径。

    幂等；返回实际注册的目录列表。纯 CPU 环境下通常返回空列表，属正常。
    """
    global _dll_dirs_registered
    dirs: list[str] = []
    roots = [Path(sys.prefix), Path(sys.prefix) / "Lib" / "site-packages"]
    seen: set[str] = set()
    for base in roots:
        for sub in sorted((base / "nvidia").glob("*/bin")) if (base / "nvidia").is_dir() else []:
            key = str(sub).lower()
            if key not in seen:
                seen.add(key)
                dirs.append(str(sub))
        ct = base / "ctranslate2"
        if ct.is_dir() and str(ct).lower() not in seen:
            seen.add(str(ct).lower())
            dirs.append(str(ct))
    if not _dll_dirs_registered:
        for d in dirs:
            try:
                os.add_dll_directory(d)  # noqa: F821 - Windows only, guarded by try
            except (AttributeError, OSError):
                pass
        if dirs:
            os.environ["PATH"] = ";".join(dirs) + ";" + os.environ.get("PATH", "")
        _dll_dirs_registered = True
    return dirs


# --------------------------------------------------------------------------- 数据模型
@dataclass
class Segment:
    """一条字幕。时间单位统一用**秒**（float），与 faster-whisper 一致。"""

    start: float
    end: float
    text: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0
    compression_ratio: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TranscribeResult:
    segments: list[Segment]
    language: str
    language_probability: float
    duration: float
    device: str
    compute_type: str
    model: str
    load_seconds: float
    transcribe_seconds: float
    task: str

    @property
    def realtime_factor(self) -> float:
        """处理耗时 / 音频时长；越小越快（< 1 表示快于实时）。"""
        return round(self.transcribe_seconds / self.duration, 3) if self.duration > 0 else 0.0

    def to_srt(self) -> str:
        def ts(sec: float) -> str:
            ms = int(round(max(0.0, sec) * 1000))
            h, rem = divmod(ms, 3_600_000)
            m, rem = divmod(rem, 60_000)
            s, ms = divmod(rem, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        out: list[str] = []
        for i, seg in enumerate(self.segments, 1):
            out += [str(i), f"{ts(seg.start)} --> {ts(seg.end)}", seg.text, ""]
        return "\n".join(out)


# --------------------------------------------------------------------------- 引擎
class AISubtitleEngine:
    """faster-whisper 的最小封装：加载一次、多次转写。

    与旧项目 `ai_subtitles/asr_backend.py` 的语义保持一致：
      * 设备回退顺序 auto/cuda -> (cuda:float16, cuda:int8_float16, cpu:int8)
      * VAD 默认开启，`no_speech_threshold` 以下的段直接丢弃（防"无声出字幕"）
      * 每条结果带 avg_logprob / no_speech_prob / compression_ratio 供质量评估
    """

    FALLBACK = {
        "auto": [("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")],
        "cuda": [("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")],
        "cpu": [("cpu", "int8"), ("cpu", "float32")],
    }

    def __init__(
        self,
        model_dir: str | Path,
        device: str = "cpu",
        cpu_threads: int = 0,
        local_files_only: bool = True,
    ) -> None:
        self.model_dir = str(model_dir)
        self.device_pref = device if device in self.FALLBACK else "auto"
        self.cpu_threads = cpu_threads
        self.local_files_only = local_files_only
        self._model = None
        self.device = ""
        self.compute_type = ""
        self.errors: list[str] = []
        self.dll_dirs: list[str] = []

    # -- 加载 --------------------------------------------------------------
    def load(self) -> None:
        if self._model is not None:
            return
        self.dll_dirs = prepare_cuda_dll_dirs()
        try:
            import ctranslate2  # noqa: F401,PLC0415
            from faster_whisper import WhisperModel  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法导入 faster-whisper：{exc}") from exc

        for device, compute_type in self.FALLBACK[self.device_pref]:
            try:
                self._model = WhisperModel(
                    self.model_dir,
                    device=device,
                    compute_type=compute_type,
                    cpu_threads=self.cpu_threads,
                    local_files_only=self.local_files_only,
                )
                self.device, self.compute_type = device, compute_type
                return
            except Exception as exc:  # noqa: BLE001
                self.errors.append(f"{device}:{compute_type} -> {type(exc).__name__}: {exc}")
        raise RuntimeError("所有设备档位都无法加载模型：" + "; ".join(self.errors))

    # -- 转写 --------------------------------------------------------------
    def transcribe(
        self,
        media_path: str | Path,
        language: str | None = None,
        task: str = "transcribe",
        beam_size: int = 5,
        initial_prompt: str | None = None,
        vad_min_silence_ms: int = 500,
        no_speech_threshold: float = 0.85,
        condition_on_previous_text: bool = False,
        audio=None,
        on_segment=None,
        on_progress=None,
    ) -> TranscribeResult:
        """转写（task="transcribe"）或语音翻译（task="translate"，X -> 英文）。

        `audio` 可以是文件路径（faster-whisper 内部用 PyAV 解码），
        也可以是 16kHz 单声道 float32 numpy 数组（旧项目就是自己用 PyAV 切段后传入）。
        `on_segment(seg)` / `on_progress(fraction, msg)` 是给 UI 用的回调。
        """
        self.load()
        t0 = time.time()
        segments_iter, info = self._model.transcribe(
            audio if audio is not None else str(media_path),
            language=language or None,
            task=task,
            beam_size=int(beam_size),
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": int(vad_min_silence_ms)},
            condition_on_previous_text=bool(condition_on_previous_text),
            no_speech_threshold=float(no_speech_threshold),
            word_timestamps=False,
            initial_prompt=(initial_prompt or None),
        )
        duration = float(getattr(info, "duration", 0.0) or 0.0)
        out: list[Segment] = []
        for seg in segments_iter:
            text = (seg.text or "").strip()
            if not text:
                continue
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            if no_speech >= float(no_speech_threshold):
                continue  # 静音/噪声误识别，丢弃
            item = Segment(
                start=round(float(seg.start), 3),
                end=round(float(seg.end), 3),
                text=text,
                avg_logprob=round(float(getattr(seg, "avg_logprob", 0.0) or 0.0), 4),
                no_speech_prob=round(no_speech, 4),
                compression_ratio=round(float(getattr(seg, "compression_ratio", 0.0) or 0.0), 4),
            )
            out.append(item)
            if on_segment is not None:
                on_segment(item)
            if on_progress is not None and duration > 0:
                on_progress(min(1.0, item.end / duration), f"{item.end:.1f}s")
        if on_progress is not None:
            on_progress(1.0, "done")
        return TranscribeResult(
            segments=out,
            language=str(getattr(info, "language", "") or ""),
            language_probability=round(float(getattr(info, "language_probability", 0.0) or 0.0), 4),
            duration=round(duration, 3),
            device=self.device,
            compute_type=self.compute_type,
            model=Path(self.model_dir).name,
            load_seconds=0.0,
            transcribe_seconds=round(time.time() - t0, 3),
            task=task,
        )


# --------------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    try:  # Windows 控制台默认 GBK，中文/符号容易炸
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="faster-whisper 本地转写冒烟测试")
    ap.add_argument("audio", help="音频/视频文件路径（音轨由 PyAV 解码，支持 mp4/mkv/wav…）")
    ap.add_argument("--model-dir", default=str(Path(__file__).resolve().parents[2] / "models" / "small"),
                    help="本地模型目录（默认 <项目>/models/small）")
    ap.add_argument("--device", default="cpu", choices=["cpu", "cuda", "auto"])
    ap.add_argument("--language", default=None, help="源语言，如 en / zh；缺省自动检测")
    ap.add_argument("--task", default="transcribe", choices=["transcribe", "translate"],
                    help="translate = Whisper 原生语音翻译（输出英文）")
    ap.add_argument("--beam-size", type=int, default=5)
    ap.add_argument("--initial-prompt", default=None, help="术语提示词，减少同音字错误")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON（便于机器解析）")
    ap.add_argument("--srt", default=None, help="把结果写成 SRT 文件")
    args = ap.parse_args(argv)

    media = Path(args.audio)
    if not media.is_file():
        sys.stderr.write(f"[错误] 文件不存在：{media}\n")
        return 2
    if not Path(args.model_dir).is_dir():
        sys.stderr.write(f"[错误] 模型目录不存在：{args.model_dir}\n")
        return 2

    engine = AISubtitleEngine(args.model_dir, device=args.device)
    try:
        t_load = time.time()
        engine.load()
        load_s = round(time.time() - t_load, 3)
        print(f"[engine] device={engine.device} compute={engine.compute_type} "
              f"load={load_s}s dll_dirs={len(engine.dll_dirs)}", flush=True)
        res = engine.transcribe(
            media,
            language=args.language,
            task=args.task,
            beam_size=args.beam_size,
            initial_prompt=args.initial_prompt,
        )
        res.load_seconds = load_s
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[错误] {type(exc).__name__}: {exc}\n")
        if engine.errors:
            for e in engine.errors:
                sys.stderr.write(f"  设备尝试失败：{e}\n")
        return 3

    if args.json:
        print(json.dumps({
            "model": res.model, "device": res.device, "compute_type": res.compute_type,
            "task": res.task, "language": res.language,
            "language_probability": res.language_probability,
            "duration": res.duration, "load_seconds": res.load_seconds,
            "transcribe_seconds": res.transcribe_seconds, "rtf": res.realtime_factor,
            "segments": [s.to_dict() for s in res.segments],
        }, ensure_ascii=False, indent=2))
    else:
        print(f"[audio] duration={res.duration}s  language={res.language} "
              f"(p={res.language_probability})  task={res.task}")
        print(f"[perf ] transcribe={res.transcribe_seconds}s  RTF={res.realtime_factor}")
        print(f"[result] {len(res.segments)} segments")
        for s in res.segments:
            print(f"  [{s.start:7.2f} -> {s.end:7.2f}] logp={s.avg_logprob:+.3f} "
                  f"nsp={s.no_speech_prob:.3f}  {s.text}")

    if args.srt:
        Path(args.srt).write_text(res.to_srt(), encoding="utf-8")
        print(f"[srt  ] {args.srt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
