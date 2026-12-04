"""V3 集成测试：真实 yt-dlp 下载（网络不可用时必须 BLOCKED，不许假 PASS）。

判定规则（与 docs/TEST_RESULTS.md 的门禁口径一致）：
- 能连上并下到文件 → 断言最终路径存在、可播放（ffprobe 或大小>0）→ **PASS**
- 连不上/被拦截/超时 → ``pytest.skip`` 并写明原因 → **BLOCKED**（不是 PASS）
- 下到了但路径不对 → **FAIL**（这是真缺陷）

用 ``python -m app.services.downloader`` **CLI** 跑，顺带证明"下载核心可脱离 GUI 独立运行"。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.network, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 小而公开的直链（yt-dlp generic 提取器可处理）。
#:
#: 为什么是多个 URL 且境内优先：
#: ``download.samplelib.com`` 在本机实测返回 ``Content-Type: text/html``（169 字节的拦截页），
#: 根本不是 mp4 —— 用它会让这个用例**永远只能 skip**，看起来像"网络受限"，
#: 实际是 URL 本身被替换了。境内 ``w3school.com.cn`` 的 237 KB mp4 实测可用，
#: 因此主用境内、备用境外，两者都不通才判 BLOCKED。
TEST_URLS: tuple[str, ...] = (
    "https://www.w3school.com.cn/i/movie.mp4",      # 境内，video/mp4，243,104 B
    "https://download.samplelib.com/mp4/sample-5s.mp4",  # 境外备用
)
#: 向后兼容：仍暴露单值常量（旧引用）
TEST_URL = TEST_URLS[0]
TIMEOUT_SECONDS = 45


def _run_cli(url: str, out_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable, "-m", "app.services.downloader",
            url, "--dir", str(out_dir), "--json", "--concurrency", "1",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
    )


def test_cli_self_check_runs_without_gui() -> None:
    """无 GUI 自检：CLI 能打印出"将要执行的命令"（含 marker 与 id 模板）。"""
    completed = subprocess.run(
        [sys.executable, "-m", "app.services.downloader", "--self-check", "--dir", "downloads"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert "after_move:__DOWNLOADED_FILE__" in completed.stdout
    assert "[%(id)s]" in completed.stdout


def test_real_download_returns_verified_path(tmp_path: Path) -> None:
    """真实下载一个小文件，完成事件必须给出存在且非空的最终路径。

    依次尝试 ``TEST_URLS``（境内优先、境外备用）：第一个成功的就断言；
    全部超时或全部失败才记 ``BLOCKED``。**任何情况下都不许把失败写成 PASS。**
    """
    out_dir = tmp_path / "dl"
    attempts: list[str] = []
    payload: dict | None = None
    completed: subprocess.CompletedProcess[str] | None = None

    for url in TEST_URLS:
        try:
            candidate = _run_cli(url, out_dir)
        except subprocess.TimeoutExpired:
            attempts.append(f"{url} → 超时 {TIMEOUT_SECONDS}s")
            continue
        body: dict | None = None
        for line in candidate.stdout.splitlines():
            line = line.strip()
            if line.startswith("{") and '"summary"' in line:
                body = json.loads(line)
        if candidate.returncode == 0 and body:
            payload, completed = body, candidate
            break
        last = (candidate.stderr or candidate.stdout or "").strip().splitlines()
        attempts.append(f"{url} → 退出码={candidate.returncode}；{last[-1][:160] if last else '无输出'}")

    if payload is None or completed is None:
        pytest.skip(
            "BLOCKED：所有候选 URL 都不可用（网络受限或站点被拦截），未做任何伪造。"
            + " | ".join(attempts)
        )

    summary = payload.get("summary") or []
    assert summary, "CLI 没有给出 summary"
    result = summary[0]
    assert result["ok"] is True, f"下载失败：{result.get('error')}"
    assert result["verified"] is True, "必须完成存在性校验"

    final_path = Path(result["final_path"])
    assert final_path.is_file(), f"最终路径不存在：{final_path}"
    assert final_path.stat().st_size > 0, "最终文件为空"
    assert final_path.resolve().is_relative_to(out_dir.resolve()), "最终路径必须在下载目录内"

    if shutil.which("ffprobe"):
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(final_path)],
            capture_output=True, text=True, timeout=60,
        )
        assert probe.returncode == 0, f"产物不是可解析媒体：{probe.stderr}"
        assert float(probe.stdout.strip() or 0) > 0
