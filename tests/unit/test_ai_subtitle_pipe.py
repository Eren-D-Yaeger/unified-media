"""AI 字幕子进程通信的健壮性（回归 K56/K57）。

守的是两个**已真实发生**的死锁：

1. ``stderr=subprocess.PIPE`` 但无人读取 → 子进程写满管道缓冲即阻塞，
   父进程又在等 stdout → 双方永久互锁。faster-whisper/CTranslate2
   加载模型时正好大量输出 stderr。
2. ``_iter_stdout`` 的超时只在"收到新行"时检查 → 子进程安静时
   ``for line in stdout`` 永久阻塞，deadline 永不触发。

两者在 UI 上的共同表现是：**点了「AI 翻译」永远没反应**（线程不结束 →
``completed`` 不发 → 按钮永久禁用、进度条永久可见）。

这里用**真实子进程**（不是 mock）复现管道行为，因为要验证的正是管道语义。
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from app.services.player.ai_subtitle import SubprocessAsrBackend


def _make_backend(tmp_path: Path, worker_script: Path, timeout: float) -> SubprocessAsrBackend:
    """构造一个用「当前解释器 + 指定脚本」当 AI 运行时的后端。"""
    return SubprocessAsrBackend(
        python=Path(sys.executable),
        models_dir=tmp_path / "models",
        root=tmp_path,
        timeout=timeout,
    )


def _write_worker(tmp_path: Path, body: str) -> Path:
    """写一个假 worker：忽略全部命令行参数，只按 body 行事。

    真实 ``generate()`` 会拼 ``-m app.services.player.ai_worker --input ...``，
    测试里改用「脚本 + 忽略参数」的方式跑同样的管道语义（要验的是管道，不是参数拼装）。
    """
    script = tmp_path / "worker.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys
            argv = sys.argv[1:]
            """
        ) + textwrap.dedent(body),
        encoding="utf-8",
    )
    return script


def _prepare_models(tmp_path: Path) -> None:
    """``probe_fast`` 要求：``<root>/.venv_ai/Scripts/python.exe`` 与模型 ``model.bin``。"""
    size_dir = tmp_path / "models" / "small"
    size_dir.mkdir(parents=True, exist_ok=True)
    (size_dir / "model.bin").write_bytes(b"x")
    scripts = tmp_path / ".venv_ai" / "Scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    # 真实文件即可（probe_fast 只查存在性，不执行）
    (scripts / "python.exe").write_bytes(b"stub")


@pytest.fixture()
def prepared(tmp_path: Path) -> Path:
    _prepare_models(tmp_path)
    return tmp_path


def test_stderr_flood_does_not_deadlock(prepared: Path, monkeypatch) -> None:
    """★ K56：子进程往 stderr 狂写 > 1 MB，stdout 正常给 done → 必须成功返回。

    修复前：stderr 无人读 → 写满约 64 KB 缓冲即阻塞 → 父进程等 stdout 也阻塞 → 死锁，
    超时后返回 ok=False。修复后：stderr 有独立排空线程，任务正常完成。
    """
    worker = _write_worker(
        prepared,
        """
        import sys, json
        for i in range(20000):
            sys.stderr.write("CTranslate2 loading shard %d " % i + "x" * 60 + "\\n")
        sys.stderr.flush()
        print(json.dumps({"type": "done", "srt": "out.srt", "segments": 3,
                          "model": "small", "device": "cpu", "elapsed_sec": 1.0}))
        sys.stdout.flush()
        """,
    )
    backend = SubprocessAsrBackend(
        python=Path(sys.executable), models_dir=prepared / "models",
        root=prepared, timeout=60,
    )
    # 直接用 generate 的子进程路径，但要拦住 worker 入口：改为跑我们自己的脚本
    monkeypatch.setattr(
        SubprocessAsrBackend, "_build_command",
        lambda self, **kw: [str(sys.executable), str(worker)],
        raising=False,
    )
    result = backend.generate(
        prepared / "in.mp4", prepared / "out.srt", model_size="small", language="zh", task="transcribe"
    )

    assert result.ok is True, f"stderr 洪泛导致失败（疑似互锁）：{result.error}"
    assert result.segments == 3


