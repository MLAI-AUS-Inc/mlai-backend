"""Host-supplied file inputs only. No generic URL proxy, redirects or ambient credentials."""
import http.client
import ipaddress
import re
import socket
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from tempfile import TemporaryFile
from time import monotonic
from urllib.parse import urlsplit

from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import ValidationError

from community_chat.socials import CalendarError
from community_chat.socials_media_bytes import detect_mime, inspect_media

MAX_BYTES = 500 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024
_ERROR = "Use a fresh attached file from an approved host. Check its format, MIME type and size."


@dataclass
class Source:
    """A temporary file scoped to this call, with a digest of the original bytes."""
    file: object
    mime: str
    size: int
    digest: str

    def inspect(self, account):
        try:
            return inspect_media(self.file, self.mime, account.platform, size=self.size,
                                 organization=bool(account.organization_urn))
        except CalendarError:
            raise ValidationError(f"Check the {account.platform} attachment. Use a still JPEG, PNG, WebP, "
                                  "BMP or GIF within 20 MiB and 16 megapixels, or a self-contained MP4/MOV. "
                                  "Check destination dimensions, video codec and duration. YouTube requires video.") from None


class _Connection(http.client.HTTPSConnection):
    """Pin a validated public IP for TCP and keep the exact TLS and Host name."""

    def connect(self):
        addresses = [ipaddress.ip_address(row[4][0]) for row in
                     socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)]
        if not addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved
                                or getattr(ip, "ipv4_mapped", None) for ip in addresses):
            raise ValueError
        # No hostname re-resolution and no use of environment proxies or netrc.
        address = min(addresses, key=lambda ip: ip.version)
        raw = socket.create_connection((str(address), 443), timeout=4)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            self.sock.settimeout(10)
        except BaseException:
            raw.close()
            raise


@contextmanager
@sensitive_variables()
def _get(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or not re.fullmatch(r"[!-~]+", value) or "\\" in value or "#" in value):
        raise ValueError
    parsed = urlsplit(value)
    host = parsed.hostname
    if (parsed.scheme != "https" or not host or parsed.netloc not in (host, host + ":443")
            or host not in settings.SOCIALS_FILE_HOSTS
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", host)
            or not parsed.path.startswith("/") or parsed.path.startswith("//")):
        raise ValueError
    conn = _Connection(host, timeout=4, context=ssl.create_default_context())
    try:
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        conn.request("GET", target, headers={"Accept-Encoding": "identity", "Connection": "close"})
        with conn.getresponse() as response:
            yield response
    finally:
        conn.close()


@sensitive_variables()
def _download(stack, item, limit, deadline):
    if (not isinstance(item, dict) or item.keys() - {"file_id", "file_name", "mime_type", "download_url"}
            or not all(isinstance(v, str) for v in item.values())
            or not 1 <= len(item.get("file_id", "").strip()) <= 512):
        raise ValueError
    target = stack.enter_context(TemporaryFile("w+b"))
    total, digest = 0, sha256()
    with _get(item.get("download_url")) as response:
        if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ValueError
        types = {value.split(";")[0].strip().lower() for value in
                 (item.get("mime_type", ""), response.getheader("Content-Type", ""))}
        types -= {"", "application/octet-stream"}
        if any(value.startswith("image/") for value in types):
            limit = min(limit, MAX_IMAGE)
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdecimal() or not 0 < int(length) <= limit):
            raise ValueError
        while chunk := response.read1(min(65536, limit + 1 - total)):
            total += len(chunk)
            if total > limit or monotonic() > deadline:
                raise ValueError
            target.write(chunk)
            digest.update(chunk)
            if total >= 16 and total - len(chunk) < 16:
                if detect_mime(target).startswith("image/"):
                    limit = min(limit, MAX_IMAGE)
                target.seek(0, 2)
        if not total or (length is not None and total != int(length)):
            raise ValueError
    mime = detect_mime(target)
    if types - {mime}:
        raise ValueError
    return Source(target, mime, total, digest.hexdigest())


@sensitive_variables()
def download(stack, files, expected):
    """Keep all bytes on ephemeral storage and only retrieve explicitly used file indexes."""
    if (not isinstance(files, list) or len(files) > 12
            or expected != set(range(len(files)))):
        raise ValidationError("Supply exactly the attached files referenced by zero-based fileIndex, in order.")
    sources = []
    remaining = MAX_BYTES
    deadline = monotonic() + 45
    try:
        for item in files:
            source = _download(stack, item, remaining, deadline)
            remaining -= source.size
            sources.append(source)
    except (ValueError, OSError, http.client.HTTPException, CalendarError):
        raise ValidationError(_ERROR) from None
    return sources
