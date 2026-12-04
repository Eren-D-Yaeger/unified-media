"""Verify python-mpv binds to the project-bundled libmpv.

python-mpv resolves libmpv via %PATH% at import time. Rather than mutating the
system PATH (forbidden by project policy), this script prepends the project's
own lib/mpv directory to the *current process* PATH before importing `mpv`.

Run with the project venv:
    .venv\\Scripts\\python.exe scripts\\verify_python_mpv.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MPV_DIR = REPO_ROOT / "lib" / "mpv"


def main() -> int:
    if not (MPV_DIR / "libmpv-2.dll").is_file():
        print(f"FAIL: libmpv-2.dll missing in {MPV_DIR}")
        return 1

    # Process-local only; the system PATH is never modified.
    os.environ["PATH"] = str(MPV_DIR) + os.pathsep + os.environ.get("PATH", "")
    print(f"process PATH prepended with: {MPV_DIR}")

    try:
        import mpv
    except OSError as exc:
        print(f"FAIL: import mpv raised OSError: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: import mpv raised {type(exc).__name__}: {exc}")
        return 1

    print(f"import mpv: OK ({mpv.__file__})")

    # vo/ao null => no window, no audio device: a headless but real instantiation.
    try:
        player = mpv.MPV(vo="null", ao="null", ytdl=False)
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: mpv.MPV() raised {type(exc).__name__}: {exc}")
        return 1

    print("mpv.MPV() instantiated: OK")
    try:
        print(f"  mpv.core version = {player.mpv_version}")
    except Exception as exc:  # noqa: BLE001
        print(f"  (version query failed: {type(exc).__name__}: {exc})")
        player.terminate()
        return 1

    try:
        player.terminate()
        print("player.terminate(): OK")
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: terminate raised {type(exc).__name__}: {exc}")
        return 1

    print(f"PASS: python-mpv bound to {MPV_DIR / 'libmpv-2.dll'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
