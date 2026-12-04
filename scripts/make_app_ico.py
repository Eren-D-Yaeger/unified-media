"""生成 ``app/resources/icons/app.ico`` 的多尺寸图标（可重复生成，不需要外部工具）。

为什么需要这个脚本：Windows 任务栏 / 标题栏 / 资源管理器会按不同 DPI 向图标要
16/24/32/48/64/128/256 等尺寸。原来仓库里的 app.ico **只有一帧 256×256**
（270,376 B），尺寸不合适时只能靠系统缩放，小尺寸下会糊；深色任务栏（#202020）
下圆角深色块与底色几乎贴在一起（Rec.709 Δlum ≈ 2.2），轮廓看不出来。

做法：
1. 以现有 256 帧为源，用 LANCZOS 生成 16/24/32/48/64/128/256；
   16/24 走两级缩放（256→64/96→目标）以减轻锯齿。
2. 只给 16/24 加 1px 浅色（#E8EAED）外描边——深色背景下靠这圈描边认轮廓。
   32 及以上保持原设计，不改动 256 源帧。
3. 写成 ICO：全部帧用 32bpp DIB（与原文件编码一致，兼容性最好）。

用法::

    python scripts/make_app_ico.py            # 覆盖 app/resources/icons/app.ico
    python scripts/make_app_ico.py --check    # 只校验当前文件帧数，不写
"""

from __future__ import annotations

import argparse
import struct
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
ICO_PATH = ROOT / "app" / "resources" / "icons" / "app.ico"

SIZES = (16, 24, 32, 48, 64, 128, 256)

#: 需要加浅色外描边的尺寸（其余尺寸保持原设计）
OUTLINE_SIZES = (16, 24)
OUTLINE_COLOR = (232, 234, 237, 255)  # #E8EAED

#: 深色底（用户实际遇到的任务栏底色）
DARK_BG = (0x20, 0x20, 0x20)
#: 浅色底（本机当前任务栏底色）
LIGHT_BG = (0xEE, 0xEE, 0xEE)


