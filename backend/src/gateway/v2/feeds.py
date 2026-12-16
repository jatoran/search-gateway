"""Feeds and sitemaps for v2 discovery: detection, parsing, and finding them from a page or a site.

- Feeds (RSS, Atom, RDF) are parsed with feedparser from bytes, never from a URL string (feedparser would fetch a
  URL itself, outside the gateway's SSRF checks and limits).
- Sitemaps (``urlset`` and ``sitemapindex``, plain or gzipped, with Google News extensions) are read with a
  namespace-tolerant scan, which is faster than a DOM on 50,000-URL files and survives malformed markup.
"""
from __future__ import annotations

import calendar
import gzip
import html as html_lib
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from gateway.v2 import urls

MAX_GUNZIP_BYTES = 60 * 1024 * 1024
FEED_LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
ATTR_RE = re.compile(r"""([a-zA-Z_:\-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/feed+json")
SITEMAP_ENTRY_RE = re.compile(r"<(?:\w+:)?(url|sitemap)\b[^>]*>(.*?)</(?:\w+:)?\1>", re.S | re.I)
TAG_RE_CACHE: Dict[str, re.Pattern] = {}
ROBOTS_SITEMAP_RE = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.I | re.M)


def xml_kind(text: str, content_type: str = "") -> Optional[str]:
    """``feed``, ``sitemap`` or ``xml`` for an XML document, None for HTML or anything else. XHTML with an XML
    prolog is HTML."""
    head = (text or "")[:2000].lstrip("﻿ \t\r\n").lower()
    if "<html" in head[:1500] or head.startswith("<!doctype html"):
        return None
    if re.search(r"<(?:\w+:)?(urlset|sitemapindex)\b", head):
        return "sitemap"
    if re.search(r"<(rss|feed|rdf:rdf)\b", head):
        return "feed"
    if head.startswith("<?xml") or "xml" in (content_type or ""):
        return "xml"
    return None


def gunzip(data: bytes) -> Optional[str]:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            raw = f.read(MAX_GUNZIP_BYTES + 1)
    except (OSError, EOFError):
        return None
    if len(raw) > MAX_GUNZIP_BYTES:
        raw = raw[:MAX_GUNZIP_BYTES]
    return raw.decode("utf-8", errors="replace")


def _attrs(tag: str) -> Dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4))
            for m in ATTR_RE.finditer(tag)}


def feed_links(html: str, base_url: str) -> List[Dict[str, str]]:
    """Feeds a page advertises with ``<link rel="alternate" type="application/rss+xml">`` (and Atom, RDF, JSON Feed),
    in page order, without comment feeds."""
    out, seen = [], set()
    for tag in FEED_LINK_RE.findall((html or "")[:300_000]):
        a = _attrs(tag)
        if "alternate" not in (a.get("rel") or "").lower() or (a.get("type") or "").lower() not in FEED_TYPES:
            continue
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = urls.join(base_url, html_lib.unescape(href), keep_fragment=True)
        title = html_lib.unescape(a.get("title") or "")
        if not url or url in seen or "comments/feed" in url.lower() or re.search(r"\bcomments?\b", title, re.I):
            continue
        seen.add(url)
        out.append({"url": url, "title": title})
    return out


def wordpress_feed_guess(html: str, page_url: str) -> Optional[str]:
    """WordPress serves a feed for every listing at ``<listing>/feed/``; used when a WordPress page advertises none."""
    if "wp-content" not in (html or "") and "wp-json" not in (html or ""):
        return None
    p = urlsplit(page_url)
    path = p.path if p.path.endswith("/") else p.path + "/"
    return f"{p.scheme}://{p.netloc}{path}feed/"


def _struct_to_iso(t: Any) -> Optional[str]:
    if not t:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError):
        return None


def _clean(s: Optional[str], limit: int) -> Optional[str]:
    if not s:
        return None
    t = re.sub(r"<[^>]+>", " ", html_lib.unescape(s))
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit] or None


@dataclass
class FeedItem:
    url: str
    title: Optional[str] = None
    published: Optional[str] = None
    updated: Optional[str] = None
    summary: Optional[str] = None
    source_name: Optional[str] = None   # Google News puts the publisher here
    source_url: Optional[str] = None


@dataclass
class Feed:
    title: Optional[str]
    items: List[FeedItem] = field(default_factory=list)
    error: Optional[str] = None


def parse_feed(data: bytes, base_url: str) -> Feed:
    try:
        import feedparser
    except Exception:  # pragma: no cover
        return Feed(None, error="feedparser_not_installed")
    try:
        d = feedparser.parse(data)
    except Exception as e:
        return Feed(None, error=f"feed_parse_failed: {type(e).__name__}")
    items: List[FeedItem] = []
    for e in d.entries or []:
        link = (e.get("link") or "").strip()
        if not link:
            for lk in e.get("links") or []:
                if lk.get("href") and lk.get("rel", "alternate") == "alternate":
                    link = lk["href"]
                    break
        link = urls.join(base_url, link, keep_fragment=True) if link else None
        if not link:
            continue
        src = e.get("source") or {}
        # Read each date only when the feed has it: feedparser maps a missing updated_parsed to published_parsed
        # with a deprecation warning.
        items.append(FeedItem(url=link, title=_clean(e.get("title"), 300),
                              published=_struct_to_iso(e.get("published_parsed")) if "published" in e else None,
                              updated=_struct_to_iso(e.get("updated_parsed")) if "updated" in e else None,
                              summary=_clean(e.get("summary"), 500),
                              source_name=_clean(src.get("title"), 120) if isinstance(src, dict) else None,
                              source_url=src.get("href") if isinstance(src, dict) else None))
    title = _clean((d.feed or {}).get("title"), 200) if getattr(d, "feed", None) else None
    if not items and getattr(d, "bozo", False):
        return Feed(title, error=f"feed_parse_failed: {type(d.get('bozo_exception')).__name__}")
    return Feed(title, items)


def _tag(block: str, name: str) -> Optional[str]:
    rx = TAG_RE_CACHE.get(name)
    if rx is None:
        rx = re.compile(rf"<(?:\w+:)?{name}\b[^>]*>(.*?)</(?:\w+:)?{name}>", re.S | re.I)
        TAG_RE_CACHE[name] = rx
    m = rx.search(block)
    if not m:
        return None
    v = m.group(1).strip()
    if v.startswith("<![CDATA[") and v.endswith("]]>"):
        v = v[9:-3]
    return html_lib.unescape(v.strip()) or None


@dataclass
class SitemapEntry:
    url: str
    lastmod: Optional[str] = None
    title: Optional[str] = None          # Google News sitemap <news:title>
    published: Optional[str] = None      # Google News sitemap <news:publication_date>


@dataclass
class Sitemap:
    urls: List[SitemapEntry] = field(default_factory=list)
    children: List[SitemapEntry] = field(default_factory=list)   # a sitemap index's sitemaps


def parse_sitemap(text: str) -> Sitemap:
    out = Sitemap()
    for m in SITEMAP_ENTRY_RE.finditer(text or ""):
        kind, block = m.group(1).lower(), m.group(2)
        loc = _tag(block, "loc")
        if not loc or not loc.lower().startswith(("http://", "https://")) or urls.split(loc) is None:
            continue
        entry = SitemapEntry(url=loc, lastmod=_tag(block, "lastmod"))
        if kind == "sitemap":
            out.children.append(entry)
        else:
            entry.title = _tag(block, "title") if "<news:" in block or ":news" in block else None
            entry.published = _tag(block, "publication_date")
            out.urls.append(entry)
    return out


def robots_sitemaps(robots_txt: str) -> List[str]:
    return list(dict.fromkeys(u for u in (m.group(1).strip() for m in ROBOTS_SITEMAP_RE.finditer(robots_txt or ""))
                              if urls.split(u) is not None))
