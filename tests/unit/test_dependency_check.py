"""依赖自检脚本（``app/bootstrap/dependency_check.py``）单元测试。

难点只有一个：**不能真的去装/卸依赖**。所以探测一律注入假函数
（``probe=``），版本约束来自临时写的 requirements.txt，``--fix`` 的执行器也注入。

覆盖：全齐 0 · 缺一个 1 且给出正确安装命令 · 版本不符 1 · 版本比较 ·
``--fix`` 真的调用 pip 并在成功后返回 0 · requirements 解析 · 脚本里没有写死绝对路径。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.bootstrap.dependency_check import (
    DEPENDENCIES,
    PROJECT_ROOT,
    check_dependencies,
    expected_specs,
    install_arguments,
    main,
    read_requirement_specs,
    render_report,
    version_satisfies,
)

pytestmark = pytest.mark.unit

#: 一份"全部就绪"的版本表（覆盖 DEPENDENCIES 里的每一项）。
OK_VERSIONS: dict[str, str] = {
    "PySide6": "6.12.0",
    "mpv": "1.0.8",
    "yt-dlp": "2026.10.26",
    "gallery-dl": "1.32.20",
    "PySocks": "1.7.1",
    "requests": "2.34.2",
    "beautifulsoup4": "4.15.0",
    "pillow": "13.0.0",
    "mutagen": "1.48.1",
    "Send2Trash": "2.1.0",
}

REQUIREMENTS_TEXT = """\
# 测试用依赖清单（注释行必须被忽略）
PySide6==6.12.0
mpv==1.0.8
yt-dlp==2026.10.26
gallery-dl>=1.30
PySocks>=1.7.1
requests==2.34.2
beautifulsoup4==4.15.0
pillow==13.0.0
mutagen==1.48.1
Send2Trash==2.1.0
"""


@pytest.fixture()
def requirements(tmp_path: Path) -> Path:
    path = tmp_path / "requirements.txt"
    path.write_text(REQUIREMENTS_TEXT, encoding="utf-8")
    return path


def _probe(versions: dict[str, str]):
    def _inner(dist: str, module: str) -> str:  # noqa: ARG001 - 与真实探测同签名
        return versions.get(dist, "")

    return _inner


def _run(versions: dict[str, str], requirements: Path, argv: list[str] | None = None):
    lines: list[str] = []
    code = main(
        argv or [],
        probe=_probe(versions),
        requirements=requirements,
        out=lines.append,
    )
    return code, "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. 全齐 → 0
# ---------------------------------------------------------------------------
def test_all_present_exits_zero(requirements: Path) -> None:
    code, text = _run(dict(OK_VERSIONS), requirements)

    assert code == 0, text
    assert "全部 10 项依赖已就绪" in text
    assert "OK" in text


# ---------------------------------------------------------------------------
# 2. 缺一个 → 1 + 正确的安装命令
# ---------------------------------------------------------------------------
def test_missing_one_exits_one_with_install_command(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions.pop("PySocks")

    code, text = _run(versions, requirements)

    assert code == 1, text
    assert "有 1 项依赖需要处理" in text
    assert "PySocks>=1.7.1" in text and "未安装" in text
    # 明确、可粘贴的安装命令（解释器路径 + pip + 带版本约束的包名）
    assert "-m pip install --upgrade PySocks>=1.7.1" in text
    assert ".venv" in text and "python.exe" in text
    # 已经就绪的那几项不许出现在安装命令里
    assert "pip install --upgrade PySide6" not in text


def test_version_mismatch_is_reported(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions["PySide6"] = "6.1.0"

    code, text = _run(versions, requirements)

    assert code == 1, text
    assert "版本不符" in text
    assert "需要 ==6.12.0，实际 6.1.0" in text


def test_unknown_version_is_not_a_failure(requirements: Path) -> None:
    """元数据缺失（``"?"``）算"已装、版本未知"，不能误报成缺失。"""
    versions = dict(OK_VERSIONS)
    versions["mutagen"] = "?"

    statuses = check_dependencies(probe=_probe(versions), requirements=requirements)
    mutagen = next(item for item in statuses if item.dependency.dist == "mutagen")

    assert mutagen.ok is True
    assert "版本未知" in mutagen.reason


# ---------------------------------------------------------------------------
# 3. 版本比较
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("installed", "spec", "expected"),
    [
        ("6.12.0", "==6.12.0", True),
        ("6.12.1", "==6.12.0", False),
        ("1.32.20", ">=1.30", True),
        ("1.2.0", ">=1.30", False),
        ("1.30", ">=1.30", True),
        ("2.1.0", "<3", True),
        ("2026.10.26", "==2026.10.26", True),
        ("2026.09.26", "==2026.10.26", False),
        # 预发布号按数字段比较：6.12.0rc1 与 6.12.0 不等 → 报"版本不符"（提示装正式版）
        ("6.12.0rc1", "==6.12.0", False),
        # 约束本身解析不了：不当包管理器，直接放过
        ("1.0.0", "什么鬼", True),
        ("", ">=1.0", True),
    ],
)
def test_version_satisfies(installed: str, spec: str, expected: bool) -> None:
    assert version_satisfies(installed, spec) is expected


# ---------------------------------------------------------------------------
# 4. --fix：真的调用 pip，成功后返回 0
# ---------------------------------------------------------------------------
def test_fix_runs_pip_and_rechecks(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions.pop("gallery-dl")
    calls: list[list[str]] = []

    def _runner(argv):
        calls.append(list(argv))
        versions["gallery-dl"] = "1.32.20"  # 假装装好了
        return 0

    lines: list[str] = []
    code = main(
        ["--fix"],
        probe=_probe(versions),
        requirements=requirements,
        runner=_runner,
        out=lines.append,
    )
    text = "\n".join(lines)

    assert calls, "没有真的调用 pip"
    assert calls[0][1:] == ["-m", "pip", "install", "--upgrade", "gallery-dl>=1.30"]
    assert code == 0, text
    assert "复查（--fix 之后）" in text
    assert "全部 10 项依赖已就绪" in text


def test_fix_failure_keeps_exit_code_one(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions.pop("mutagen")

    lines: list[str] = []
    code = main(
        ["--fix"],
        probe=_probe(versions),
        requirements=requirements,
        runner=lambda argv: 1,  # pip 失败
        out=lines.append,
    )
    text = "\n".join(lines)

    assert code == 1, text
    assert "安装失败（pip 退出码 1）" in text


def test_without_fix_never_runs_pip(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions.pop("pillow")
    calls: list[list[str]] = []

    lines: list[str] = []
    code = main(
        [],
        probe=_probe(versions),
        requirements=requirements,
        runner=lambda argv: calls.append(list(argv)) or 0,
        out=lines.append,
    )

    assert code == 1
    assert calls == [], "没加 --fix 却执行了 pip"
    assert "加 --fix" in "\n".join(lines)


# ---------------------------------------------------------------------------
# 5. requirements 解析 / 清单 / 命令生成
# ---------------------------------------------------------------------------
def test_read_requirement_specs_parses_project_file() -> None:
    specs = read_requirement_specs(PROJECT_ROOT / "requirements.txt")

    assert specs["pyside6"] == "==6.12.0"
    assert specs["gallery-dl"] == ">=1.30"
    assert specs["pysocks"] == ">=1.7.1"
    # 注释行不许混进来
    assert all(not key.startswith("#") for key in specs)


def test_read_requirement_specs_handles_bom(tmp_path: Path) -> None:
    """记事本存 "UTF-8 with BOM" 时**首行**也要能读出来（实测踩过：整条被跳过）。"""
    path = tmp_path / "requirements_bom.txt"
    path.write_text("PySide6==6.12.0\n", encoding="utf-8-sig")

    specs = read_requirement_specs(path)

    assert specs["pyside6"] == "==6.12.0"


def test_expected_specs_merges_requirements(requirements: Path) -> None:
    deps = {item.dist: item.spec for item in expected_specs(requirements)}

    assert deps["PySide6"] == "==6.12.0"
    assert deps["gallery-dl"] == ">=1.30"
    # 清单里没有的包不检查
    assert set(deps) == {dist for dist, _, _ in DEPENDENCIES}


def test_install_arguments_target_project_venv(requirements: Path) -> None:
    versions = dict(OK_VERSIONS)
    versions.pop("requests")
    statuses = check_dependencies(probe=_probe(versions), requirements=requirements)

    arguments = install_arguments(statuses)

    assert len(arguments) == 1
    assert arguments[0][0].endswith(("python.exe", "python"))
    assert arguments[0][-1] == "requests==2.34.2"
    assert "Missing" not in render_report(statuses)


# ---------------------------------------------------------------------------
# 6. 脚本本身：不写死项目绝对路径
# ---------------------------------------------------------------------------
def test_script_derives_project_root_from_itself() -> None:
    script = PROJECT_ROOT / "scripts" / "check_dependencies.cmd"
    text = script.read_text(encoding="utf-8")

    assert "%~dp0" in text, "脚本没有按自身位置推导项目根"
    assert "D:\\" not in text and "D:/" not in text, "脚本里写死了绝对路径"
    assert "app.bootstrap.dependency_check" in text
    # ASCII-only：cmd 按 OEM 代码页解码非 BOM 脚本，中文会变乱码
    text.encode("ascii")
