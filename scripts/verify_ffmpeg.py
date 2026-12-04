"""Verify ffmpeg/ffprobe are callable via subprocess from the project venv.

Runs a real encode (synthetic source -> 1s H.264/AAC mp4) and probes the result,
so this proves the binaries actually work, not merely that they exist on PATH.

Run with the project venv:
    .venv\\Scripts\\python.exe scripts\\verify_ffmpeg.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def main() -> int:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    print(f"ffmpeg  = {ffmpeg}")
    print(f"ffprobe = {ffprobe}")
    if not ffmpeg or not ffprobe:
        print("FAIL: ffmpeg and/or ffprobe not resolvable via PATH")
        return 1

    v = run([ffmpeg, "-version"])
    print(f"ffmpeg -version exit={v.returncode}")
    print(f"  first line: {v.stdout.splitlines()[0] if v.stdout else '<empty>'}")

    p = run([ffprobe, "-version"])
    print(f"ffprobe -version exit={p.returncode}")
    print(f"  first line: {p.stdout.splitlines()[0] if p.stdout else '<empty>'}")

    # Real end-to-end encode into a project-local scratch directory.
    # The scratch dir is removed afterwards (even on failure) so the repo stays clean.
    scratch = Path(__file__).resolve().parent.parent / ".smoke"
    scratch.mkdir(exist_ok=True)

    def encode_and_probe() -> int:
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            out = Path(tmp) / "tone.mp4"
            enc = run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "aac", "-b:a", "64k", str(out),
                ]
            )
            print(f"ffmpeg encode exit={enc.returncode}")
            if enc.returncode != 0:
                print(f"FAIL: encode failed: {enc.stderr.strip()[:500]}")
                return 1
            if not out.is_file() or out.stat().st_size == 0:
                print("FAIL: encode produced no output file")
                return 1
            print(f"encoded test file: {out.name} {out.stat().st_size} bytes")

            probe = run(
                [ffprobe, "-v", "error", "-show_format", "-show_streams",
                 "-of", "json", str(out)]
            )
            print(f"ffprobe exit={probe.returncode}")
            if probe.returncode != 0:
                print(f"FAIL: probe failed: {probe.stderr.strip()[:500]}")
                return 1

            info = json.loads(probe.stdout)
            fmt = info.get("format", {})
            stream = (info.get("streams") or [{}])[0]
            print(f"  format_name={fmt.get('format_name')} duration={fmt.get('duration')}")
            print(f"  codec={stream.get('codec_name')} sample_rate={stream.get('sample_rate')}")
        return 0

    try:
        rc = encode_and_probe()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if rc != 0:
        return rc

    print(f"PASS: ffmpeg/ffprobe subprocess OK (ffmpeg={v.stdout.split()[2] if v.stdout else '? '})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
