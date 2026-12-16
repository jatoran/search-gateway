"""URLs from pages, feeds, sitemaps, redirects, search engines and model answers, parsed without raising.

urllib raises ``ValueError`` on strings real pages carry: a bracketed host that is no IP address
("https://[ccpa-preferences]/", in the markup of Nexstar's TV station pages), an unclosed bracket, a host that NFKC
normalization changes, or a port that is no number. One such link failed a whole page as ``internal_error``
(2026-10-26), so every URL v2 takes from outside goes through here and an
unparseable one is dropped instead.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import SplitResult, urldefrag, urljoin, urlsplit


def split(url: str) -> Optional[SplitResult]:
    """``urlsplit(url)`` with its port checked, or None when ``url`` is not a parseable URL."""
    try:
        p = urlsplit(url)
        p.port  # noqa: B018 - raises ValueError for a port that is no number or out of range
    except ValueError:
        return None
    return p


def join(base_url: str, href: str, *, keep_fragment: bool = False) -> Optional[str]:
    """``href`` resolved against ``base_url``, without its fragment unless ``keep_fragment``; None when the result
    is not a parseable URL."""
    try:
        url = urljoin(base_url, href)
        if not keep_fragment:
            url = urldefrag(url)[0]
    except ValueError:
        return None
    return url if split(url) is not None else None


def host(url: str) -> str:
    """The URL's lowercased host, or "" when it has none or is not a parseable URL."""
    p = split(url)
    return (p.hostname or "").lower() if p else ""
