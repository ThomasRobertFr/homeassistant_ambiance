# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow>=10", "numpy>=1.26"]
# ///
"""Draw Ambiance's brand icon and logo (custom_components/ambiance/brand/).

    cd tools && uv run ambiance_icon.py            # writes the four PNGs
    uv run ambiance_icon.py --out /tmp/x            # somewhere else, to compare

Three lamps over a day, each on its own curve: the main one (pale, glowing) is on by
day only, an amber lamp is on morning to night, a rose lamp comes on in the evening.
Drawn at 3x and scaled down; the tile is climate_cruise_pid's navy with the same corners.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

S = 1536                       # drawing size; the outputs are 256 and 512
K = S / 512                    # coordinates below are on a 512 grid
BG = (31, 78, 121)
CREAM, AMBER, ROSE = (255, 236, 190), (255, 166, 64), (255, 96, 110)
BRAND = Path(__file__).resolve().parent.parent / "custom_components" / "ambiance" / "brand"


def ease(x: float) -> float:
    return (1 - math.cos(math.pi * max(0.0, min(1.0, x)))) / 2


# Each lamp's brightness (0..1) over the day (0..1).
def ceiling(x): return 0.05 + 0.90 * ease((x - .08) / .25) - 0.75 * ease((x - .62) / .18)
def bedside(x): return 0.30 + 0.40 * ease((x - .08) / .25) + 0.05 * ease((x - .62) / .18) - 0.6 * ease((x - .85) / .12)
def evening(x): return 0.05 + 0.40 * ease((x - .50) / .20) - 0.35 * ease((x - .85) / .12)


def curve(fn, n: int = 120) -> list[tuple[float, float]]:
    x0, x1, y0, y1 = 84, 428, 392, 120
    return [((x0 + (x1 - x0) * i / n) * K, (y0 + (y1 - y0) * fn(i / n)) * K) for i in range(n + 1)]


def line(d: ImageDraw.ImageDraw, pts, color, w: int) -> None:
    d.line(pts, fill=color, width=w, joint="curve")
    for x, y in (pts[0], pts[-1]):  # round caps
        d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=color)


def glow(im: Image.Image, cx: float, cy: float, r: float, color, a: int) -> None:
    n = round(2 * r)
    yy, xx = np.mgrid[0:n, 0:n]
    dist = np.hypot(xx - n / 2, yy - n / 2) / (n / 2)
    layer = Image.new("RGBA", (n, n), color + (0,))
    layer.putalpha(Image.fromarray((a * np.clip(1 - dist, 0, 1) ** 1.8).astype("uint8")))
    im.alpha_composite(layer, (round(cx - r), round(cy - r)))


def draw() -> Image.Image:
    im = Image.new("RGBA", (S, S), BG + (255,))
    d = ImageDraw.Draw(im)
    glow(im, 230 * K, 140 * K, 210 * K, CREAM, 150)          # daylight above the main lamp's peak
    for fn, c in ((evening, ROSE), (bedside, AMBER)):
        line(d, curve(fn), c + (255,), round(12 * K))
    main = curve(ceiling)
    halo = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    line(ImageDraw.Draw(halo), main, CREAM + (220,), round(40 * K))
    im.alpha_composite(halo.filter(ImageFilter.GaussianBlur(26 * K)))
    line(d, main, (255, 248, 225, 255), round(18 * K))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=round(110 * K), fill=255)
    im.putalpha(mask)
    return im


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=BRAND)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    im = draw()
    for name, size in (("icon.png", 256), ("icon@2x.png", 512), ("logo.png", 256), ("logo@2x.png", 512)):
        im.resize((size, size), Image.LANCZOS).save(out / name, optimize=True)
        print(out / name)


if __name__ == "__main__":
    main()
