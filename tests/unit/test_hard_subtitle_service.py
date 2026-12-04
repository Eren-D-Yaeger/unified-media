"""硬字幕 OCR 服务单测（``app/services/player/hard_subtitle_service.py``）。

设计取舍：**绝大多数用例不跑真 OCR**（一次 58 秒、依赖 1.2 GB 组件）。子进程执行
被抽成可注入的 runner（``HardSubtitleService(_runner=...)``），假 runner 负责
"吐预设 stdout 行 + 建 output 文件 + 返回退出码"，于是进度解析、取消、超时、
成功/失败判定全都能在毫秒级覆盖。

但纯粹打假 runner 会漏掉"读线程 + 杀进程树"这条最容易死锁的路径，所以另有两条
用**真子进程**（``sys.executable`` 跑一小段脚本）的用例验证取消与超时真的能停。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from app.services.player import hard_subtitle_service as hss
from app.services.player.hard_subtitle_service import (
    HardSubtitleService,
    find_videocr_exe,
    probe_environment,
)

pytestmark = pytest.mark.unit

#: 本机解压好的真实组件（存在才跑"真组件探测"用例）。
#: 1.4.0 集成后组件从 .smoke 移到了 dist\videocr，改成走服务自己的探测，
#: 否则组件一挪位置这条用例就静默跳过（等于永远不再验证 --help 判据）。
_REAL_EXE = find_videocr_exe() or (
    Path(__file__).resolve().parents[2]
    / ".smoke"
    / "videocr"
    / "videocr-cli-CPU-v1.6.0"
    / "videocr-cli.exe"
)

_SAMPLE_SRT = """1
00:00:00,666 --> 00:00:03,400
我宁愿绿你都不舍得和你分手

2
00:00:03,400 --> 00:00:04,800
你还说我不爱你
"""


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把数据根指到临时目录，并清掉环境变量覆盖，保证探测结果可预期。"""
    monkeypatch.delenv(hss.ENV_VIDEOCR, raising=False)
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    monkeypatch.setenv("UNIFIEDMEDIA_HOME", str(home))
    return home


def _make_exe(directory: Path, name: str = hss.EXE_NAME) -> Path:
    """造一个"看起来像 exe"的空文件（探测只看 is_file()，不看内容）。"""
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / name
    exe.write_bytes(b"MZ")
    return exe


class _FakeRunner:
    """假 runner：模拟 videocr-cli 的 stdout、输出文件与退出码。

    它和真 runner 遵守同一份契约：每读到一行就 ``spec.on_line(line)``，每行之后
    检查 ``spec.cancel_event`` / ``spec.should_stop()``（与 :func:`hss._run_process`
    的检查点一致），这样取消链路是被真正走到的，而不是靠服务层特判。
    """

    def __init__(
        self,
        lines: tuple[str, ...] = (
            "Step 1/3: Extracting images from video...",
            "Step 3/3: Performing OCR on image 10 of 20",
            "Step 3/3: Performing OCR on image 20 of 20",
            "Generating subtitles...",
        ),
        *,
        returncode: int | None = 0,
        srt: str = _SAMPLE_SRT,
        write_file: bool = True,
        sleep_s: float = 0.01,
        line_sleep_s: float = 0.0,
    ) -> None:
        self.lines = lines
        self.returncode = returncode
        self.srt = srt
        self.write_file = write_file
        self.sleep_s = sleep_s
        self.line_sleep_s = line_sleep_s
        self.specs: list[hss._RunSpec] = []

    def __call__(self, spec: hss._RunSpec) -> hss._RunOutcome:
        self.specs.append(spec)
        for line in self.lines:
            spec.on_line(line)
            if self.line_sleep_s:
                time.sleep(self.line_sleep_s)
            if spec.cancel_event.is_set() or spec.should_stop():
                return hss._RunOutcome(returncode=None, cancelled=True, tail=[line])
        time.sleep(self.sleep_s)
        output = spec.output_path()
        if self.write_file and output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(self.srt, encoding="utf-8")
        return hss._RunOutcome(returncode=self.returncode, tail=list(self.lines))


