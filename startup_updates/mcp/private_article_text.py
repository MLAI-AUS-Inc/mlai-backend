"""Text-only representations of private drafts for the directory connector."""

from html import unescape
import re
from urllib.parse import unquote


# Match storage paths even when there is no query string. Inspect decoded
# copies only: exact field values and the founder's Markdown must stay intact.
_PRIVATE = re.compile(
    r"storage\.googleapis\.com|firebasestorage\.app|mlai_user\s*:|"
    r"[?&](?:key-pair-id|x-(?:amz|goog)-algorithm|googleaccessid|awsaccesskeyid|key)\s*=|"
    r"(?:[?&#;]|\b)(?:token|access_token|refresh_token|id_token|api[_-]?key|"
    r"x-(?:amz|goog)-(?:credential|signature|security-token)|signature|sig|sas)\s*=|"
    r"https?://[^\s/<>]+@|data:(?:image|video|audio)/",
    re.IGNORECASE,
)
_IMAGE = re.compile(r"!\[([^\[\]\r\n]*)\](?:\([^()\r\n]*\)|\[[^\[\]\r\n]*\])")
_MEDIA_TAG = re.compile(r"<(?:img|source|audio|video|picture)\b[^<>]*>", re.IGNORECASE)
_OMITTED = "[Private media omitted]"


def _sensitive(text):
    # Bound nested escaping. If the representation is still changing after
    # four rounds, withhold it rather than passing through an opaque value.
    for _ in range(4):
        if _PRIVATE.search(text):
            return True
        decoded = unescape(unquote(text)).replace("\\", "")
        if decoded == text:
            return False
        text = decoded
    return True


def shareable(text):
    """Only exact, unmodified text can participate in a revision-checked edit."""
    return (isinstance(text, str) and not _sensitive(text)
            and not _IMAGE.search(text) and not _MEDIA_TAG.search(text))


def article_text(markdown):
    """Keep prose, image descriptions and public citations without media access."""
    # Handle common inline forms first. A separate check covers reference
    # definitions, raw URLs, escaped destinations and unrecognised markup.
    text = _MEDIA_TAG.sub("", markdown)
    text = _IMAGE.sub(lambda match: match[1] or _OMITTED, text)
    if _sensitive(text):
        text = "\n".join(_OMITTED if _sensitive(line) else line for line in text.split("\n"))
        # A credential marker can straddle lines. Do not reassemble it.
        if _sensitive(text):
            return _OMITTED
    return text
