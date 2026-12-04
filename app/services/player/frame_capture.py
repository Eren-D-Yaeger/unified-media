"""从 mpv 取一帧原始画面（打包版验证"真的出画"的硬证据）。

为什么需要多策略：窗口/硬件渲染路径下 `screenshot-to-file` 有时拿不到帧
（vo 尚未产出首帧、或 D3D 表面不可读）。策略顺序：

1. 等就绪：duration>0 且 position>1.0 且 video-params 有宽高（证明 vo 真拿到帧）
2. 策略 A：`mpv.command("screenshot-to-file", path, "video")`
3. 策略 B：`mpv.command("screenshot-raw", "video")` → 自己把 BGRA 写 PNG（Pillow）

每一步都记日志（attempt / rc / path / exists / bytes），失败时返回 ``FrameCaptureResult``
让调用方决定降级（README 撤图 + KNOWN_ISSUES 记录），绝不假装成功。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass
class FrameCaptureResult:
    ok: bool
    path: str = ""
    strategy: str = ""
    bytes: int = 0
    attempts: str = ""
    reason: str = ""


def wait_until_playing(get_state: Callable[[], dict[str, Any]], timeout: float = 15.0) -> dict[str, Any]:
    """轮询到"真的在播且有视频帧"。返回最后一次状态字典。"""
    deadline = time.time() + timeout
    state: dict[str, Any] = {}
    while time.time() < deadline:
        state = get_state()
        if state.get("duration", 0) > 0 and state.get("position", 0) > 1.0 and state.get("width"):
            return state
        time.sleep(0.1)
    return state


def _png_from_bgra(raw: bytes, width: int, height: int, target: Path) -> bool:
    """把 mpv `screenshot-raw` 返回的 BGRA 字节写成 PNG（用 Pillow）。"""
    try:
        from PIL import Image  # noqa: PLC0415

        image = Image.frombuffer("RGBA", (width, height), raw, "raw", "BGRA", 0, 1)
        image.convert("RGB").save(target, "PNG")
        return True
    except Exception:  # noqa: BLE001
        return False


def capture_frame(
    mpv_instance: Any,
    target: str | Path,
    *,
    logger: logging.Logger | None = None,
    timeout: float = 15.0,
) -> FrameCaptureResult:
    """按 A→B 策略取帧；全部失败返回 ok=False 并带原因。"""
    log = logger or logging.getLogger("unifiedmedia.frame")
    path = Path(target).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    attempts: list[str] = []

    # ---- 策略 A：mpv 自己写文件 ----
    try:
        mpv_instance.command("screenshot-to-file", str(path), "video")
        time.sleep(0.3)
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        attempts.append(f"A rc=ok exists={exists} bytes={size}")
        log.info("capture attempt=A path=%s exists=%s bytes=%s", path, exists, size)
        if exists and size > 1024:
            return FrameCaptureResult(True, str(path), "A", size, "; ".join(attempts))
    except Exception as exc:  # noqa: BLE001
        attempts.append(f"A error={type(exc).__name__}: {exc}")
        log.warning("capture attempt=A failed: %s", exc)

    # ---- 策略 B：screenshot-raw → 自己写 PNG ----
    try:
        raw = mpv_instance.command("screenshot-raw", "video")
        # python-mpv 返回 {'format': 'bgra', 'stride': n, 'w': w, 'h': h, 'data': bytes}
        width = int(raw.get("w") or raw.get("width") or 0)
        height = int(raw.get("h") or raw.get("height") or 0)
        data = raw.get("data") or b""
        wrote = bool(data) and width > 0 and height > 0 and _png_from_bgra(data, width, height, path)
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        attempts.append(f"B w={width} h={height} data={len(data)} wrote={wrote} bytes={size}")
        log.info("capture attempt=B path=%s w=%s h=%s data=%s wrote=%s bytes=%s",
                 path, width, height, len(data), wrote, size)
        if wrote and exists and size > 1024:
            return FrameCaptureResult(True, str(path), "B", size, "; ".join(attempts))
    except Exception as exc:  # noqa: BLE001
        attempts.append(f"B error={type(exc).__name__}: {exc}")
        log.warning("capture attempt=B failed: %s", exc)

    return FrameCaptureResult(
        False, str(path), "", 0, "; ".join(attempts),
        "A/B 两种取帧策略均失败（vo 未产出可读帧）",
    )