def _srgb_luma(rgb: tuple[int, int, int]) -> float:
    """Rec.709 亮度（直接在 gamma 编码值上算，0–255 标度）。"""
    r, g, b = rgb[:3]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _linear(channel: int) -> float:
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _wcag_luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_linear(v) for v in rgb[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """WCAG 对比度（1:1 – 21:1）。"""
    la, lb = _wcag_luminance(a), _wcag_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def delta_luma(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """Rec.709 亮度差（0–255 标度）。与缺陷报告里的「Δlum 2.2」同一口径。"""
    return abs(_srgb_luma(a) - _srgb_luma(b))


def downscale(src: Image.Image, size: int) -> Image.Image:
    """16/24 走两级缩放，其余直接一次缩放。"""
    if size <= 24:
        mid = 64 if size == 16 else 96
        step = src.resize((mid, mid), Image.LANCZOS)
        return step.resize((size, size), Image.LANCZOS)
    return src.resize((size, size), Image.LANCZOS)


def add_outline(img: Image.Image, color: tuple[int, int, int, int] = OUTLINE_COLOR) -> Image.Image:
    """沿不透明轮廓最外 1px 涂成浅色（不改变帧尺寸、不重排内部图形）。

    轮廓的判定必须和 :func:`edge_colors` 一致：alpha≥128 且 8 邻域里存在
    alpha<128 或超出图像边界。不能用 ``MinFilter`` 腐蚀——PIL 的秩滤波在图像
    边界是**复制边缘像素**，图标贴到帧边（16/24 就是这样）时那几行不会被判成
    轮廓，描边会断成「两边有、上下没有」。
    """
    alpha = img.getchannel("A").load()
    w, h = img.size
    out = img.copy()
    dst = out.load()
    for y in range(h):
        for x in range(w):
            if alpha[x, y] < 128:
                continue
            on_edge = False
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nx, ny = x + dx, y + dy
                    if not (0 <= nx < w and 0 <= ny < h) or alpha[nx, ny] < 128:
                        on_edge = True
                        break
                if on_edge:
                    break
            if on_edge:
                dst[x, y] = color
    return out


def edge_colors(img: Image.Image) -> list[tuple[int, int, int]]:
    """轮廓最外层（alpha≥128 且邻接透明）像素的颜色列表。"""
    alpha = img.getchannel("A").load()
    px = img.load()
    w, h = img.size
    result = []
    for y in range(h):
        for x in range(w):
            if alpha[x, y] < 128:
                continue
            border = False
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    if not (0 <= nx < w and 0 <= ny < h) or alpha[nx, ny] < 128:
                        border = True
                        break
                if border:
                    break
            if border:
                result.append(px[x, y][:3])
    return result


def dominant_color(img: Image.Image) -> tuple[int, int, int]:
    px = img.load()
    counts: dict[tuple[int, int, int], int] = {}
    for y in range(img.height):
        for x in range(img.width):
            r, g, b, a = px[x, y]
            if a > 200:
                counts[(r, g, b)] = counts.get((r, g, b), 0) + 1
    if not counts:
        return (0, 0, 0)
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _encode_dib(img: Image.Image) -> bytes:
    """32bpp BITMAPINFOHEADER + BGRA 行（自下而上）+ 全 0 AND 掩码。"""
    w, h = img.size
    rgba = img.convert("RGBA")
    px = rgba.load()
    rows = []
    for y in range(h - 1, -1, -1):
        row = bytearray()
        for x in range(w):
            r, g, b, a = px[x, y]
            row += bytes((b, g, r, a))
        rows.append(bytes(row))
    xor = b"".join(rows)
    and_row_bytes = ((w + 31) // 32) * 4
    and_mask = bytes(and_row_bytes * h)
    header = struct.pack(
        "<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, len(xor) + len(and_mask), 0, 0, 0, 0
    )
    return header + xor + and_mask


def write_ico(frames: list[Image.Image], path: Path) -> int:
    payloads = [_encode_dib(f) for f in frames]
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    for frame, payload in zip(frames, payloads):
        w, h = frame.size
        entries += struct.pack(
            "<BBBBHHII",
            w if w < 256 else 0,
            h if h < 256 else 0,
            0,
            0,
            1,
            32,
            len(payload),
            offset,
        )
        offset += len(payload)
    blob = bytes(header) + bytes(entries) + b"".join(payloads)
    path.write_bytes(blob)
    return len(blob)


def read_frames(path: Path) -> list[Image.Image]:
    im = Image.open(path)
    out = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        out.append(im.convert("RGBA"))
    return out


def qa_sheet(frames: dict[int, Image.Image], out_path: Path, scale: int = 8) -> None:
    """各尺寸在浅/深两种任务栏底色上放大后的对照图。"""
    pad = 12
    cell_w = 256 * 1 + pad * 2
    row_h = max(f.size[1] for f in frames.values()) * scale + pad * 2
    sheet = Image.new("RGB", (cell_w * len(frames), row_h * 2), (255, 255, 255))
    for idx, (size, frame) in enumerate(sorted(frames.items())):
        big = frame.resize((size * scale, size * scale), Image.NEAREST)
        for row, bg in enumerate((LIGHT_BG, DARK_BG)):
            cell = Image.new("RGB", (cell_w, row_h), bg)
            cell.paste(big, ((cell_w - big.width) // 2, (row_h - big.height) // 2), big)
            sheet.paste(cell, (idx * cell_w, row * row_h))
    sheet.save(out_path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只报告当前 app.ico 的帧，不写文件")
    ap.add_argument(
        "--preview",
        default=None,
        help="把各尺寸在浅/深两种任务栏底色上的 8 倍对照图写到这个路径（可选，默认不生成）",
    )
    args = ap.parse_args()

    if args.check:
        frames = read_frames(ICO_PATH)
        print(f"{ICO_PATH} : {len(frames)} 帧, {ICO_PATH.stat().st_size} B")
        for f in frames:
            print(f"  {f.size[0]}x{f.size[1]}")
        return 0

    src_frames = read_frames(ICO_PATH)
    src = max(src_frames, key=lambda f: f.size[0])
    print(f"source frame: {src.size[0]}x{src.size[1]} (of {len(src_frames)} frame(s))")

    built: dict[int, Image.Image] = {}
    for size in SIZES:
        frame = downscale(src, size)
        if size in OUTLINE_SIZES:
            before = edge_colors(frame)
            frame = add_outline(frame)
            after = edge_colors(frame)
            avg_before = tuple(round(sum(c[i] for c in before) / len(before)) for i in range(3))
            avg_after = tuple(round(sum(c[i] for c in after) / len(after)) for i in range(3))
            body = dominant_color(frame)
            print(
                f"  {size}x{size}: body=#{body[0]:02X}{body[1]:02X}{body[2]:02X} "
                f"Δlum(body vs #202020)={delta_luma(body, DARK_BG):.1f} "
                f"contrast={contrast_ratio(body, DARK_BG):.2f}:1"
            )
            print(
                f"           edge before=#{avg_before[0]:02X}{avg_before[1]:02X}{avg_before[2]:02X} "
                f"Δlum={delta_luma(avg_before, DARK_BG):.1f} "
                f"contrast={contrast_ratio(avg_before, DARK_BG):.2f}:1"
            )
            print(
                f"           edge after =#{avg_after[0]:02X}{avg_after[1]:02X}{avg_after[2]:02X} "
                f"Δlum={delta_luma(avg_after, DARK_BG):.1f} "
                f"contrast={contrast_ratio(avg_after, DARK_BG):.2f}:1"
            )
        built[size] = frame

    total = write_ico([built[s] for s in SIZES], ICO_PATH)
    print(f"\nwrote {ICO_PATH} : {total} B, {len(SIZES)} frames: {', '.join(map(str, SIZES))}")

    qa = Path(args.preview) if args.preview else None
    if qa is not None:
        qa_sheet({s: built[s] for s in SIZES if s <= 64}, qa)
        print(f"preview sheet: {qa}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
