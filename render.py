#!/usr/bin/env python3
"""Render an IFM News graphic: template + photo in the rounded frame + Arabic headline."""
import sys
from pathlib import Path
from PIL import Image, ImageFont, ImageDraw, ImageOps, features

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "assets" / "template.png"
FONT_CANDIDATES = [
    HERE / "assets" / "font.ttf",            # IFM font (Abdo Master) if provided
    HERE / "assets" / "font.otf",
    Path("/usr/share/fonts/truetype/noto/NotoKufiArabic-Bold.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
FRAME = (84, 236, 997, 780)          # photo area in the template (x0, y0, x1, y1)
TEXT_BOX = (110, 830, 970, 1180)     # where the headline goes
MAX_FONT, MIN_FONT, MAX_LINES = 50, 34, 3


def font_path():
    for p in FONT_CANDIDATES:
        if p.exists():
            return str(p)
    raise SystemExit("No font found - put the IFM font in assets/font.ttf")


def frame_mask(tpl):
    """Alpha mask = the white rounded frame of the template (keeps anti-aliased edges)."""
    x0, y0, x1, y1 = FRAME
    region = tpl.crop(FRAME).convert("RGB")
    gray = region.convert("L")
    # white -> 255, blue background -> 0, smooth edges in between
    return gray.point(lambda v: 0 if v < 140 else min(255, int((v - 140) * 255 / 100)))


def wrap(draw, text, font, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if draw.textlength(test, font=font, direction="rtl") <= width or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render(photo_path, headline, out_path):
    tpl = Image.open(TEMPLATE).convert("RGBA")
    x0, y0, x1, y1 = FRAME
    fw, fh = x1 - x0, y1 - y0

    photo = ImageOps.exif_transpose(Image.open(photo_path)).convert("RGBA")
    photo = ImageOps.fit(photo, (fw, fh), Image.LANCZOS, centering=(0.5, 0.45))
    tpl.paste(photo, (x0, y0), frame_mask(tpl))

    draw = ImageDraw.Draw(tpl)
    tx0, ty0, tx1, ty1 = TEXT_BOX
    fp = font_path()
    rtl = {"direction": "rtl", "language": "ar"} if features.check("raqm") else {}
    size = MAX_FONT
    while True:
        font = ImageFont.truetype(fp, size)
        lines = wrap(draw, headline.strip(), font, tx1 - tx0)
        if len(lines) <= MAX_LINES or size <= MIN_FONT:
            break
        size -= 2
    line_h = int(size * 1.85)
    total = line_h * len(lines)
    y = ty0 + max(0, (min(total, ty1 - ty0) - total) // 2) + 20
    cx = (tx0 + tx1) // 2
    for ln in lines:
        draw.text((cx, y + line_h // 2), ln, font=font, fill="white", anchor="mm", **rtl)
        y += line_h
    tpl.convert("RGB").save(out_path, "JPEG", quality=92)
    return out_path


if __name__ == "__main__":
    render(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "out.jpg")
