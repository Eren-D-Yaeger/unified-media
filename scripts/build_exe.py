"""构建 exe（**改名切换**：构建失败自动回滚旧成品，绝不让你手上没有能用的软件）。

## 为什么需要它

PyInstaller 的 ``--noconfirm`` 会**先删掉输出目录再写**。所以直接在 ``dist\\UnifiedMedia``
上构建时，一旦构建中途失败（被杀、报错、或文件被占用产出残缺包），
**旧的可执行文件已经没了** —— 用户手上就没有能用的软件。

## 做法（rename 不复制数据，瞬间完成）

```
1. 关掉正在运行的 UnifiedMedia.exe（否则 Windows 拒绝改名被占用的目录）
2. dist\\_prev 若存在 → 先删（上次失败没清理的残留）
3. dist\\UnifiedMedia → 改名 dist\\_prev      ← 旧成品完好，只是换了名字
4. PyInstaller 构建出新的 dist\\UnifiedMedia
5. 验证：退出码 + 关键产物 + 冒烟跑 --version
6. 成功 → 删掉 dist\\_prev（空间释放）
   失败 → 删掉半成品，dist\\_prev 改名回 dist\\UnifiedMedia（一秒回到旧版）
```

**磁盘影响**：平时 706 MB 不变；只在构建那 1–2 分钟里新旧并存（约 1.4 GB 峰值）。

## 用法

```
.venv\\Scripts\\python.exe scripts\\build_exe.py            # 正常构建
.venv\\Scripts\\python.exe scripts\\build_exe.py --keep-old # 构建成功后也保留 _prev
```

退出码：``0`` 成功；``1`` 失败但已回滚；``2`` 失败且回滚也失败（需要人工介入）。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_ROOT = REPO_ROOT / "dist"
DIST = DIST_ROOT / "UnifiedMedia"
PREV = DIST_ROOT / "_prev"
SPEC = REPO_ROOT / "build" / "UnifiedMedia.spec"
WORKPATH = REPO_ROOT / "build" / "work"
PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"

#: 关键产物及其最小体积（字节）。**体积下限**用来识别"构建报成功但产物残缺"——
#: 1.1.0 出过一次：exe 在运行锁住文件，PyInstaller 报 Build complete，
#: 但 zip 只有 106 MB，ffmpeg/ffprobe/ytdlp_runner 全缺。
REQUIRED_ARTIFACTS: tuple[tuple[str, int], ...] = (
    ("UnifiedMedia.exe", 5_000_000),
    (r"_internal\lib\mpv\libmpv-2.dll", 50_000_000),
    (r"_internal\bin\ffmpeg.exe", 100_000_000),
    (r"_internal\bin\ffprobe.exe", 100_000_000),
    (r"_internal\bin\ytdlp_runner.exe", 10_000_000),
)

SMOKE_TIMEOUT_S = 120


def log(message: str) -> None:
    print(message, flush=True)


def kill_running_app() -> int:
    """关掉所有 UnifiedMedia.exe 进程，返回被关掉的数量。

    必须先关：Windows 不允许重命名"有打开文件"的目录，
    而 exe/_internal 里的 dll 只要程序在跑就被占用。
    """
    if sys.platform != "win32":
        return 0
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-Process -Name UnifiedMedia -ErrorAction SilentlyContinue "
                "| ForEach-Object { $_.Id }) -join ','",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    pids = [item.strip() for item in (completed.stdout or "").split(",") if item.strip()]
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/PID", pid, "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if pids:
        time.sleep(2)
    return len(pids)


def verify_artifacts() -> list[str]:
    """核对关键产物；返回问题列表（空表示全通过）。"""
    problems: list[str] = []
    if not DIST.is_dir():
        return [f"输出目录不存在：{DIST}"]
    for relative, minimum in REQUIRED_ARTIFACTS:
        path = DIST / relative
        if not path.is_file():
            problems.append(f"缺少产物：{relative}")
            continue
        size = path.stat().st_size
        if size < minimum:
            problems.append(
                f"产物偏小：{relative} 只有 {size / 1_000_000:.1f} MB（应 ≥ {minimum / 1_000_000:.0f} MB）"
            )
    return problems


def smoke_test() -> list[str]:
    """真的跑一次 ``--version``，证明打出来的 exe 能启动。"""
    exe = DIST / "UnifiedMedia.exe"
    if not exe.is_file():
        return ["找不到 UnifiedMedia.exe，无法冒烟"]
    try:
        completed = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SMOKE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return [f"--version 超时（>{SMOKE_TIMEOUT_S}s）"]
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"--version 无法执行：{exc}"]
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0:
        return [f"--version 退出码 {completed.returncode}：{output.strip()[:200]}"]
    if "UnifiedMedia" not in output:
        return [f"--version 输出异常：{output.strip()[:200]}"]
    log(f"  冒烟通过：{output.strip().splitlines()[0] if output.strip() else '(无输出)'}")
    return []


def run_pyinstaller() -> tuple[bool, str]:
    """跑 PyInstaller；返回 (是否成功, 说明)。"""
    if not PYTHON.is_file():
        return False, f"找不到构建用 Python：{PYTHON}"
    if not SPEC.is_file():
        return False, f"找不到 spec：{SPEC}"
    log("  运行 PyInstaller（约 1–2 分钟）...")
    try:
        completed = subprocess.run(
            [
                str(PYTHON),
                "-m",
                "PyInstaller",
                str(SPEC),
                "--noconfirm",
                "--distpath",
                str(DIST_ROOT),
                "--workpath",
                str(WORKPATH),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
        )
    except subprocess.TimeoutExpired:
        return False, "PyInstaller 超时（>30 分钟）"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"PyInstaller 无法执行：{exc}"
    tail = ((completed.stdout or "") + (completed.stderr or "")).strip().splitlines()[-3:]
    if completed.returncode != 0:
        return False, f"PyInstaller 退出码 {completed.returncode}：{' / '.join(tail)}"
    return True, " / ".join(tail)


def restore_previous() -> bool:
    """把 _prev 改名回 UnifiedMedia；返回是否恢复成功。"""
    if DIST.exists():
        shutil.rmtree(DIST, ignore_errors=True)
    if not PREV.exists():
        return False
    try:
        PREV.rename(DIST)
        return True
    except OSError as exc:
        log(f"  [错误] 回滚失败：{exc}")
        return False


def build(*, keep_old: bool = False) -> int:
    log("=" * 68)
    log("构建 UnifiedMedia（改名切换：失败自动回滚）")
    log("=" * 68)

    killed = kill_running_app()
    log(f"1/6 关闭运行中的实例：{'已关闭 ' + str(killed) + ' 个' if killed else '无运行实例'}")

    if PREV.exists():
        log(f"2/6 清理上次的残留 {PREV.name}（{_dir_size_mb(PREV):.0f} MB）")
        shutil.rmtree(PREV, ignore_errors=True)
    else:
        log("2/6 无残留 _prev")

    if DIST.exists():
        try:
            DIST.rename(PREV)
            log(f"3/6 旧成品已改名为 _prev（{_dir_size_mb(PREV):.0f} MB，未复制数据）")
        except OSError as exc:
            log(f"3/6 [失败] 无法给旧成品改名：{exc}")
            log("       旧成品仍在原位，本次构建**未开始**，你的软件没有被动过。")
            return 1
    else:
        log("3/6 没有旧成品（首次构建）")

    ok, detail = run_pyinstaller()
    log(f"4/6 PyInstaller：{'成功' if ok else '失败'} — {detail}")
    problems: list[str] = []
    if ok:
        problems = verify_artifacts()
        if problems:
            log("5/6 产物核对：不通过")
            for item in problems:
                log(f"       - {item}")
        else:
            log("5/6 产物核对：5 个关键文件齐全")
            problems = smoke_test()
            if problems:
                log("5/6 冒烟：不通过")
                for item in problems:
                    log(f"       - {item}")
            else:
                log("5/6 冒烟：通过")
    else:
        log("5/6 跳过（构建已失败）")

    if ok and not problems:
        if keep_old and PREV.exists():
            log(f"6/6 成功。按 --keep-old 保留 _prev（{_dir_size_mb(PREV):.0f} MB）")
        else:
            if PREV.exists():
                shutil.rmtree(PREV, ignore_errors=True)
            log("6/6 成功。已删除 _prev，磁盘回到常态")
        _cleanup_inner_build_dir()
        log(f"    产物：{DIST}（{_dir_size_mb(DIST):.0f} MB）")
        return 0

    log("6/6 失败 → 回滚")
    if restore_previous():
        log(f"    已回滚到旧成品（{_dir_size_mb(DIST):.0f} MB）。你手上仍有能用的软件。")
        return 1
    log("    [严重] 回滚失败：既没有旧成品也没有新成品，请用 git checkout 后重新构建。")
    return 2


def _cleanup_inner_build_dir() -> None:
    """PyInstaller 有时会在输出目录里留一个 build/，删掉免得混淆。"""
    inner = DIST / "build"
    if inner.is_dir():
        shutil.rmtree(inner, ignore_errors=True)


def _dir_size_mb(path: Path) -> float:
    if not path.is_dir():
        return 0.0
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total / (1024 * 1024)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 exe（改名切换，失败自动回滚）")
    parser.add_argument(
        "--keep-old",
        action="store_true",
        help="构建成功后仍保留 _prev（默认删除，磁盘回到常态）",
    )
    args = parser.parse_args(argv)
    return build(keep_old=args.keep_old)


if __name__ == "__main__":
    raise SystemExit(main())
