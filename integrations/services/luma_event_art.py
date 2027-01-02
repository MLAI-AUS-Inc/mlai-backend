"""Matched event artwork. Only the confirmed draft step may call prepare_art."""

import math
import re
from datetime import datetime
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import requests
from django.conf import settings
from PIL import Image, ImageDraw, ImageFont, ImageOps

_ASSETS = Path(__file__).resolve().parents[2] / "community_chat" / "wrapped_art"
_INK, _CREAM, _MINT = "#191619", "#fff7e1", "#00ffd7"
_UPLOAD_API = "https://public-api.luma.com/v1/images/create-upload-url"
_TIMEOUT = (2, 4)
_MAX_BYTES = 6 * 1024 * 1024


class ArtError(Exception):
    """Safe message for the event organiser. Never include a signed URL."""


def valid_image_url(url: str) -> bool:
    """Accept only bare public CDN assets safe to include inside Markdown."""
    return (
        isinstance(url, str) and len(url) <= 2048 and ".." not in url
        and bool(re.fullmatch(
            r"https://images\.lumacdn\.com/(?:[A-Za-z0-9_.=,-]+/)*[A-Za-z0-9_.-]+\.(?:png|jpe?g|webp|gif)",
            url, flags=re.ASCII | re.I,
        ))
    )


def _font(size):
    return ImageFont.truetype(str(_ASSETS / "Anton-Regular.ttf"), size)


def _title(name):
    """Fit the complete title, using a brand mark for unsupported scripts or overflow."""
    title = " ".join(name.upper().split())
    probe = _font(32)
    missing = bytes(probe.getmask("\uffff"))
    # Emoji decoration should not discard an otherwise legible title.
    missing_chars = {c for c in title if bytes(probe.getmask(c)) == missing}
    if missing_chars and not any(c.isalnum() for c in missing_chars):
        title = " ".join("".join(" " if c in missing_chars else c for c in title).split())
        missing_chars.clear()
    if title and not missing_chars:
        for size in range(172, 66, -6):
            font = _font(size)
            lines = [""]
            for word in title.split():
                candidate = (lines[-1] + " " + word).strip()
                if font.getlength(candidate) <= 1040:
                    lines[-1] = candidate
                elif font.getlength(word) <= 1040:
                    lines.append(word)
                else:
                    break
            else:
                if len(lines) * size * 1.21 <= 525:
                    return lines, font
    return ["MLAI EVENTS"], _font(169)


def _mascot(image, x, y, width):
    draw = ImageDraw.Draw(image)
    draw.ellipse((x + 12, y + 24, x + width + 12, y + width + 24), fill=_MINT)
    with Image.open(_ASSETS / "roo-guide.webp") as roo:
        roo.thumbnail((width, width), Image.Resampling.LANCZOS)
        image.paste(roo, (x, y), roo)


def _date(start):
    return f"{start:%a} {start.day} {start:%b %Y}".upper()


def _cover(name, start):
    cover = Image.new("RGB", (1200, 1200), _INK)
    pen = ImageDraw.Draw(cover)
    pen.rounded_rectangle((65, 61, 260, 148), radius=12, fill=_MINT)
    pen.text((163, 79), "MLAI", font=_font(57), fill=_INK, anchor="mt")
    pen.line((294, 104, 1134, 104), fill=_CREAM, width=4)
    lines, font = _title(name)
    step = round(font.size * 1.21)
    for i, line in enumerate(lines):
        pen.text((65, 459 + int((i - (len(lines) - 1) / 2) * step)),
                 line, font=font, fill=_CREAM, anchor="lm")
    pen.text((69, 832), _date(start), font=_font(72), fill=_MINT, anchor="lt")
    pen.text((69, 935), _time(start), font=_font(69), fill=_CREAM, anchor="lt")
    for offset in range(0, 560, 40):
        pen.line((72 + offset, 1141, 111 + offset, 1071), fill=_CREAM, width=9)
    _mascot(cover, 651, 704, 550)
    buf = BytesIO()
    cover.save(buf, format="JPEG", quality=94, subsampling=0)
    return buf.getvalue()


def _time(start):
    return f"{start:%I:%M %p %Z}".lstrip("0")


