"""Social preview for live Wrapped videos. No member photos, metrics or tracking."""

from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ART = Path(__file__).with_name("wrapped_art")
SIZE = (1200, 630)
INK = "#1a1a1a"
PAPER = "#fffaee"
MINT = "#00ffd7"


def _font(size):
    return ImageFont.truetype(str(ART / "Anton-Regular.ttf"), size)


def _spark(draw, x, y, r, colour):
    points = [(x, y-r), (x+r//4, y-r//4), (x+r, y), (x+r//4, y+r//4),
              (x, y+r), (x-r//4, y+r//4), (x-r, y), (x-r//4, y-r//4)]
    draw.polygon(points, fill=colour, outline=INK, width=4)


@lru_cache(maxsize=1)
def _artwork():
    """Cache only the generic design. Never cache a member's name or card."""
    canvas = Image.new("RGB", SIZE, "#fefc22")
    draw = ImageDraw.Draw(canvas)
    draw.ellipse((665, 55, 1400, 790), fill=MINT, outline=INK, width=6)
    for y in range(5, 135, 13):
        for x in range(1070, 1200, 13):
            if x - y > 1070:
                draw.ellipse((x, y, x+4, y+4), fill=INK)
    with Image.open(ART / "roo-guide.webp") as roo:
        roo.thumbnail((645, 645), Image.Resampling.LANCZOS)
        canvas.paste(roo, (653, 36), roo)
    draw.text((68, 201), "MLAI", fill=INK, font=_font(178), anchor="lt")
    draw.text((65, 376), "WRAPPED", fill=INK, font=_font(156), anchor="lt")
    _spark(draw, 687, 162, 52, "#ff665c")
    _spark(draw, 607, 101, 25, PAPER)
    _spark(draw, 1154, 287, 32, PAPER)
    return canvas


def _label(first):
    # Keep the HTML title in the member's own script. If the display font
    # cannot represent it or it won't fit, use the generic play label in art.
    if not first or len(first) > 20:
        return "PLAY MY YEAR"
    font = _font(80)
    missing = bytes(font.getmask("\uffff"))
    if any((not c.isalpha() and c not in "-'’") or bytes(font.getmask(c)) == missing
           for c in first.upper()):
        return "PLAY MY YEAR"
    label = f"{first.upper()}’S"
    return label if font.getlength(label) <= 493 else "PLAY MY YEAR"


def render(first, year):
    """Render a fresh 1200 × 630 JPEG for a currently enabled public link."""
    canvas = _artwork().copy()
    draw = ImageDraw.Draw(canvas)
    label, font = _label(first), _font(80)
    right = int(font.getlength(label)) + 116
    draw.rectangle((75, 66, right+8, 177), fill=INK)
    draw.rectangle((67, 58, right, 169), fill=PAPER, outline=INK, width=5)
    draw.text((91, 78), label, font=font, fill=INK, anchor="lt")
    stamp = Image.new("RGBA", (217, 112))
    pen = ImageDraw.Draw(stamp)
    pen.rectangle((7, 7, 216, 111), fill=INK)
    pen.rectangle((0, 0, 209, 104), fill=MINT, outline=INK, width=5)
    pen.text((105, 16), str(year), fill=INK, font=_font(80), anchor="mt")
    skew = stamp.rotate(6, expand=True, resample=Image.Resampling.BICUBIC)
    canvas.paste(skew, (419, 211), skew)
    output = BytesIO()
    canvas.save(output, format="JPEG", quality=90, subsampling=0)
    return output.getvalue()
