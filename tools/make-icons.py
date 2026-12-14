#!/usr/bin/env python3
"""Draw the piTrunker app icons into ui/icons/ (needs Pillow).

    python tools/make-icons.py

icon-192.png / icon-512.png   rounded square, for the manifest ("any")
maskable-512.png              full-bleed square with the mark inside the safe zone
apple-touch-icon.png          180 px, full square (iOS rounds it itself)
"""
import os

from PIL import Image, ImageDraw

BG = "#161b22"
BLUE = "#4fb3ff"
GREEN = "#3ccf7a"
SS = 4    # supersampling for smooth edges

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ui", "icons")


def mark(d, size, scale, ox, oy):
    """Antenna mast with radio waves, drawn in a 96-unit box."""
    u = size / 96 * scale
    P = lambda x, y: (ox + x * u, oy + y * u)
    apex = (48, 30)
    # mast: an upside-down V with a cross bar
    w = max(1, round(7 * u))
    d.line([P(30, 78), P(*apex), P(66, 78)], fill=BLUE, width=w, joint="curve")
    d.line([P(37, 60), P(59, 60)], fill=BLUE, width=max(1, round(5 * u)))
    for x, y in (P(30, 78), P(*apex), P(66, 78)):
        r = w / 2
        d.ellipse([x - r, y - r, x + r, y + r], fill=BLUE)
    # waves either side of the tip
    cx, cy = P(*apex)
    for radius, width in ((15, 5), (27, 5)):
        r = radius * u
        box = [cx - r, cy - r, cx + r, cy + r]
        d.arc(box, 150, 210, fill=GREEN, width=max(1, round(width * u)))
        d.arc(box, -30, 30, fill=GREEN, width=max(1, round(width * u)))


def draw(px, rounded, scale):
    n = px * SS
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if rounded:
        d.rounded_rectangle([0, 0, n - 1, n - 1], radius=round(n * 0.21), fill=BG)
    else:
        d.rectangle([0, 0, n, n], fill=BG)
    off = n * (1 - scale) / 2
    mark(d, n, scale, off, off)
    return img.resize((px, px), Image.LANCZOS)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    draw(192, True, 1.0).save(os.path.join(OUT, "icon-192.png"), optimize=True)
    draw(512, True, 1.0).save(os.path.join(OUT, "icon-512.png"), optimize=True)
    draw(512, False, 0.72).save(os.path.join(OUT, "maskable-512.png"), optimize=True)   # safe zone = 80%
    draw(180, False, 0.86).convert("RGB").save(os.path.join(OUT, "apple-touch-icon.png"), optimize=True)
    print("wrote", os.path.normpath(OUT))
