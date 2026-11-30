"""Make kesa/static/kesa.ico (the Windows app icon) and kesa/static/kesa.png (the
window icon on Linux: GTK can't read the compressed images inside an .ico) from
kesa/static/icon.svg.

    python packaging/make_icon.py

The icon is the amber square with the Ink "K": one rect and one path made only
of absolute M / L / Q / Z commands, so it is drawn here with Pillow (no SVG
renderer needed). Drawn large and scaled down for each size, so the edges are
smooth. Run it again only if icon.svg changes; both files are committed.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SVG = ROOT / "kesa" / "static" / "icon.svg"
ICO = ROOT / "kesa" / "static" / "kesa.ico"
PNG = ROOT / "kesa" / "static" / "kesa.png"
PNG_SIZE = 256
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]
BIG = 1024           # drawing size before scaling down
VIEW = 128           # the SVG's viewBox is 0 0 128 128
NS = "{http://www.w3.org/2000/svg}"


def _polygon(d: str, dx: float, dy: float, scale: float, steps: int = 24):
    """Flatten an absolute M/L/Q/Z path into a list of (x, y) points."""
    tokens = re.findall(r"[MLQZ]|-?\d*\.?\d+(?:e-?\d+)?", d)
    pts, cur, cmd, i = [], (0.0, 0.0), None, 0

    def num():
        nonlocal i
        v = float(tokens[i])
        i += 1
        return v

    def at(x, y):
        return ((x + dx) * scale, (y + dy) * scale)

    while i < len(tokens):
        if tokens[i] in "MLQZ":
            cmd = tokens[i]
            i += 1
            if cmd == "Z":
                continue
        if cmd in ("M", "L"):
            cur = (num(), num())
            pts.append(at(*cur))
        elif cmd == "Q":
            cx, cy, x, y = num(), num(), num(), num()
            x0, y0 = cur
            for s in range(1, steps + 1):
                t = s / steps
                px = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x
                py = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y
                pts.append(at(px, py))
            cur = (x, y)
        else:
            raise ValueError(f"unsupported path command {cmd!r}")
    return pts


def render(size: int = BIG) -> Image.Image:
    root = ET.parse(SVG).getroot()
    paths = list(root.iter(f"{NS}path"))
    if len(paths) != 2:
        raise SystemExit(f"expected the square and the K in {SVG}, found {len(paths)} paths")
    square, glyph = paths
    scale = size / VIEW
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.polygon(_polygon(square.get("d"), 0, 0, scale), fill=square.get("fill"))
    m = re.match(r"translate\(([-\d.]+)[ ,]+([-\d.]+)\)", glyph.get("transform", ""))
    dx, dy = (float(m.group(1)), float(m.group(2))) if m else (0.0, 0.0)
    draw.polygon(_polygon(glyph.get("d"), dx, dy, scale), fill=glyph.get("fill"))
    return img


def main() -> int:
    big = render()
    big.save(ICO, format="ICO", sizes=[(s, s) for s in SIZES])
    print(f"wrote {ICO.relative_to(ROOT)} ({', '.join(map(str, SIZES))} px)")
    big.resize((PNG_SIZE, PNG_SIZE), Image.LANCZOS).save(PNG, format="PNG", optimize=True)
    print(f"wrote {PNG.relative_to(ROOT)} ({PNG_SIZE} px)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
