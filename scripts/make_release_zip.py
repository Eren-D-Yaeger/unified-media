r"""确定性打包发布 ZIP：固定时间戳 / 固定顺序 / 固定压缩参数。

为什么不用 Compress-Archive：它会把每个条目的**当前时间戳**写进 zip，
导致同一份 dist 连打三次得到三个不同 SHA256（实测 bytes 相同、hash 不同）。
用本脚本打出的 zip 可复现：同样输入三次 SHA256 完全一致。

用法（在仓库根执行）：
    .venv\Scripts\python.exe scripts\make_release_zip.py
"""
from __future__ import annotations

import hashlib
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST = REPO_ROOT / "dist" / "UnifiedMedia"

#: zip 内所有条目的固定时间戳（1980-01-01，zip 格式允许的最早值）
FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)

#: zip 内所有条目的顶层目录名。``dist\UnifiedMedia\`` 的内容必须装在
#: 这一层下面，否则解压时数千个文件会直接撒在用户选定的目录里；
#: README 写的一直是"解压后双击 ``UnifiedMedia\UnifiedMedia.exe``"。
ARCHIVE_ROOT = "UnifiedMedia"


def read_version() -> str:
    """从 ``app/__init__.py`` 读版本号（**唯一来源**）。

    以前把版本写死成默认参数 ``version="1.1.0"``，1.2.0 出包时仍叫
    ``…-1.1.0-win64.zip`` —— 包名与 ``--version`` 不一致，用户无法判断
    自己拿到的是哪一版。这里改成动态读取，杜绝漂移。
    """
    import re

    text = (REPO_ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*:\s*str\s*=\s*["\']([^"\']+)["\']', text)
    if not match:
        raise SystemExit("读不到 app/__init__.py 里的 __version__")
    return match.group(1)


def build(output: Path | None = None, *, version: str | None = None) -> Path:
    """把 ``dist/UnifiedMedia`` 打成确定性 zip，返回产物路径。"""
    if not DIST.is_dir():
        raise SystemExit(f"找不到打包目录：{DIST}（先跑 PyInstaller）")
    version = version or read_version()
    target = output or (REPO_ROOT / "dist" / f"UnifiedMedia-{version}-win64.zip")
    if target.exists():
        target.unlink()

    entries: list[tuple[str, Path, bool]] = []
    for path in DIST.rglob("*"):
        entries.append((path.relative_to(DIST).as_posix(), path, path.is_dir()))
    entries.sort(key=lambda item: item[0])

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel, path, is_dir in entries:
            name = f"{ARCHIVE_ROOT}/{rel}"
            if is_dir:
                info = zipfile.ZipInfo(name + "/", date_time=FIXED_DATE_TIME)
                info.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(info, b"")
            else:
                info = zipfile.ZipInfo(name, date_time=FIXED_DATE_TIME)
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(path, "rb") as fh:
                    zf.writestr(info, fh.read())
    return target


def main() -> int:
    target = build()
    data = target.read_bytes()
    digest = hashlib.sha256(data).hexdigest().upper()
    print(f"ZIP     {target}")
    print(f"BYTES   {len(data)}  ({len(data) / 1024 / 1024:.1f} MB)")
    print(f"SHA256  {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())