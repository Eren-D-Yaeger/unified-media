"""Import-check every third-party package the project depends on.

Reports the importable version AND the installed distribution version, so the
environment documented in docs/ENVIRONMENT.md can be trusted against pyproject /
requirements files rather than module attribute conventions (which differ
between projects: yt-dlp and mutagen do not expose a plain `__version__` string).

`mpv` is deliberately excluded here: python-mpv needs the bundled DLL directory
prepended to the process PATH before import. See scripts/verify_python_mpv.py.

Run with the project venv:
    .venv\\Scripts\\python.exe scripts\\verify_python_deps.py
"""

from __future__ import annotations

import importlib
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

# (import name, distribution name)
PACKAGES: list[tuple[str, str]] = [
    ("PySide6", "PySide6"),
    ("shiboken6", "shiboken6"),
    ("yt_dlp", "yt-dlp"),
    ("PyInstaller", "pyinstaller"),
    ("pytest", "pytest"),
    ("pytestqt", "pytest-qt"),
    ("requests", "requests"),
    ("bs4", "beautifulsoup4"),
    ("PIL", "pillow"),
    ("send2trash", "Send2Trash"),
    ("mutagen", "mutagen"),
]


def imported_version(mod_name: str) -> str:
    """Best-effort version from the imported module itself (may be n/a)."""
    mod = importlib.import_module(mod_name)
    v = getattr(mod, "__version__", None)
    if isinstance(v, str):
        return v
    if isinstance(v, tuple):
        return ".".join(str(p) for p in v)
    # Some packages only expose version through a submodule attribute.
    for attr in ("version", "VERSION"):
        sub = getattr(mod, attr, None)
        sv = getattr(sub, "__version__", sub) if sub is not None else None
        if isinstance(sv, str):
            return sv
        if isinstance(sv, tuple):
            return ".".join(str(p) for p in sv)
    return "n/a"


def main() -> int:
    print(f"python   {sys.version.split()[0]}")
    print(f"exe      {sys.executable}")
    print(f"venv     {Path(sys.executable).parent.parent}")
    print("-" * 78)
    print(f"{'PACKAGE':<18}{'DIST VERSION':<18}{'MODULE __version__':<20}STATUS")
    print("-" * 78)

    failed: list[str] = []
    for mod_name, dist_name in PACKAGES:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:  # noqa: BLE001
            print(f"{dist_name:<18}{'-':<18}{'-':<20}FAIL {type(exc).__name__}: {exc}")
            failed.append(dist_name)
            continue
        try:
            dist_ver = version(dist_name)
        except PackageNotFoundError:
            dist_ver = "n/a"
        try:
            mod_ver = imported_version(mod_name)
        except Exception:  # noqa: BLE001
            mod_ver = "n/a"
        print(f"{dist_name:<18}{dist_ver:<18}{mod_ver:<20}OK")

    print("-" * 78)
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print(f"PASS: {len(PACKAGES)} packages importable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