# ---------------------------------------------------------------------------
# 1. 进度解析（纯函数）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("line", "expected_percent", "needle"),
    [
        # 实测原文：561/584 → 561 / 584 * 95 ≈ 91.28
        ("Step 3/3: Performing OCR on image 561 of 584", 561 / 584 * 95.0, "561/584"),
        ("Step 3/3: Performing OCR on image 584 of 584", 95.0, "584/584"),
        ("Step 3/3: Performing OCR on image 1 of 584", 1 / 584 * 95.0, "1/584"),
        ("Step 1/3: Extracting images from video...", 0.0, "抽帧"),
        # v1.6.0 真实 stdout（任务书给的是旧版措辞，抽帧阶段实际长这样）
        (
            "Step 1/3: Processing video... Current: 00:00:01 / 00:00:04, Frame: 1",
            0.0,
            "00:00:01/00:00:04",
        ),
        ("Step 2/3: Performing Text-Detection on image 1 of 2", 0.0, "1/2"),
        ("Generating subtitles...", 97.0, "SRT"),
    ],
)
def test_parse_progress_line_hits(
    line: str, expected_percent: float, needle: str
) -> None:
    parsed = hss._parse_progress_line(line)
    assert parsed is not None, f"应当解析出进度：{line!r}"
    percent, message = parsed
    assert percent == pytest.approx(expected_percent, abs=1e-6)
    assert 0.0 <= percent <= 100.0
    assert needle in message


def test_early_phases_never_exceed_first_ocr_step() -> None:
    """抽帧/文本检测阶段保持 0%，否则长视频的进度条会倒退到 0.16%。"""
    early = [
        hss._parse_progress_line("Step 1/3: Processing video... Current: 00:00:30 / 00:03:04, Frame: 900"),
        hss._parse_progress_line("Step 1/3: Extracting images from video..."),
        hss._parse_progress_line("Step 2/3: Performing Text-Detection on image 2 of 2"),
    ]
    assert all(item is not None for item in early)
    assert [item[0] for item in early if item] == [0.0, 0.0, 0.0]
    first_ocr = hss._parse_progress_line("Step 3/3: Performing OCR on image 1 of 584")
    assert first_ocr is not None
    assert first_ocr[0] >= 0.0


def test_parse_progress_ocr_stage_stays_below_100() -> None:
    """OCR 阶段最多到 95%，最后 5% 留给"生成 SRT/落盘"。"""
    parsed = hss._parse_progress_line("Step 3/3: Performing OCR on image 584 of 584")
    assert parsed is not None
    assert parsed[0] == pytest.approx(95.0)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "   ",
        "Step 2/3: ...",
        "Generating",  # 只有半句，不该命中
        "ERROR: 乱码 \x00\ufffd",
        "WARNING: paddle 版本检查",
    ],
)
def test_parse_progress_line_ignores_noise(line: str) -> None:
    assert hss._parse_progress_line(line) is None


# ---------------------------------------------------------------------------
# 2. find_videocr_exe：目录布局
# ---------------------------------------------------------------------------
def test_find_exe_flat_layout(isolated_home: Path, tmp_path: Path) -> None:
    root = tmp_path / "install"
    exe = _make_exe(root / hss.COMPONENT_DIR_NAME)
    assert find_videocr_exe(root) == exe.resolve()


def test_find_exe_versioned_layout(isolated_home: Path, tmp_path: Path) -> None:
    root = tmp_path / "install"
    exe = _make_exe(root / hss.COMPONENT_DIR_NAME / "videocr-cli-CPU-v1.6.0")
    assert find_videocr_exe(root) == exe.resolve()


def test_find_exe_parent_level_layout(isolated_home: Path, tmp_path: Path) -> None:
    """安装根是 ``dist/`` 时，组件在 ``dist/../videocr`` 也要找到。"""
    root = tmp_path / "dist"
    root.mkdir()
    exe = _make_exe(root.parent / hss.COMPONENT_DIR_NAME / "videocr-cli-CPU-v1.6.0")
    assert find_videocr_exe(root) == exe.resolve()


