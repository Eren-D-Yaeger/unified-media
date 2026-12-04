"""子进程执行器（零 Qt，可取消，Windows 下不弹黑框）。

职责：跑一条命令、逐行回调 stdout、支持取消（终止整棵进程树）、返回退出码。

为什么必须终止**整棵**进程树：yt-dlp 会 spawn ffmpeg 做合并；
只 kill 父进程会留下 ffmpeg 孤儿进程继续写盘（旧项目
`_terminate_process_tree` 就是为这个存在的）。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

LineCallback = Callable[[str], None]

#: 打包/无控制台运行时不要弹黑框
CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class ProcessOutcome:
    """一次子进程执行的结果。"""

    exit_code: int
    cancelled: bool = False
    lines: list[str] = field(default_factory=list)
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.cancelled


class ProcessRunner:
    """命令执行器（可注入，便于测试时替换成 fake）。"""

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self._logger = logger or logging.getLogger("unifiedmedia.downloader.runner")
        self._process: subprocess.Popen[str] | None = None
        self._cancelled = False

    # ---- 取消 -----------------------------------------------------------
    def cancel(self) -> None:
        """请求取消并终止当前进程树（幂等）。"""
        self._cancelled = True
        process = self._process
        if process is None or process.poll() is not None:
            return
        self._terminate_tree(process)

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def _terminate_tree(self, process: subprocess.Popen[str]) -> None:
        """先温和终止，再强杀（Windows 用 taskkill /T /F）。"""
        pid = process.pid
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=CREATE_NO_WINDOW,
                )
            else:  # pragma: no cover - 本项目目标平台是 Windows
                os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:  # noqa: BLE001 - 终止失败时退回 kill
            self._logger.warning("终止进程树失败，退回 kill：pid=%s", pid, exc_info=True)
            try:
                process.kill()
            except Exception:  # noqa: BLE001
                self._logger.exception("kill 亦失败：pid=%s", pid)

    # ---- 执行 -----------------------------------------------------------
    def run(
        self,
        command: list[str],
        *,
        on_line: LineCallback | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> ProcessOutcome:
        """执行命令并逐行回调 stdout。

        Args:
            command: 完整命令（含解释器）。
            on_line: 每读到一行调用一次（含 stderr 合并进来的行）。
            cwd: 工作目录。
            env: 覆盖的环境变量（在继承的基础上合并）。
        """
        self._cancelled = False
        child_env = dict(os.environ)
        child_env.setdefault("PYTHONIOENCODING", "utf-8")
        child_env.setdefault("PYTHONUNBUFFERED", "1")
        if env:
            child_env.update(env)

        self._logger.info("执行：%s", " ".join(command))
        lines: list[str] = []
        stderr_tail: list[str] = []

        try:
            self._process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,   # 合并：yt-dlp 的进度在 stdout，错误在 stderr
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(cwd) if cwd else None,
                env=child_env,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            return ProcessOutcome(exit_code=-1, stderr_tail=f"无法启动进程：{exc}")

        process = self._process
        assert process.stdout is not None
        try:
            for raw_line in process.stdout:
                line = raw_line.rstrip("\n")
                lines.append(line)
                if len(stderr_tail) < 20:
                    stderr_tail.append(line)
                else:
                    stderr_tail.pop(0)
                    stderr_tail.append(line)
                if on_line is not None:
                    try:
                        on_line(line)
                    except Exception:  # noqa: BLE001 - 回调异常不能中断下载
                        self._logger.exception("输出回调失败")
        finally:
            exit_code = process.wait()
            self._process = None

        return ProcessOutcome(
            exit_code=exit_code,
            cancelled=self._cancelled,
            lines=lines,
            stderr_tail="\n".join(stderr_tail[-10:]),
        )
