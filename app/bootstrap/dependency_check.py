"""运行期依赖自检 / 修复（可 import，纯 Python，零 Qt 依赖）。

对应上游 ``安装或修复组件.cmd``（只装 PySocks）的等价物，但更完整：**逐项核对
``requirements.txt`` 里的版本约束**，缺什么就打印一条可以原样粘贴的安装命令，
``--fix`` 时才真的装。

设计取舍：

- **只读版本元数据，不 import 第三方模块**：``import mpv`` 需要 libmpv DLL 就位
  （``app.bootstrap.libmpv_env`` 注入前会直接 ``OSError``），用它判断"依赖在不在"
  会把「DLL 没配」误报成「包装没装」。这里走 ``importlib.metadata.version()``，
  只有在拿不到版本时才退一步看模块是否可找（``find_spec``，同样不执行模块代码）。
- **版本约束的唯一来源是 ``requirements.txt``**：脚本里不写死版本号，改依赖清单
  只改那一处，自检跟着走。
- **不自动安装**：只在 ``--fix`` 时执行 pip，且先把命令打出来；默认只报告。
- 退出码：全齐 ``0``，有缺失/版本不符 ``1``（``--fix`` 之后按复查结果给码）。
- 不写死项目绝对路径：项目根由 :data:`PROJECT_ROOT` 推导（``__file__`` 上两级），
  ``scripts/check_dependencies.cmd`` 也只按自身位置找 ``.venv``。
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

__all__ = [
    "Dependency",
    "DependencyStatus",
    "DEPENDENCIES",
    "PROJECT_ROOT",
    "check_dependencies",
    "expected_specs",
    "install_arguments",
    "install_commands",
    "main",
    "read_requirement_specs",
    "render_report",
    "version_satisfies",
]

#: 项目根（``app/bootstrap/dependency_check.py`` 上两级）。**不写死绝对路径。**
PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]

#: 默认的依赖清单：(pip 包名, import 名, 用途)。
#: pip 包名与 import 名不同的有三个：beautifulsoup4→bs4、pillow→PIL、
#: Send2Trash→send2trash（大小写在 Windows 上无所谓，Linux 上有所谓）。
DEPENDENCIES: tuple[tuple[str, str, str], ...] = (
    ("PySide6", "PySide6", "界面"),
    ("mpv", "mpv", "播放内核（还需 libmpv-2.dll）"),
    ("yt-dlp", "yt_dlp", "视频 / 主页扫描下载引擎"),
    ("gallery-dl", "gallery_dl", "Instagram 主页 / 作品枚举"),
    ("PySocks", "socks", "yt-dlp 走 socks5:// 代理"),
    ("requests", "requests", "直链下载 / 接口请求"),
    ("beautifulsoup4", "bs4", "页面解析"),
    ("pillow", "PIL", "图片处理"),
    ("mutagen", "mutagen", "音频元数据"),
    ("Send2Trash", "send2trash", "删除到回收站"),
)

#: 匹配 requirements.txt 里的 ``名字 运算符 版本``，注释行天然不匹配。
_SPEC_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*(==|>=|<=|!=|~=|>|<)?\s*([^\s#;]+)?")


@dataclass(frozen=True)
class Dependency:
    """一项依赖：pip 名、import 名、用途、以及期望版本约束。"""

    dist: str
    module: str
    purpose: str = ""
    spec: str = ""

    @property
    def install_spec(self) -> str:
        """缺失时该装的 pip 参数（带版本约束，装完不会"装了个旧版仍然不符"）。"""
        return f"{self.dist}{self.spec}" if self.spec else self.dist

    def label(self) -> str:
        return f"{self.dist}{self.spec}"


@dataclass(frozen=True)
class DependencyStatus:
    """一项依赖的检查结果。"""

    dependency: Dependency
    installed: str = ""
    ok: bool = True
    reason: str = ""

    @property
    def missing(self) -> bool:
        return not self.installed


# ---------------------------------------------------------------------------
# 版本约束
# ---------------------------------------------------------------------------
def _version_key(text: str) -> tuple[int, ...] | None:
    """把 ``1.32.20`` / ``6.12.0`` 解析成可比较的整数元组；解析不了返回 None。"""
    parts = re.findall(r"\d+", str(text or ""))
    if not parts:
        return None
    return tuple(int(part) for part in parts)


def version_satisfies(installed: str, spec: str) -> bool:
    """``installed`` 是否满足 ``spec``（``==`` / ``>=`` / ``<=`` / ``>`` / ``<``）。

    解析不了**约束**的一律当作"满足"——自检的目的是提示缺失/明显不符，不是当包
    管理器；一条读不懂的约束不该让脚本报红。版本号本身按数字段比较，所以
    ``6.12.0rc1`` 与 ``6.12.0`` 不相等（会提示装正式版），``>=`` 这类下界不受影响。
    """
    text = str(spec or "").strip()
    if not text:
        return True
    match = re.match(r"^(==|>=|<=|!=|>|<)\s*([0-9][0-9A-Za-z.\-+]*)$", text)
    if match is None:
        return True
    operator, expected_text = match.groups()
    left = _version_key(installed)
    right = _version_key(expected_text)
    if left is None or right is None:
        return True
    width = max(len(left), len(right))
    left += (0,) * (width - len(left))
    right += (0,) * (width - len(right))
    if operator == "==":
        return left == right
    if operator == ">=":
        return left >= right
    if operator == "<=":
        return left <= right
    if operator == ">":
        return left > right
    if operator == "<":
        return left < right
    return left != right


def read_requirement_specs(path: Path | None = None) -> dict[str, str]:
    """读出 ``requirements.txt`` 里 ``包名 → 版本约束``（键大小写不敏感）。"""
    target = Path(path) if path is not None else PROJECT_ROOT / "requirements.txt"
    try:
        # utf-8-sig：Windows 记事本存 "UTF-8 with BOM" 时首行会带 BOM，
        # 用纯 utf-8 读会让**第一行**（往往是第一个依赖）匹配不上而被静默跳过。
        text = target.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    specs: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SPEC_RE.match(stripped)
        if match is None:
            continue
        name, operator, version = match.groups()
        if operator and version:
            specs[name.casefold()] = f"{operator}{version}"
        else:
            specs.setdefault(name.casefold(), "")
    return specs


def expected_specs(requirements: Path | None = None) -> list[Dependency]:
    """``DEPENDENCIES`` + requirements.txt 里的版本约束（清单外的包不检查）。"""
    specs = read_requirement_specs(requirements)
    return [
        Dependency(dist=dist, module=module, purpose=purpose, spec=specs.get(dist.casefold(), ""))
        for dist, module, purpose in DEPENDENCIES
    ]


# ---------------------------------------------------------------------------
# 检查
# ---------------------------------------------------------------------------
def default_probe(dist: str, module: str) -> str:
    """真实环境的探测：先查分发元数据版本，再退一步看模块是否可找。

    Returns:
        版本串（拿不到具体版本时返回 ``"?"``）；完全没装返回 ``""``。
    """
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:  # noqa: BLE001 - 元数据损坏不能把"没装"和"查不到"搞混
        pass
    try:
        found = importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        found = False
    return "?" if found else ""


def check_dependencies(
    *,
    probe: Callable[[str, str], str] | None = None,
    requirements: Path | None = None,
) -> list[DependencyStatus]:
    """逐项检查依赖；``probe`` 是注入点（测试用来造"全齐 / 缺一个"）。"""
    finder = probe or default_probe
    statuses: list[DependencyStatus] = []
    for dependency in expected_specs(requirements):
        try:
            installed = str(finder(dependency.dist, dependency.module) or "")
        except Exception:  # noqa: BLE001 - 探测异常等价于"查不到版本"
            installed = ""
        if not installed:
            statuses.append(
                DependencyStatus(dependency, installed="", ok=False, reason="未安装")
            )
            continue
        if installed == "?":
            statuses.append(
                DependencyStatus(
                    dependency, installed=installed, ok=True, reason="版本未知（元数据缺失，已忽略版本核对）"
                )
            )
            continue
        if version_satisfies(installed, dependency.spec):
            statuses.append(DependencyStatus(dependency, installed=installed, ok=True))
        else:
            statuses.append(
                DependencyStatus(
                    dependency,
                    installed=installed,
                    ok=False,
                    reason=f"版本不符：需要 {dependency.spec}，实际 {installed}",
                )
            )
    return statuses


def install_arguments(
    statuses: Iterable[DependencyStatus], *, python: str | None = None
) -> list[list[str]]:
    """给不满足的依赖生成 ``pip install`` 的参数表（可直接交给 ``subprocess``）。"""
    interpreter = python or str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe")
    arguments: list[list[str]] = []
    for status in statuses:
        if status.ok:
            continue
        arguments.append(
            [interpreter, "-m", "pip", "install", "--upgrade", status.dependency.install_spec]
        )
    return arguments


def install_commands(statuses: Iterable[DependencyStatus], *, python: str | None = None) -> list[str]:
    """给不满足的依赖生成安装命令（一条一条，可直接粘贴到 cmd 里）。"""
    return [" ".join(f'"{part}"' if " " in part else part for part in argv) for argv in install_arguments(statuses, python=python)]


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
def _display_width(text: str) -> int:
    """终端显示宽度：CJK / 全角字符算两列（否则中文表头会把列挤歪）。"""
    width = 0
    for char in str(text):
        code = ord(char)
        wide = (
            0x1100 <= code <= 0x115F
            or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7A3
            or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFF60
            or 0xFFE0 <= code <= 0xFFE6
        )
        width += 2 if wide else 1
    return width


def _pad(text: str, width: int) -> str:
    """按显示宽度左对齐补空格（超宽则原样返回，不截断信息）。"""
    return str(text) + " " * max(0, width - _display_width(text))


def render_report(
    statuses: Sequence[DependencyStatus],
    *,
    python: str | None = None,
    requirements: Path | None = None,
) -> str:
    """人读的中文报告（ASCII 对齐，不依赖终端字体）。"""
    interpreter = python or str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe")
    source = Path(requirements) if requirements is not None else PROJECT_ROOT / "requirements.txt"
    lines: list[str] = [
        "UnifiedMedia 依赖自检",
        f"  解释器：{interpreter}",
        f"  版本约束来源：{source}",
        "-" * 66,
        f"{_pad('依赖', 16)}{_pad('要求', 14)}{_pad('已装', 14)}结果",
        "-" * 66,
    ]
    for status in statuses:
        want = status.dependency.spec or "（未约束）"
        got = status.installed or "-"
        verdict = "OK" if status.ok else ("缺失" if status.missing else "版本不符")
        lines.append(
            f"{_pad(status.dependency.dist, 16)}{_pad(want, 14)}{_pad(got, 14)}{verdict}"
        )
    lines.append("-" * 66)

    problems = [status for status in statuses if not status.ok]
    if not problems:
        lines.append(f"全部 {len(statuses)} 项依赖已就绪。")
        return "\n".join(lines)

    lines.append(f"有 {len(problems)} 项依赖需要处理：")
    for status in problems:
        why = status.reason or "未安装"
        purpose = f"（用于 {status.dependency.purpose}）" if status.dependency.purpose else ""
        lines.append(f"  - {status.dependency.install_spec}{purpose}：{why}")
    lines.append("")
    lines.append("安装命令（逐条执行，或加 --fix 让本脚本代跑）：")
    lines.extend(f"  {command}" for command in install_commands(problems, python=interpreter))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="check_dependencies",
        description="检查 UnifiedMedia 的运行期依赖是否齐全且版本符合 requirements.txt",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="真的执行 pip 安装（默认只报告并给出命令）",
    )
    parser.add_argument("--root", default="", help="项目根目录（默认按本文件位置推导）")
    parser.add_argument("--python", default="", help="用于 pip 的解释器（默认项目 .venv）")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(
    argv: Sequence[str] | None = None,
    *,
    probe: Callable[[str, str], str] | None = None,
    requirements: Path | None = None,
    runner: Callable[[Sequence[str]], int] | None = None,
    out: Callable[[str], None] | None = None,
) -> int:
    """检查依赖并返回退出码：全齐 ``0``，有缺失/不符 ``1``。

    Args:
        probe: 注入点（测试用假探测，不碰真实环境）。
        requirements: 注入点（测试用临时 requirements.txt）。
        runner: 注入点（``--fix`` 时执行 pip 的方式，默认 ``subprocess.call``）。
        out: 注入点（默认 ``print``）。
    """
    args = _parse_args(argv)
    requirements_path = requirements
    if requirements_path is None:
        root = Path(args.root).expanduser().resolve() if args.root else PROJECT_ROOT
        requirements_path = root / "requirements.txt"
    python = args.python or str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe")
    emit = out or print

    statuses = check_dependencies(probe=probe, requirements=requirements_path)
    emit(render_report(statuses, python=python, requirements=requirements_path))
    problems = [status for status in statuses if not status.ok]
    if not problems:
        return 0

    if not args.fix:
        emit("")
        emit("提示：加 --fix 参数可由本脚本代为安装（默认只报告）。")
        return 1

    execute = runner or (lambda argv: subprocess.call(list(argv)))  # noqa: S603
    failures = 0
    for argv in install_arguments(problems, python=python):
        emit(f"执行：{' '.join(argv)}")
        try:
            code = int(execute(argv))
        except Exception as exc:  # noqa: BLE001 - 装失败要变成可读结论
            emit(f"  安装失败：{type(exc).__name__}: {exc}")
            failures += 1
            continue
        if code != 0:
            emit(f"  安装失败（pip 退出码 {code}）")
            failures += 1

    emit("")
    emit("复查（--fix 之后）")
    after = check_dependencies(probe=probe, requirements=requirements_path)
    emit(render_report(after, python=python, requirements=requirements_path))
    if failures or any(not status.ok for status in after):
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
