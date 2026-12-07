"""Server-side link preview fetching with public-network and size boundaries."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from django.core.cache import cache


HTML_LIMIT_BYTES = 512 * 1024
IMAGE_LIMIT_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
REQUEST_TIMEOUT = (3, 5)
USER_AGENT = "MLAI Chat link preview/1.0"
FAILURE_CACHE_SECONDS = 60
# A failure that a retry cannot fix (not a page, too large, unsupported image
# type) is remembered longer, so mounted rows stop refetching a PDF or video.
DETERMINISTIC_FAILURE_CACHE_SECONDS = 30 * 60
SUCCESS_CACHE_SECONDS = 6 * 60 * 60
# Whole-fetch budgets across redirects and slow-drip bodies. A single page hop
# keeps its previous 3 s connect + 5 s read allowance.
PAGE_DEADLINE_SECONDS = 8
IMAGE_DEADLINE_SECONDS = 10
HEAD_END_MARKER = b"</head>"


class LinkPreviewError(ValueError):
    """A public-safe link preview validation or retrieval failure."""


class _LastingLinkPreviewError(LinkPreviewError):
    """A failure the same URL will repeat, so its miss is cached longer."""


def _failure_cache_seconds(error: LinkPreviewError) -> int:
    if isinstance(error, _LastingLinkPreviewError):
        return DETERMINISTIC_FAILURE_CACHE_SECONDS
    return FAILURE_CACHE_SECONDS


@dataclass(frozen=True)
class LinkPreview:
    href: str
    title: str
    description: str
    site_name: str
    image_url: str

    def as_payload(self) -> dict[str, str]:
        return {
            "href": self.href,
            "title": self.title,
            "description": self.description,
            "site_name": self.site_name,
            "image_url": self.image_url,
        }


def fetch_link_preview(raw_url: str) -> LinkPreview:
    normalized_url = _validated_public_url(raw_url)
    cache_key = "community-chat-link-preview:" + hashlib.sha256(
        normalized_url.encode("utf-8")
    ).hexdigest()
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        return LinkPreview(**cached)
    if cache.get(cache_key + ":failure"):
        raise LinkPreviewError("The link preview is temporarily unavailable.")
    try:
        preview = _fetch_link_preview_uncached(normalized_url)
    except LinkPreviewError as exc:
        # Store no exception, URL contents or provider response. A short shared
        # miss prevents every mounted row/device from repeating a slow fetch.
        cache.set(cache_key + ":failure", True, timeout=_failure_cache_seconds(exc))
        raise
    cache.set(cache_key, preview.as_payload(), timeout=SUCCESS_CACHE_SECONDS)
    return preview


# x.com serves a script shell with no Open Graph tags to unknown clients, so a
# post's name, text and picture come from X's public embed data instead.
X_POST_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/([0-9]{1,25})(?:/.*)?$")
X_POST_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com"}
X_EMBED_DATA_URL = "https://cdn.syndication.twimg.com/tweet-result?id={post_id}&lang=en&token=1"
X_EMBED_DATA_LIMIT_BYTES = 256 * 1024


def x_post_id(url: str) -> str:
    """Return the post id of an X/Twitter status link, or an empty string."""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if parsed.scheme not in {"http", "https"} or host not in X_POST_HOSTS:
        return ""
    match = X_POST_PATH_RE.match(parsed.path or "")
    return match.group(1) if match else ""


def _x_post_preview(normalized_url: str, post_id: str) -> LinkPreview | None:
    """Build an X post card from X's public embed data, or None to fall back."""
    try:
        _, _, body = _fetch_limited(
            X_EMBED_DATA_URL.format(post_id=post_id),
            accept="application/json",
            maximum_bytes=X_EMBED_DATA_LIMIT_BYTES,
        )
        data = json.loads(body.decode("utf-8"))
    except (LinkPreviewError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    name = str(user.get("name") or "").strip()
    handle = str(user.get("screen_name") or "").strip()
    text = str(data.get("text") or "").strip()
    if not (name or handle) and not text:
        return None
    image_url = ""
    for item in data.get("mediaDetails") or []:
        if isinstance(item, dict) and item.get("media_url_https"):
            image_url = str(item["media_url_https"])
            break
    if not image_url:
        video = data.get("video") if isinstance(data.get("video"), dict) else {}
        image_url = str(video.get("poster") or "")
    if image_url:
        try:
            image_url = _validated_public_url(image_url)
        except LinkPreviewError:
            image_url = ""
    # Drop the trailing t.co link X appends for attached media.
    text = re.sub(r"\s*https://t\.co/[A-Za-z0-9]+\s*$", "", text)
    if name and handle:
        title = f"{name} (@{handle}) on X"
    else:
        title = f"{name or '@' + handle} on X" if (name or handle) else "Post on X"
    return LinkPreview(
        href=normalized_url,
        title=_bounded_text(title, 220),
        description=_bounded_text(text, 360),
        site_name="X (formerly Twitter)",
        image_url=image_url,
    )


def _fetch_link_preview_uncached(normalized_url: str) -> LinkPreview:
    post_id = x_post_id(normalized_url)
    if post_id:
        preview = _x_post_preview(normalized_url, post_id)
        if preview is not None:
            return preview
    final_url, content_type, body = _fetch_limited(
        normalized_url,
        accept="text/html,application/xhtml+xml;q=0.9",
        maximum_bytes=HTML_LIMIT_BYTES,
        deadline_seconds=PAGE_DEADLINE_SECONDS,
        stop_after=HEAD_END_MARKER,
    )
    if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
        raise _LastingLinkPreviewError("The link did not return an HTML page.")

    soup = BeautifulSoup(body, "lxml")
    title = _meta_content(soup, "property", "og:title") or _meta_content(
        soup, "name", "twitter:title"
    )
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)
    description = _meta_content(soup, "property", "og:description") or _meta_content(
        soup, "name", "description"
    )
    site_name = _meta_content(soup, "property", "og:site_name")
    image_url = _meta_content(soup, "property", "og:image") or _meta_content(
        soup, "name", "twitter:image"
    )
    if image_url:
        try:
            image_url = _validated_public_url(urljoin(final_url, image_url))
        except LinkPreviewError:
            image_url = ""

    host = (urlparse(final_url).hostname or "Link").removeprefix("www.")
    return LinkPreview(
        href=final_url,
        title=_bounded_text(title or host, 220),
        description=_bounded_text(description, 360),
        site_name=_bounded_text(site_name or host, 120),
        image_url=image_url,
    )


