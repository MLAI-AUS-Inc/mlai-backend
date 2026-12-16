"""Bounded processing for catalogue photos. Only store sanitised WebP sizes."""
import base64
from io import BytesIO
import warnings

from PIL import Image, ImageOps

MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000


def _encode(image, edge):
    resized = image.copy()
    resized.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    resized.info.clear()
    data = BytesIO()
    resized.save(data, format="WEBP", quality=82, method=4)
    return base64.b64encode(data.getvalue()).decode("ascii")


def derivatives(upload):
    """Read the actual file format, honour orientation and remove EXIF data."""
    if not 0 < upload.size <= MAX_BYTES:
        raise ValueError("Choose a photo up to 10 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(upload, formats=("PNG", "JPEG", "WEBP")) as image:
                if (image.width * image.height > MAX_PIXELS or max(image.size) > 16384
                        or getattr(image, "n_frames", 1) != 1):
                    raise ValueError("Choose a still photo up to 40 megapixels.")
                image.draft("RGB", (1600, 1600))
                photo = ImageOps.exif_transpose(image).convert("RGBA")
                photo.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                return {"thumbnail": _encode(photo, 400), "detail": _encode(photo, 1600)}
    except (Image.DecompressionBombError, Image.DecompressionBombWarning,
            OSError, SyntaxError, EOFError, OverflowError) as exc:
        raise ValueError("Choose a valid JPEG, PNG or WebP photo.") from exc
