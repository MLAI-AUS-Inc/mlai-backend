"""Bounded, network-free inspection of the bytes destined for Socials uploads."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from struct import error as StructError, unpack
from typing import BinaryIO

from PIL import Image, ImageOps

from .socials import CalendarError

_MIB = 1024 * 1024
_IMAGES = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF",
           "image/webp": "WEBP", "image/bmp": "BMP"}
# https://docs.zernio.com/platforms/{platform}/media, single feed attachment.
_IMAGE_MB = {"twitter": 5, "facebook": 10, "linkedin": 8, "instagram": 8, "tiktok": 20}
_VIDEO_SECONDS = {"twitter": (0.5, None), "instagram": (3, 900), "facebook": (1, 14400),
                  "youtube": (1, 43200), "tiktok": (3, 600), "linkedin": (3, 600)}


@dataclass(frozen=True)
class InspectedMedia:
    """The normalized upload stream, rewound. Video uses the caller's original stream."""

    file: BinaryIO
    mime: str
    size: int
    width: int
    height: int
    duration: float | None
    conversion: str | None
    sha256: str


def detect_mime(file: BinaryIO) -> str:
    """Identify a candidate by signature only. Always validate it with inspect_media."""
    file.seek(0)
    try:
        head = file.read(16)
    finally:
        file.seek(0)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"BM"):
        return "image/bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        if head[8:12] == b"qt  ":
            return "video/quicktime"
        if head[8:12] in (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V "):
            return "video/mp4"
    raise CalendarError()


def _image(file, mime, platform):
    # Restrict Pillow to reviewed decoders. Check the pixel budget before loading
    # pixels. Don't silently pick frame one of an animation or forward metadata.
    formats = [_IMAGES[mime]]
    with Image.open(file, formats=formats) as source:
        if (max(source.size) > 8192 or source.width * source.height > 16_000_000
                or getattr(source, "is_animated", False)):
            raise CalendarError()
        source.verify()
    file.seek(0)
    with Image.open(file, formats=formats) as source:
        ImageOps.exif_transpose(source, in_place=True)
        source.load()
        width, height = source.size
        if ((platform == "instagram" and not 9 / 16 <= width / height <= 1.91)
                or (platform == "linkedin" and (width < 552 or height < 276))
                or (platform == "twitter" and min(width, height) < 4)):
            raise CalendarError()
        alpha = "A" in source.getbands() or "transparency" in source.info
        pixels = source.convert("RGBA" if alpha else "RGB")
        pixels.info.clear()
    if platform == "tiktok":
        pixels.thumbnail((1080, 1920), Image.Resampling.LANCZOS)
    max_size = _IMAGE_MB[platform] * _MIB
    description = f"{formats[0]} to "
    if mime != "image/jpeg" and platform != "tiktok":
        output = BytesIO()
        pixels.save(output, format="PNG", compress_level=6)
        if output.tell() <= max_size:
            return output, "image/png", pixels.size, description + "PNG, metadata removed"
    if alpha:
        opaque = Image.new("RGB", pixels.size, "white")
        opaque.paste(pixels, mask=pixels.getchannel("A"))
        pixels = opaque
    for quality in (95, 85, 75, 65):
        output = BytesIO()
        pixels.save(output, format="JPEG", quality=quality, subsampling=0)
        if output.tell() <= max_size:
            note = f"JPEG quality {quality}, metadata removed"
            if alpha:
                note += ", white background"
            if pixels.size != (width, height):
                note += f", resized from {width}×{height}"
            return output, "image/jpeg", pixels.size, description + note
    raise CalendarError()


# ISO BMFF / QuickTime. Inspect only a bounded number of small headers at fixed
# depths; never fetch references, invoke a decoder, or load mdat into memory.
def _read(file, bounds, offset, count):
    start, end = bounds
    if start + offset + count > end:
        raise CalendarError()
    file.seek(start + offset)
    data = file.read(count)
    if len(data) != count:
        raise CalendarError()
    return data


def _boxes(file, bounds, offset=0):
    start, end = bounds
    position = start + offset
    boxes = {}
    count = 0
    while position < end:
        length, kind = unpack(">I4s", _read(file, (position, end), 0, 8))
        header = 8
        if length == 1:
            length = int.from_bytes(_read(file, (position, end), 8, 8), "big")
            header = 16
        elif length == 0:
            length = end - position
        count += 1
        if count > 1024 or length < header or position + length > end:
            raise CalendarError()
        boxes.setdefault(kind, []).append((position + header, position + length))
        position += length
    return boxes


def _one(boxes, kind):
    if len(boxes.get(kind, [])) != 1:
        raise CalendarError()
    return boxes[kind][0]


def _duration(file, bounds):
    version = _read(file, bounds, 0, 1)[0]
    if version == 0:
        scale, ticks = unpack(">II", _read(file, bounds, 12, 8))
    elif version == 1:
        scale, ticks = unpack(">IQ", _read(file, bounds, 20, 12))
    else:
        raise CalendarError()
    if not scale or not ticks:
        raise CalendarError()
    return ticks / scale


def _check_samples(file, table, media):
    # Reject missing data and offsets outside the self-contained media payload.
    sizes = _one(table, b"stsz")
    fixed, count = unpack(">II", _read(file, sizes, 4, 8))
    if not count or (not fixed and sizes[1] - sizes[0] != 12 + 4 * count):
        raise CalendarError()
    first_size = fixed or int.from_bytes(_read(file, sizes, 12, 4), "big")
    width = 8 if b"co64" in table else 4
    chunks = _one(table, b"co64" if width == 8 else b"stco")
    quantity = int.from_bytes(_read(file, chunks, 4, 4), "big")
    if not quantity or chunks[1] - chunks[0] != 8 + width * quantity:
        raise CalendarError()
    offset = int.from_bytes(_read(file, chunks, 8, width), "big")
    if not first_size or not any(start <= offset and offset + first_size <= end for start, end in media):
        raise CalendarError()
    payload_size = sum(end - start for start, end in media)
    if count * (fixed or 1) > payload_size:
        raise CalendarError()
    return count, (offset, offset + first_size)


def _video(file, size, platform, organization):
    top = _boxes(file, (0, size))
    if b"moof" in top or len(top.get(b"mdat", [])) > 32:
        raise CalendarError()
    movie = _boxes(file, _one(top, b"moov"))
    duration = _duration(file, _one(movie, b"mvhd"))
    minimum, maximum = _VIDEO_SECONDS[platform]
    if platform == "linkedin" and organization:
        maximum = 1800
    if duration < minimum or (maximum and duration > maximum) or len(movie.get(b"trak", [])) > 16:
        raise CalendarError()
    dimensions = None
    for track in movie.get(b"trak", []):
        parts = _boxes(file, track)
        media = _boxes(file, _one(parts, b"mdia"))
        info = _boxes(file, _one(media, b"minf"))
        references = _one(_boxes(file, _one(info, b"dinf")), b"dref")
        # One self-contained 'url ' entry. No file paths or external locations.
        if references[1] - references[0] != 20 or _read(file, references, 4, 16) != (
                b"\x00\x00\x00\x01\x00\x00\x00\x0curl \x00\x00\x00\x01"):
            raise CalendarError()
        if _read(file, _one(media, b"hdlr"), 8, 4) != b"vide":
            continue
        if dimensions is not None:
            raise CalendarError()
        table = _boxes(file, _one(info, b"stbl"))
        count, first_sample = _check_samples(file, table, top.get(b"mdat", []))
        video_seconds = _duration(file, _one(media, b"mdhd"))
        if abs(video_seconds - duration) > 1:
            raise CalendarError()
        description = _one(table, b"stsd")
        codecs = _boxes(file, description, 8)
        if len(codecs) != 1 or _read(file, description, 4, 4) != b"\0\0\0\1":
            raise CalendarError()
        codec = next(iter(codecs))
        if codec not in (b"avc1", b"avc3") and not (
                platform in ("youtube", "tiktok", "linkedin") and codec in (b"hvc1", b"hev1")):
            raise CalendarError()
        sample = _one(codecs, codec)
        # AVC and HEVC carry a decoder configuration record and length-prefixed
        # NAL units. Require a real first packet in mdat, not just a codec label.
        avc = codec in (b"avc1", b"avc3")
        config = _one(_boxes(file, sample, 78), b"avcC" if avc else b"hvcC")
        record = _read(file, config, 0, 7 if avc else 23)
        prefix = (record[4 if avc else 21] & 3) + 1
        packet_size = int.from_bytes(_read(file, first_sample, 0, prefix), "big")
        if record[0] != 1 or not 0 < packet_size <= first_sample[1] - first_sample[0] - prefix:
            raise CalendarError()
        width, height = unpack(">HH", _read(file, sample, 24, 4))
        if not (0 < width <= 8192 and 0 < height <= 8192):
            raise CalendarError()
        small, large = sorted((width, height))
        fps = count / video_seconds
        if ((platform == "twitter" and (small < 32 or large > 1920 or small > 1200
                                        or large > 3 * small or fps > 60.1))
                or (platform == "linkedin" and (large < 256 or small < 144 or large > 4096
                                                or small > 2304 or large > 2.4 * small or not 9.9 <= fps <= 60.1))
                or (platform == "tiktok" and not 22.9 <= fps <= 60.1)):
            raise CalendarError()
        dimensions = width, height
    if not dimensions:
        raise CalendarError()
    return dimensions, duration


def inspect_media(file: BinaryIO, mime: str, platform: str, *, size: int, organization=False) -> InspectedMedia:
    """Check declared bytes, format and platform limits. Hash the exact upload bytes."""
    try:
        if (type(size) is not int or not 0 < size <= 500 * _MIB or platform not in _VIDEO_SECONDS
                or file.seek(0, 2) != size or detect_mime(file) != mime):
            raise CalendarError()
        duration = conversion = None
        if mime in _IMAGES:
            if platform not in _IMAGE_MB or size > 20 * _MIB:
                raise CalendarError()
            file, mime, (width, height), conversion = _image(file, mime, platform)
            size = file.tell()
        else:
            if platform == "instagram" and size > 300 * _MIB:
                raise CalendarError()
            (width, height), duration = _video(file, size, platform, organization)
        file.seek(0)
        digest = sha256()
        for chunk in iter(lambda: file.read(_MIB), b""):
            digest.update(chunk)
        file.seek(0)
        return InspectedMedia(file, mime, size, width, height, duration, conversion, digest.hexdigest())
    except (EOFError, OSError, ValueError, TypeError, OverflowError, SyntaxError, IndexError,
            KeyError, StructError, Image.DecompressionBombError):
        raise CalendarError() from None