def fetch_preview_image(raw_url: str) -> tuple[str, bytes]:
    normalized_url = _validated_public_url(raw_url)
    cache_key = "community-chat-link-preview-image:" + hashlib.sha256(
        normalized_url.encode("utf-8")
    ).hexdigest()
    cached = cache.get(cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("body"), bytes):
        return str(cached.get("content_type") or "image/jpeg"), cached["body"]
    if cache.get(cache_key + ":failure"):
        raise LinkPreviewError("The preview image is temporarily unavailable.")
    try:
        normalized_type, body = _fetch_preview_image_uncached(normalized_url)
    except LinkPreviewError as exc:
        cache.set(cache_key + ":failure", True, timeout=_failure_cache_seconds(exc))
        raise
    cache.set(
        cache_key,
        {"body": body, "content_type": normalized_type},
        timeout=SUCCESS_CACHE_SECONDS,
    )
    return normalized_type, body


def _fetch_preview_image_uncached(normalized_url: str) -> tuple[str, bytes]:
    _, content_type, body = _fetch_limited(
        normalized_url,
        accept="image/avif,image/webp,image/png,image/jpeg,image/gif;q=0.8",
        maximum_bytes=IMAGE_LIMIT_BYTES,
        deadline_seconds=IMAGE_DEADLINE_SECONDS,
    )
    normalized_type = content_type.split(";", 1)[0].strip().lower()
    if normalized_type not in {
        "image/avif",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
    }:
        raise _LastingLinkPreviewError("The preview image used an unsupported content type.")
    return normalized_type, body