def _banner(start, original=None):
    background, accent = _INK, _MINT
    if original is not None:
        # Preserve the supplied artwork, including its lettering and aspect ratio.
        rgb = original.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        background = tuple(round(c * .36) for c in rgb)
        accent = tuple(148 + round(c * .40) for c in rgb)
    banner = Image.new("RGB", (1600, 400), background)
    if original is None:
        _mascot(banner, 1090, 18, 497)
    else:
        x, y = original.size
        banner.paste(original, (1400 - x // 2, 200 - y // 2))
    pen = ImageDraw.Draw(banner)
    pen.text((62, 45), _date(start), font=_font(130), fill=_CREAM, anchor="lt")
    pen.text((64, 237), _time(start), font=_font(89), fill=accent, anchor="lt")
    # A single fixed palette keeps letterforms and the cover free of GIF shimmer.
    still = banner.quantize(colors=250, method=Image.Quantize.FASTOCTREE)
    palette = still.getpalette()[:750]
    palette.extend(Image.new("RGB", (1, 1), accent).getpixel((0, 0)))
    still.putpalette(palette)
    frames = []
    for frame in range(12):
        layer = still.copy()
        pen = ImageDraw.Draw(layer)
        for i in range(18):
            phase = math.tau * (frame / 12 - i / 18)
            amplitude = round(10 + 39 * math.sin(math.pi * i / 17) * (.58 + .42 * math.cos(phase)))
            x = 721 + i * 17
            pen.rounded_rectangle((x, 287 - amplitude, x + 8, 287 + amplitude), radius=4, fill=250)
        frames.append(layer)
    buf = BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   loop=0, duration=110, optimize=False, disposal=1)
    return buf.getvalue()


def _read_art(session, url, *, banner=False):
    with session.get(url, stream=True, allow_redirects=False, timeout=_TIMEOUT) as response:
        if response.status_code != 200:
            raise ArtError("I couldn't fetch that Luma image. Check the original image link.")
        data = BytesIO()
        deadline = monotonic() + 6
        for chunk in response.iter_content(65536):
            if data.tell() + len(chunk) > _MAX_BYTES or monotonic() > deadline:
                raise ArtError("Use a smaller Luma image, up to 6 MB.")
            data.write(chunk)
    with Image.open(data, formats=("JPEG", "PNG", "GIF", "WEBP")) as image:
        if image.width * image.height > 12_000_000:
            raise ArtError("Use a Luma image up to 12 megapixels.")
        if banner:
            if image.size != (1600, 400) or image.format != "GIF" or not image.is_animated:
                raise ArtError("Use a 1600 × 400 animated GIF for the inline banner.")
            image.seek(1)
            image.load()
            return None
        if image.width != image.height:
            raise ArtError("Use a square Luma cover, such as 1200 × 1200.")
        image.thumbnail((400, 400), Image.Resampling.LANCZOS)
        thumbnail = ImageOps.exif_transpose(image).convert("RGBA")
        matte = Image.new("RGB", thumbnail.size, _INK)
        matte.paste(thumbnail, mask=thumbnail.getchannel("A"))
        return matte


def _valid_slot(upload, file):
    # Only the trusted Luma API can nominate a signed storage destination.
    if not (valid_image_url(file) and isinstance(upload, str)
            and re.fullmatch(r"https://[!-~]{1,8192}", upload) and "\\" not in upload):
        return False
    try:
        slot = urlsplit(upload)
    except ValueError:
        return False
    return bool(
        slot.query and not slot.fragment and slot.path.endswith(urlsplit(file).path)
        and re.fullmatch(
            r"(?:[a-z0-9-]+\.)*(?:lumacdn\.com|r2\.cloudflarestorage\.com|"
            r"s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com|storage\.googleapis\.com)", slot.netloc
        )
    )


def _upload(session, key, content_type, data):
    with session.post(_UPLOAD_API, headers={"x-luma-api-key": key}, json={"content_type": content_type},
                      allow_redirects=False, timeout=_TIMEOUT) as result:
        receipt = result.json() if result.status_code == 200 else None
    if not isinstance(receipt, dict) or not _valid_slot(receipt.get("upload_url"), receipt.get("file_url")):
        raise ArtError("Luma couldn't provide a safe image upload.")
    with session.put(receipt["upload_url"], data=data, headers={"Content-Type": content_type},
                     allow_redirects=False, timeout=_TIMEOUT) as response:
        if response.status_code not in (200, 201, 204):
            raise ArtError("Luma couldn't save the event artwork.")
    return receipt["file_url"]


def prepare_art(*, name: str, start: datetime, cover_url: str = "", banner_url: str = "") -> tuple[str, str]:
    """Prepare missing assets after calendar verification and explicit confirmation."""
    if any(url != "" and not valid_image_url(url) for url in (cover_url, banner_url)):
        raise ArtError("Supply original Luma image links or omit them to generate artwork.")
    if banner_url and not cover_url:
        raise ArtError("Supply the matching cover with your event banner.")
    key = (getattr(settings, "LUMA_AUSTRALIAN_AI_API_KEY", "") or "").strip()
    if not key:
        raise ArtError("Check the Australian AI calendar connection.")
    try:
        with requests.Session() as session:
            session.trust_env = False
            original = _read_art(session, cover_url) if cover_url else None
            if banner_url:
                _read_art(session, banner_url, banner=True)
            if not cover_url:
                cover_url = _upload(session, key, "image/jpeg", _cover(name, start))
            if not banner_url:
                banner_url = _upload(session, key, "image/gif", _banner(start, original))
            return cover_url, banner_url
    except (requests.RequestException, OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        raise ArtError("I couldn't process the event artwork. Check the calendar and any image links.") from None
