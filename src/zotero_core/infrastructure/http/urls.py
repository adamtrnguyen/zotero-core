"""HTTP/HTTPS scheme validation shared by every stdlib urllib adapter."""

from __future__ import annotations

import urllib.parse

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def validate_http_url(url: str) -> str:
    """Require an absolute http/https URL with a network host.

    Blocks `file://`, `ftp://`, `javascript:` and bare relative paths from reaching
    `urllib.request.urlopen`.
    """
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise ValueError(f"only http/https URLs are allowed (got {url!r})")
    return cleaned