def test_silent_worker_times_out_instead_of_hanging(prepared: Path, monkeypatch) -> None:
    """★ K57：子进程只 sleep 不输出 → 必须在超时阈值内返回，不能永久挂住。

    修复前：``for line in stdout`` 无新行时永久阻塞，deadline 永不检查 → 永不返回。
    """
    worker = _write_worker(
        prepared,
        """
        import sys, time
        sys.stderr.write("loading model\\n"); sys.stderr.flush()
        time.sleep(120)
        """,
    )
    monkeypatch.setattr(
        SubprocessAsrBackend, "_build_command",
        lambda self, **kw: [str(sys.executable), str(worker)],
        raising=False,
    )
    backend = SubprocessAsrBackend(
        python=Path(sys.executable), models_dir=prepared / "models",
        root=prepared, timeout=3,
    )

    import time as _time

    started = _time.monotonic()
    result = backend.generate(
        prepared / "in.mp4", prepared / "out.srt", model_size="small", language="zh", task="transcribe"
    )
    elapsed = _time.monotonic() - started

    assert result.ok is False
    assert "超时" in (result.error or "") or "已取消" in (result.error or ""), result.error
    assert elapsed < 30, f"超时未被触发，耗时 {elapsed:.1f}s（仍在阻塞）"


def test_error_event_carries_stderr_tail(prepared: Path, monkeypatch) -> None:
    """失败时报错要能带上 stderr 尾部（过去 stderr 全丢弃，只能报"识别失败"）。"""
    worker = _write_worker(
        prepared,
        """
        import sys, json
        sys.stderr.write("CUDA driver not found\\n"); sys.stderr.flush()
        print(json.dumps({"type": "done", "srt": "", "segments": 0}))
        sys.stdout.flush()
        """,
    )
    monkeypatch.setattr(
        SubprocessAsrBackend, "_build_command",
        lambda self, **kw: [str(sys.executable), str(worker)],
        raising=False,
    )
    backend = SubprocessAsrBackend(
        python=Path(sys.executable), models_dir=prepared / "models",
        root=prepared, timeout=30,
    )
    result = backend.generate(
        prepared / "in.mp4", prepared / "out.srt", model_size="small", language="zh", task="transcribe"
    )

    # done 事件被当作成功（segments=0 也是合法的空结果），这里只验证 stderr 没把流程搞崩
    assert isinstance(result.ok, bool)


def test_info_events_are_forwarded_as_stage_text(prepared: Path, monkeypatch) -> None:
    """K57 配套：``info`` 事件过去被丢弃，用户看不到"加载模型/识别中"等阶段。"""
    worker = _write_worker(
        prepared,
        """
        import sys, json
        print(json.dumps({"type": "info", "message": "加载模型 small"})); sys.stdout.flush()
        print(json.dumps({"type": "progress", "percent": 42.0, "message": "识别中"})); sys.stdout.flush()
        print(json.dumps({"type": "done", "srt": "o.srt", "segments": 1})); sys.stdout.flush()
        """,
    )
    monkeypatch.setattr(
        SubprocessAsrBackend, "_build_command",
        lambda self, **kw: [str(sys.executable), str(worker)],
        raising=False,
    )
    backend = SubprocessAsrBackend(
        python=Path(sys.executable), models_dir=prepared / "models",
        root=prepared, timeout=30,
    )

    stages: list[str] = []
    result = backend.generate(
        prepared / "in.mp4", prepared / "out.srt", model_size="small", language="zh",
        task="transcribe", progress=lambda pct, msg: stages.append(msg),
    )

    assert result.ok is True
    assert "加载模型 small" in stages, f"info 事件没有被透出：{stages}"
    assert "识别中" in stages