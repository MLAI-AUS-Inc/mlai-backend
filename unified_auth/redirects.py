"""Callback transport policy for registered clients."""
from urllib.parse import urlsplit


def valid_redirect(uri):
    if not isinstance(uri, str) or len(uri) > 2048 or any(ord(char) < 33 for char in uri):
        return False
    try:
        parsed = urlsplit(uri)
        return bool(parsed.hostname and not parsed.username and not parsed.password
                    and not parsed.query and not parsed.fragment and
                    (parsed.scheme == 'https' or (parsed.scheme == 'http' and
                     parsed.hostname in {'localhost', '127.0.0.1', '::1'})))
    except ValueError:
        return False
