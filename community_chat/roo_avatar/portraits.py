"""First-party Roo portraits. Only a saved, eligible outfit produces a profile URL.

The signed image identifies artwork alone. No account lookup, uploaded files,
remote fetches or member identifiers are involved when someone views it.
"""
import io
import json
import re
import zipfile
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.http import Http404, HttpResponse
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_safe
from PIL import Image

PREFIX = "https://api.mlai.au/api/v1/community-chat/roo-avatar/portrait/v1/"
PACK = Path(__file__).with_name("portraits-v1.zip")
# V1 slots are permanent. New items must use a new URL version and matching art.
ITEMS = {
    "fur": (None, "golden_sand", "blue_flier", "ironbark", "snow_gum", "midnight_wallaroo"),
    "hair": (None, "honey_tuft", "cocoa_curls", "peach_fringe", "lilac_bob", "mint_mohawk"),
    "glasses": (None, "classic_black", "honey_rounds", "rose_hearts", "ocean_visor", "lilac_stars"),
    "jacket": (None, "sage_bomber", "blue_denim", "berry_varsity", "sunflower_raincoat", "lilac_puffer"),
    "shoes": (None, "red_sneakers", "cream_high_tops", "bush_boots", "pink_roller_skates", "teal_runners"),
}


def _signature(key, secret):
    return salted_hmac("community-chat.roo-portrait.v1", key, secret=secret, algorithm="sha256").hexdigest()[:24]


def portrait_url(outfit):
    """Generate a shareable URL for the member's effective outfit."""
    key = "".join(str(ITEMS[slot].index(outfit[slot])) for slot in ITEMS)
    return f"{PREFIX}{key}-{_signature(key, settings.SECRET_KEY)}.webp"


def _layers(index, key):
    outfit = {slot: ITEMS[slot][int(n)] for slot, n in zip(ITEMS, key)}
    fur = outfit.pop("fur") or "outback_red"
    for look in index["ensembles"]:
        if look["outfit"] == outfit:
            return [look["sheets"][fur]]
    layers = [index["layers"]["base"][fur]]
    for slot, item in outfit.items():
        if item:
            variants = (index["headPairs"][outfit["hair"]] if slot == "glasses" and outfit["hair"]
                        else index["layers"][slot])
            layers.append(variants[item][fur])
    return layers


@lru_cache(maxsize=128)
def render(key, still):
    """Flatten approved idle sprites once per outfit, preserving cutout masks."""
    with zipfile.ZipFile(PACK) as archive:
        index = json.loads(archive.read("index.json"))
        layers = _layers(index, key)
        sheets = {}
        for layer in layers:
            for field in ("file", "mask"):
                if name := layer.get(field):
                    with Image.open(io.BytesIO(archive.read(name))) as image:
                        sheets[name] = image.convert("RGBA")
    frames = []
    poses = index["idle"][:1] if still else index["idle"]
    for i, pose in enumerate(poses):
        canvas = Image.new("RGBA", (192, 192))
        for layer in layers:
            w, h = layer["cell"]["width"], layer["cell"]["height"]
            rect = (0, i * h, w, (i + 1) * h)
            xy = (16 + layer["offset"]["x"], layer["offset"]["y"])
            if mask := layer.get("mask"):
                canvas.paste((0, 0, 0, 0), (*xy, xy[0] + w, xy[1] + h), sheets[mask].crop(rect).getchannel("A"))
            canvas.alpha_composite(sheets[layer["file"]].crop(rect), xy)
        # A small margin keeps the ears and feet inside circular preview crops.
        frame = Image.new("RGB", (208, 208), "#fff2cb")
        frame.paste(canvas, (8, 8), canvas)
        frames.append(frame.resize((144, 144), Image.Resampling.LANCZOS))
    result = io.BytesIO()
    frames[0].save(result, "WEBP", save_all=True, append_images=frames[1:], loop=0,
                   duration=[pose["durationMs"] for pose in poses], method=2, quality=88)
    return result.getvalue()


@require_safe
def portrait(request, artwork):
    """Return only signed, cacheable wardrobe art with an optional still pose."""
    match = re.fullmatch(r"([0-5]{5})-([a-f0-9]{24})(-still)?\.webp", artwork)
    if not match or not any(
        constant_time_compare(_signature(match[1], secret), match[2])
        for secret in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
    ):
        raise Http404
    return HttpResponse(render(match[1], bool(match[3])), content_type="image/webp",
                        headers={"Cache-Control": "public, max-age=31536000, immutable",
                                 "Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin"})