def _remaining_timeout(deadline: float) -> tuple[float, float]:
    """Cap each hop's connect/read timeouts by what is left of the whole fetch."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LinkPreviewError("The link took too long to respond.")
    connect, read = REQUEST_TIMEOUT
    if remaining >= max(connect, read):
        return REQUEST_TIMEOUT
    return (min(connect, remaining), min(read, remaining))


def _expire_response(response, expired: threading.Event) -> None:
    """Mark the fetch as over its deadline and unblock any pending body read."""
    expired.set()
    shutdown = getattr(getattr(response, "raw", None), "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except OSError:
            pass


def _fetch_limited(
    raw_url: str,
    *,
    accept: str,
    maximum_bytes: int,
    deadline_seconds: float = PAGE_DEADLINE_SECONDS,
    stop_after: bytes = b"",
) -> tuple[str, str, bytes]:
    """Fetch one public URL within a byte cap and a whole-fetch deadline.

    ``stop_after`` ends the download once that (lower-case) marker has been
    received, so a page preview reads its ``<head>`` and not the whole body.
    """
    deadline = time.monotonic() + deadline_seconds
    session = requests.Session()
    session.trust_env = False
    current_url = raw_url
    for redirect_count in range(MAX_REDIRECTS + 1):
        current_url = _validated_public_url(current_url)
        timeout = _remaining_timeout(deadline)
        try:
            response = session.get(
                current_url,
                allow_redirects=False,
                headers={"Accept": accept, "User-Agent": USER_AGENT},
                stream=True,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise LinkPreviewError("The link could not be reached.") from exc

        if response.is_redirect or response.is_permanent_redirect:
            location = str(response.headers.get("Location") or "").strip()
            response.close()
            if not location or redirect_count >= MAX_REDIRECTS:
                raise LinkPreviewError("The link redirected too many times.")
            current_url = urljoin(current_url, location)
            continue
        # Socket timeouts bound each read, not the whole body: a server that
        # drips a byte every few seconds would otherwise hold the worker
        # indefinitely inside a single chunk read. Shut the socket down at the
        # deadline so the blocked read returns.
        expired = threading.Event()
        watchdog = threading.Timer(
            max(0.0, deadline - time.monotonic()),
            _expire_response,
            args=(response, expired),
        )
        watchdog.daemon = True
        watchdog.start()
        try:
            response.raise_for_status()
            declared_length = int(response.headers.get("Content-Length") or 0)
            if declared_length > maximum_bytes:
                raise _LastingLinkPreviewError("The preview response was too large.")
            chunks = []
            size = 0
            tail = b""
            for chunk in response.iter_content(chunk_size=16 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > maximum_bytes:
                    raise _LastingLinkPreviewError("The preview response was too large.")
                chunks.append(chunk)
                if stop_after:
                    # Keep a marker-sized tail so a marker split across
                    # chunks is still found.
                    window = (tail + chunk).lower()
                    if stop_after in window:
                        break
                    tail = window[-len(stop_after):]
                if expired.is_set() or time.monotonic() > deadline:
                    raise LinkPreviewError("The link took too long to respond.")
            if expired.is_set():
                # A shut-down socket can end an unsized body early; never
                # treat that partial body as a complete page or image.
                raise LinkPreviewError("The link took too long to respond.")
            return (
                current_url,
                str(response.headers.get("Content-Type") or "").lower(),
                b"".join(chunks),
            )
        except requests.RequestException as exc:
            if expired.is_set():
                raise LinkPreviewError("The link took too long to respond.") from exc
            raise LinkPreviewError("The link returned an unsuccessful response.") from exc
        finally:
            watchdog.cancel()
            response.close()
    raise LinkPreviewError("The link redirected too many times.")


def _validated_public_url(raw_url: str) -> str:
    value = str(raw_url or "").strip()
    if not value or len(value) > 2048:
        raise LinkPreviewError("A valid link is required.")
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise LinkPreviewError("The link used an invalid port.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise LinkPreviewError("Only public HTTP and HTTPS links are supported.")
    if port not in {None, 80, 443}:
        raise LinkPreviewError("The link used an unsupported port.")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local")):
        raise LinkPreviewError("Private network links cannot be previewed.")
    try:
        addresses = socket.getaddrinfo(
            hostname,
            port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise LinkPreviewError("The link host could not be resolved.") from exc
    if not addresses:
        raise LinkPreviewError("The link host could not be resolved.")
    for address in addresses:
        resolved = str(address[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(resolved)
        except ValueError as exc:
            raise LinkPreviewError("The link host returned an invalid address.") from exc
        if not ip.is_global:
            raise LinkPreviewError("Private network links cannot be previewed.")
    return parsed.geturl()


def _meta_content(soup: BeautifulSoup, attribute: str, value: str) -> str:
    tag = soup.find("meta", attrs={attribute: value})
    if tag is None:
        return ""
    return str(tag.get("content") or "").strip()


def _bounded_text(value: object, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]