def test_find_exe_nothing_anywhere(isolated_home: Path, tmp_path: Path) -> None:
    root = tmp_path / "install"
    root.mkdir()
    assert find_videocr_exe(root) is None


def test_searched_paths_lists_all_rules(isolated_home: Path, tmp_path: Path) -> None:
    text = "；".join(hss.searched_paths(tmp_path / "install"))
    assert hss.ENV_VIDEOCR in text
    assert hss.SETTINGS_KEY_VIDEOCR_DIR in text
    assert hss.EXE_NAME in text


# ---------------------------------------------------------------------------
# 3. 环境变量 / 设置项覆盖
# ---------------------------------------------------------------------------
def test_env_override_with_exe_path(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _make_exe(tmp_path / "custom", "videocr-cli.exe")
    monkeypatch.setenv(hss.ENV_VIDEOCR, str(fake))
    # install 根下什么都没有，仍然应命中环境变量
    assert find_videocr_exe(tmp_path / "nothing") == fake.resolve()


def test_env_override_with_directory(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _make_exe(tmp_path / "custom" / "videocr-cli-CPU-v1.6.0")
    monkeypatch.setenv(hss.ENV_VIDEOCR, str(exe.parent.parent))
    assert find_videocr_exe(tmp_path / "nothing") == exe.resolve()


def test_settings_videocr_dir(isolated_home: Path, tmp_path: Path) -> None:
    exe = _make_exe(tmp_path / "component")
    settings = isolated_home / "config" / "settings.json"
    settings.write_text(
        '{"videocr_dir": "%s"}' % str(tmp_path / "component").replace("\\", "\\\\"),
        encoding="utf-8",
    )
    assert find_videocr_exe(tmp_path / "nothing") == exe.resolve()


def test_settings_broken_json_is_ignored(isolated_home: Path, tmp_path: Path) -> None:
    settings = isolated_home / "config" / "settings.json"
    settings.write_text("{ not json", encoding="utf-8")
    exe = _make_exe(tmp_path / "install" / hss.COMPONENT_DIR_NAME)
    assert find_videocr_exe(tmp_path / "install") == exe.resolve()


# ---------------------------------------------------------------------------
# 4. 前置校验
# ---------------------------------------------------------------------------
def test_extract_missing_video(tmp_path: Path) -> None:
    runner = _FakeRunner()
    service = HardSubtitleService(exe=tmp_path / "videocr-cli.exe", _runner=runner)
    result = service.extract(tmp_path / "nope.mp4", tmp_path / "out.srt")
    assert result.ok is False
    assert "不存在" in result.error
    assert result.elapsed_s >= 0.0
    assert runner.specs == [], "前置校验失败时不该起子进程"


def test_extract_creates_output_directory(tmp_path: Path) -> None:
    video = tmp_path / "视频 含空格#1.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "deep" / "nested" / "字幕.srt"
    runner = _FakeRunner()
    service = HardSubtitleService(exe=_make_exe(tmp_path / "component"), _runner=runner)
    result = service.extract(video, output)
    assert result.ok is True
    assert output.is_file()


# ---------------------------------------------------------------------------
# 5. 完整流程（假 runner）
# ---------------------------------------------------------------------------
def test_extract_success_full_flow(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "out.srt"
    exe = _make_exe(tmp_path / "component")

    progress: list[tuple[float, str]] = []
    runner = _FakeRunner()
    service = HardSubtitleService(exe=exe, _runner=runner)

    result = service.extract(
        video, output, lang="ch", on_progress=lambda p, m: progress.append((p, m))
    )

    assert result.ok is True
    assert result.error == ""
    assert result.cancelled is False
    assert Path(result.srt_path) == output
    assert result.segments == 2
    assert result.elapsed_s > 0.0

    assert progress, "on_progress 至少要被调用一次"
    percents = [percent for percent, _message in progress]
    assert percents == sorted(percents), "进度必须单调不减"
    assert percents[0] == 0.0
    assert percents[-2] == pytest.approx(97.0), "倒数第二个进度是\"正在生成 SRT\""
    assert percents[-1] == 100.0
    assert any("帧" in message for _percent, message in progress)
    assert progress[-1][1] == "完成"

    spec = runner.specs[0]
    assert spec.command[0] == str(exe)
    assert spec.command[1:] == [
        "--video_path",
        str(video),
        "--output",
        str(output),
        "--lang",
        "ch",
        "--use_gpu",
        "false",
    ]
    assert spec.cwd == exe.parent


def test_extract_swallows_progress_callback_errors(tmp_path: Path) -> None:
    """UI 回调自己崩了不能影响进程读取与最终结果。"""
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "out.srt"
    exe = _make_exe(tmp_path / "component")

    def boom(_percent: float, _message: str) -> None:
        raise RuntimeError("UI 炸了")

    service = HardSubtitleService(exe=exe, _runner=_FakeRunner())
    result = service.extract(video, output, on_progress=boom)
    assert result.ok is True
    assert result.segments == 2


# ---------------------------------------------------------------------------
# 6. 假 runner 返回非 0 / 空文件
# ---------------------------------------------------------------------------
def test_extract_nonzero_exit_keeps_stdout_tail(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    exe = _make_exe(tmp_path / "component")
    runner = _FakeRunner(
        lines=(
            "Step 1/3: Extracting images from video...",
            "Traceback (most recent call last):",
            "RuntimeError: 模型文件缺失",
        ),
        returncode=1,
        write_file=False,
    )
    service = HardSubtitleService(exe=exe, _runner=runner)
    result = service.extract(video, tmp_path / "out.srt")
    assert result.ok is False
    assert result.cancelled is False
    assert "退出码 1" in result.error
    assert "模型文件缺失" in result.error


def test_extract_empty_srt_is_failure(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    exe = _make_exe(tmp_path / "component")
    runner = _FakeRunner(srt="", write_file=True)
    service = HardSubtitleService(exe=exe, _runner=runner)
    result = service.extract(video, tmp_path / "out.srt")
    assert result.ok is False
    assert "没生成字幕" in result.error


def test_extract_missing_srt_is_failure(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    exe = _make_exe(tmp_path / "component")
    runner = _FakeRunner(write_file=False)
    service = HardSubtitleService(exe=exe, _runner=runner)
    result = service.extract(video, tmp_path / "out.srt")
    assert result.ok is False
    assert "没生成字幕" in result.error


# ---------------------------------------------------------------------------
# 7. 取消
# ---------------------------------------------------------------------------
def test_extract_cancelled_by_should_stop(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "out.srt"
    exe = _make_exe(tmp_path / "component")

    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] >= 3  # 跑到第 3 行时"用户点了取消"

    service = HardSubtitleService(exe=exe, _runner=_FakeRunner())
    result = service.extract(video, output, should_stop=should_stop)

    assert result.cancelled is True
    assert result.ok is False
    assert result.error == "已取消"
    assert calls["n"] >= 3
    assert not output.exists(), "取消后不该留下半成品 SRT"


def test_extract_leaves_pre_existing_srt_on_cancel(tmp_path: Path) -> None:
    """取消时只删本次写出来的文件：取消前就存在且没被改过的旧文件保留。"""
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "out.srt"
    output.write_text("旧字幕", encoding="utf-8")
    old_mtime = output.stat().st_mtime_ns
    exe = _make_exe(tmp_path / "component")

    service = HardSubtitleService(exe=exe, _runner=_FakeRunner())
    result = service.extract(video, output, should_stop=lambda: True)

    assert result.cancelled is True
    assert output.exists()
    assert output.stat().st_mtime_ns == old_mtime


def test_cancel_from_other_thread_sets_event(tmp_path: Path) -> None:
    """``cancel()`` 只置位事件，不动子进程（避免和读线程抢 stdout）。"""
    exe = _make_exe(tmp_path / "component")
    runner = _FakeRunner(line_sleep_s=0.05)
    service = HardSubtitleService(exe=exe, _runner=runner)

    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    output = tmp_path / "out.srt"

    thread = threading.Thread(target=lambda: (time.sleep(0.05), service.cancel()))
    thread.start()
    result = service.extract(video, output, should_stop=service._cancel_event.is_set)
    thread.join(timeout=5)

    assert result.cancelled is True
    assert result.ok is False
    assert service._cancel_event.is_set()


# ---------------------------------------------------------------------------
# 8. 真实子进程：取消 / 超时（验证读线程与杀进程树）
# ---------------------------------------------------------------------------
_SLOW_SCRIPT = (
    "import sys, time\n"
    "print('Step 3/3: Performing OCR on image 1 of 100', flush=True)\n"
    "time.sleep(30)\n"
)


def test_real_runner_cancel_kills_process(tmp_path: Path) -> None:
    started = time.monotonic()
    lines: list[str] = []
    spec = hss._RunSpec(
        command=[sys.executable, "-c", _SLOW_SCRIPT],
        cwd=tmp_path,
        on_line=lines.append,
        should_stop=lambda: time.monotonic() - started > 0.5,
        cancel_event=threading.Event(),
        timeout_s=60.0,
    )
    outcome = hss._run_process(spec)
    elapsed = time.monotonic() - started

    assert outcome.cancelled is True
    assert outcome.timed_out is False
    assert elapsed < 20.0, f"取消失败，实际耗时 {elapsed:.1f}s"
    assert any("OCR on image" in line for line in lines)


def test_real_runner_timeout(tmp_path: Path) -> None:
    started = time.monotonic()
    spec = hss._RunSpec(
        command=[sys.executable, "-c", _SLOW_SCRIPT],
        cwd=tmp_path,
        on_line=lambda _line: None,
        should_stop=lambda: False,
        cancel_event=threading.Event(),
        timeout_s=1.0,
    )
    outcome = hss._run_process(spec)
    elapsed = time.monotonic() - started

    assert outcome.timed_out is True
    assert outcome.cancelled is False
    assert elapsed < 20.0, f"超时没生效，实际耗时 {elapsed:.1f}s"
    assert "OCR on image" in "\n".join(outcome.tail)


def test_real_runner_missing_executable(tmp_path: Path) -> None:
    spec = hss._RunSpec(
        command=[str(tmp_path / "definitely-missing.exe")],
        cwd=tmp_path,
        on_line=lambda _line: None,
        should_stop=lambda: False,
        cancel_event=threading.Event(),
        timeout_s=10.0,
    )
    outcome = hss._run_process(spec)
    assert outcome.error
    assert "无法启动" in outcome.error


# ---------------------------------------------------------------------------
# 9. 环境探测
# ---------------------------------------------------------------------------
def test_probe_explicit_missing_exe(tmp_path: Path) -> None:
    service = HardSubtitleService(exe=tmp_path / "nope" / "videocr-cli.exe")
    env = service.probe()
    assert env.available is False
    assert env.reason, "不可用时必须给人看的原因"
    assert "不存在" in env.reason
    assert env.exe_path.endswith("videocr-cli.exe")


def test_probe_without_component(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hss, "find_videocr_exe", lambda root=None: None)
    env = probe_environment()
    assert env.available is False
    assert env.reason
    assert hss.EXE_NAME in env.reason  # 提示里要说清找的是哪个文件


def test_extract_without_exe_reports_searched_paths(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hss, "find_videocr_exe", lambda root=None: None)
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    service = HardSubtitleService(_runner=_FakeRunner())
    result = service.extract(video, tmp_path / "out.srt")
    assert result.ok is False
    assert "未找到 videocr-cli.exe" in result.error
    assert hss.ENV_VIDEOCR in result.error


def test_probe_real_component_if_present() -> None:
    """本机有真组件时验证 ``--help`` 判据（退出码非 0 但能跑，不能判成坏）。"""
    if not _REAL_EXE.is_file():
        pytest.skip("本机未解压 videocr 组件")
    env = HardSubtitleService(exe=_REAL_EXE).probe()
    assert env.available is True, env.reason
    assert env.size_mb > 100.0
    assert env.exe_path == str(_REAL_EXE)
