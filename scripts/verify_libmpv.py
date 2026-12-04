"""Verify the bundled libmpv DLL can be loaded by ctypes and reports its client API version.

Run with the project venv:
    .venv\\Scripts\\python.exe scripts\\verify_libmpv.py

Exits 0 on success, 1 on failure. Prints a single PASS/FAIL verdict line.
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DLL_PATH = REPO_ROOT / "lib" / "mpv" / "libmpv-2.dll"


def decode_version(raw: int) -> tuple[int, int]:
    """mpv_client_api_version returns MPV_MAKE_VERSION(major, minor) = (major << 16) | minor."""
    return (raw >> 16) & 0xFFFF, raw & 0xFFFF


def main() -> int:
    print(f"dll_path={DLL_PATH}")
    if not DLL_PATH.is_file():
        print(f"FAIL: DLL not found at {DLL_PATH}")
        return 1

    print(f"dll_size_bytes={DLL_PATH.stat().st_size}")

    try:
        # winmode=0 avoids ctypes' default restricted search path so that the
        # DLL's own neighbours are resolvable on Windows.
        lib = ctypes.WinDLL(str(DLL_PATH))
    except OSError as exc:
        print(f"FAIL: ctypes.WinDLL raised {type(exc).__name__}: {exc}")
        return 1

    print("WinDLL load: OK")

    try:
        lib.mpv_client_api_version.restype = ctypes.c_ulong
        lib.mpv_client_api_version.argtypes = []
        raw = lib.mpv_client_api_version()
    except AttributeError as exc:
        print(f"FAIL: mpv_client_api_version missing: {exc}")
        return 1

    major, minor = decode_version(raw)
    print(f"mpv_client_api_version raw=0x{raw:08X} -> {major}.{minor}")

    # A second, independent client-API symbol confirms the export table is intact.
    try:
        lib.mpv_create.restype = ctypes.c_void_p
        lib.mpv_create.argtypes = []
        handle = lib.mpv_create()
    except AttributeError as exc:
        print(f"FAIL: mpv_create missing: {exc}")
        return 1

    if not handle:
        print("FAIL: mpv_create returned NULL")
        return 1

    print(f"mpv_create handle=0x{handle:X}: OK")
    lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
    lib.mpv_terminate_destroy(handle)
    print("mpv_terminate_destroy: OK")

    print(f"PASS: libmpv client API {major}.{minor} loaded from {DLL_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
