"""Build tak/fires-iconset.zip, the ATAK iconset ("Forewarned") the fire and cyclone markers use.

Run: python tools/make_fire_iconset.py   (needs Pillow; not needed by the add-on)

Shape by incident kind: flame (fire), flame on a rounded square (hazard
reduction or burn-off), warning triangle (non-fire job). Colour by alert level,
matching src/fire_feed.py. Cyclones group: the cyclone symbol coloured by
category with the number in the middle (L for a tropical low), solid for the
current position and hollow for forecast positions, matching
src/cyclone_tracks.py. Import the zip into ATAK once (Import > Local SD), or
let the TAK Server hand it out with the connection profile.
"""
import math
import io
import os
import sys
import zipfile

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from src.fire_feed import ACTIVE, CONTROLLED, ICONSET_GROUP, ICONSET_UID, LEVELS  # noqa: E402
from src.cyclone_tracks import CATEGORY_COLOURS, ICON_GROUP as CYCLONE_GROUP  # noqa: E402

SIZE = 64
SCALE = 4  # draw big, then downsample for smooth edges
OUTLINE = (25, 25, 25, 255)

FLAME = [(0.50, 0.02), (0.60, 0.16), (0.74, 0.32), (0.85, 0.50), (0.88, 0.68), (0.82, 0.84), (0.68, 0.95),
         (0.50, 0.99), (0.32, 0.95), (0.18, 0.84), (0.12, 0.68), (0.15, 0.50), (0.24, 0.36), (0.32, 0.46),
         (0.36, 0.30), (0.44, 0.16)]
TONGUE = [(0.52, 0.42), (0.62, 0.58), (0.66, 0.74), (0.60, 0.88), (0.50, 0.92), (0.40, 0.88), (0.35, 0.76),
          (0.38, 0.62), (0.44, 0.66), (0.47, 0.54)]


def smooth(points, steps=8):
    """Closed Catmull-Rom curve through points."""
    out, n = [], len(points)
    for i in range(n):
        p0, p1, p2, p3 = points[i - 1], points[i], points[(i + 1) % n], points[(i + 2) % n]
        for s in range(steps):
            t = s / steps
            t2, t3 = t * t, t * t * t
            out.append(tuple(0.5 * (2 * p1[k] + (-p0[k] + p2[k]) * t + (2 * p0[k] - 5 * p1[k] + 4 * p2[k] - p3[k]) * t2
                                    + (-p0[k] + 3 * p1[k] - 3 * p2[k] + p3[k]) * t3) for k in (0, 1)))
    return out


def place(points, box):
    x0, y0, x1, y1 = box
    return [(x0 + x * (x1 - x0), y0 + y * (y1 - y0)) for x, y in points]


def rgb(argb):
    return ((argb >> 16) & 255, (argb >> 8) & 255, argb & 255, 255)


def tongue_colour(colour):
    r, g, b, _ = colour
    return (min(255, r + 120), min(255, g + 120), min(255, b + 120), 255)


def draw_icon(kind, argb):
    big = SIZE * SCALE
    img = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    colour = rgb(argb)
    w = 3 * SCALE
    if kind == 'fire':
        box = (big * 0.08, big * 0.02, big * 0.92, big * 0.98)
        d.polygon(place(smooth(FLAME), box), fill=colour, outline=OUTLINE, width=w)
        d.polygon(place(smooth(TONGUE), box), fill=tongue_colour(colour))
    elif kind == 'hr':
        d.rounded_rectangle((w, w, big - w, big - w), radius=big * 0.18, fill=colour, outline=OUTLINE, width=w)
        box = (big * 0.24, big * 0.14, big * 0.76, big * 0.86)
        d.polygon(place(smooth(FLAME), box), fill=(255, 255, 255, 255), outline=OUTLINE, width=w // 2)
    else:
        tri = [(big * 0.5, big * 0.06), (big * 0.96, big * 0.92), (big * 0.04, big * 0.92)]
        d.polygon(tri, fill=colour, outline=OUTLINE, width=w)
        d.line(tri + [tri[0]], fill=OUTLINE, width=w, joint='curve')
        d.rounded_rectangle((big * 0.45, big * 0.32, big * 0.55, big * 0.66), radius=big * 0.04, fill=OUTLINE)
        d.ellipse((big * 0.445, big * 0.72, big * 0.555, big * 0.83), fill=OUTLINE)
    return img.resize((SIZE, SIZE), Image.LANCZOS)


def draw_cyclone(category, argb, forecast):
    big = SIZE * SCALE
    img = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    colour = rgb(argb)
    c = big / 2
    r = big * 0.165
    w = 3 * SCALE
    # Two tapered arms spiralling out clockwise (southern hemisphere), 180 degrees apart
    for start in (0, math.pi):
        spine = []
        for i in range(41):
            t = i / 40
            ang = start - t * 1.9
            rad = r * (1.0 + 1.35 * t)
            spine.append((c + rad * math.cos(ang), c - rad * math.sin(ang), big * 0.11 * (1 - 0.7 * t)))
        left, right = [], []
        for i, (x, y, half) in enumerate(spine):
            x2, y2, _ = spine[min(i + 1, len(spine) - 1)]
            x1, y1, _ = spine[max(i - 1, 0)]
            dx, dy = x2 - x1, y2 - y1
            n = math.hypot(dx, dy) or 1
            nx, ny = -dy / n, dx / n
            left.append((x + nx * half, y + ny * half))
            right.append((x - nx * half, y - ny * half))
        d.polygon(left + right[::-1], fill=colour, outline=OUTLINE, width=w * 2 // 3)
    fill = (255, 255, 255, 255) if forecast else colour
    d.ellipse((c - r * 1.4, c - r * 1.4, c + r * 1.4, c + r * 1.4), fill=OUTLINE)
    d.ellipse((c - r * 1.4 + w, c - r * 1.4 + w, c + r * 1.4 - w, c + r * 1.4 - w), fill=fill)
    text = str(category) if category > 0 else 'L'
    font = ImageFont.load_default(size=int(big * 0.27))
    box = d.textbbox((0, 0), text, font=font)
    d.text((c - (box[0] + box[2]) / 2, c - (box[1] + box[3]) / 2), text, font=font, fill=OUTLINE)
    return img.resize((SIZE, SIZE), Image.LANCZOS)


def build(path):
    levels = [v for v in LEVELS.values()] + [ACTIVE, CONTROLLED]
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('iconset.xml',
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                   '<iconset version="1" name="Forewarned" uid="%s" skip_resize="false"/>\n' % ICONSET_UID)
        for kind in ('fire', 'hr', 'other'):
            for key, argb in levels:
                buf = io.BytesIO()
                draw_icon(kind, argb).save(buf, 'PNG')
                z.writestr('%s/%s_%s.png' % (ICONSET_GROUP, kind, key), buf.getvalue())
        for cat, argb in sorted(CATEGORY_COLOURS.items()):
            for forecast in (False, True):
                buf = io.BytesIO()
                draw_cyclone(cat, argb, forecast).save(buf, 'PNG')
                z.writestr('%s/cyclone_%d_%s.png' % (CYCLONE_GROUP, cat, 'forecast' if forecast else 'current'),
                           buf.getvalue())
    return path


if __name__ == '__main__':
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tak', 'fires-iconset.zip')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    print(build(os.path.normpath(out)))
