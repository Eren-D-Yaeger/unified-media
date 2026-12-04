"""V2.1 集成测试：**真实语音 → 真实转写**（P8 的 PASS 证据链）。

链路（全部真做，无 mock）：
1. Windows SAPI 合成一段英文语音 WAV（测试自己生成，不依赖别人留下的临时文件）；
2. ``SubprocessAsrBackend`` 用 ``.venv_ai`` + ``models/small`` 在独立子进程里转写；
3. 断言 ``segments > 0``、SRT 文件非空、文本里出现可识别的英文词；
4. 把产出的 SRT 交给 ``SubtitleEditor`` 读回，证明"落盘 → 重新加载"这条编辑通路可用。

若本机没有 SAPI 语音（极少数精简系统）或 AI 运行时缺失 → ``pytest.skip`` 记 BLOCKED。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.services.player.ai_subtitle import SubprocessAsrBackend, subtitle_output_path
from app.services.player.subtitle_edit import SubtitleEditor

pytestmark = [pytest.mark.integration, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]
ENGLISH_SENTENCE = "This is a local speech recognition test for Unified Media."


def _synthesize_speech(target: Path, *, voice: str = "") -> Path:
    """用 Windows SAPI 合成语音并写成 WAV（返回路径）。

    Raises:
        pytest.skip: 本机没有 System.Speech / 语音引擎。
    """
    select_voice = f"$s.SelectVoice('{voice}');" if voice else ""
    script = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"{select_voice}"
        f"$s.SetOutputToWaveFile('{target}');"
        f"$s.Speak('{ENGLISH_SENTENCE}');"
        "$s.Dispose();"
        "Write-Output 'OK'"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"BLOCKED：无法调用 Windows SAPI 生成语音（{exc}）")

    if completed.returncode != 0 or not target.is_file() or target.stat().st_size < 10_000:
        pytest.skip(
            "BLOCKED：本机 SAPI 语音合成不可用（"
            f"rc={completed.returncode}, stderr={completed.stderr.strip()[:200]}）"
        )
    return target


@pytest.fixture(scope="module")
def speech_wav(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("speech")
    return _synthesize_speech(folder / "en.wav")


@pytest.fixture(scope="module")
def asr_backend() -> SubprocessAsrBackend:
    backend = SubprocessAsrBackend()
    env = backend.probe_fast()
    if not env.available:
        pytest.skip(f"BLOCKED：AI 字幕前置条件不满足 —— {env.reason()}")
    return backend


def test_real_speech_transcribes_to_non_empty_srt(speech_wav: Path, asr_backend: SubprocessAsrBackend, tmp_path: Path) -> None:
    """真实语音 → segments>0 + 文本可识别 + SRT 非空。"""
    model_size = "small" if "small" in asr_backend.probe_fast().available_sizes else asr_backend.probe_fast().available_sizes[0]
    output = subtitle_output_path(speech_wav, language="en", kind="ai")

    progress_events: list[float] = []
    result = asr_backend.generate(
        speech_wav,
        output,
        model_size=model_size,
        language="en",
        task="transcribe",
        progress=lambda percent, _message: progress_events.append(percent),
    )

    assert result.ok is True, f"转写失败：{result.error}"
    assert result.segments >= 1, f"必须产出至少 1 段字幕，实际 {result.segments}"
    assert result.srt_path and Path(result.srt_path).is_file()

    content = Path(result.srt_path).read_text(encoding="utf-8").strip()
    assert content, "SRT 不能为空"
    assert "-->" in content, "SRT 必须包含时间轴"

    lowered = content.lower()
    keywords = ("speech", "recognition", "test", "unified", "media", "local")
    hits = [word for word in keywords if word in lowered]
    assert len(hits) >= 2, f"转写文本应可识别，实际命中 {hits}\n---\n{content}"


def test_produced_srt_can_be_reloaded_for_editing(speech_wav: Path, asr_backend: SubprocessAsrBackend) -> None:
    """AI 产出的 SRT 必须能被编辑器读回（P8 → P10 的接缝）。"""
    env = asr_backend.probe_fast()
    model_size = "small" if "small" in env.available_sizes else env.available_sizes[0]
    output = subtitle_output_path(speech_wav, language="en", kind="ai")
    result = asr_backend.generate(speech_wav, output, model_size=model_size, language="en")
    assert result.ok is True, result.error

    editor = SubtitleEditor(result.srt_path)
    assert len(editor) > 0, "编辑器读回 0 条字幕"

    original = editor.cues[0]
    assert editor.set_text(0, original.text + "（已编辑）")
    saved = editor.save()

    reloaded = SubtitleEditor(saved)
    assert reloaded.cues[0].text.endswith("（已编辑）"), "编辑结果必须落盘并在重新加载后生效"


def test_chinese_voice_is_optional_but_recorded(tmp_path: Path) -> None:
    """中文语音是可选验证：有音色就跑，没有就如实记录（不伪造）。"""
    wav = tmp_path / "zh.wav"
    try:
        _synthesize_speech(wav, voice="Microsoft Huihui Desktop")
    except BaseException:  # pytest.skip 也是 BaseException 的子类
        pytest.skip("BLOCKED：本机无中文 SAPI 音色（Microsoft Huihui Desktop），中文语音未验证；英文链路已 PASS")

    backend = SubprocessAsrBackend()
    env = backend.probe_fast()
    if not env.available:
        pytest.skip(f"BLOCKED：AI 前置条件不满足 —— {env.reason()}")

    output = subtitle_output_path(wav, language="zh", kind="ai")
    result = backend.generate(wav, output, model_size="small", language="zh")
    assert result.ok is True, result.error
    # QA S4：不允许恒真断言。中文必须真的产出 ≥1 段、SRT 非空、含时间轴、含文字
    assert result.segments >= 1, f"中文应至少 1 段，实际 {result.segments}"
    srt_text = Path(result.srt_path).read_text(encoding="utf-8")
    assert srt_text.strip(), "中文 SRT 不能为空"
    assert "-->" in srt_text, "中文 SRT 必须含时间轴"
    assert any(char.isalpha() or ord(char) > 0x4E00 for char in srt_text), "中文 SRT 必须含文字"
