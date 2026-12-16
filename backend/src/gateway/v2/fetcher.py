"""Static fetch tier for v2: curl_cffi with its current Chrome client profile (``V2_IMPERSONATE``).

E5: succeeded on 111 of 134 production URLs, against 77 for the v1 `headless` httpx client, at a p50 of 359 ms.

Safety and politeness:
- redirects are followed manually, re-running SSRF validation (private ranges, DNS rebinding) on every hop
- bodies are streamed and capped (HTML and PDF limits from security/resource_limits.py)
- one request at a time per host by default, so a batch never hammers one site
- optional robots.txt enforcement, cached per host for 24 hours
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import urllib.robotparser
from dataclasses import dataclass, field
from typing import Dict, Optional
from urllib.parse import urlsplit

from gateway.security.resource_limits import DEFAULT_LIMITS
from gateway.security.url_validator import validate_url
from gateway.v2 import urls
from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.fetch")

try:  # pragma: no cover - import guard exercised in deployment
    from curl_cffi.requests import AsyncSession
    CURL_AVAILABLE = True
except Exception:  # pragma: no cover
    AsyncSession = None  # type: ignore
    CURL_AVAILABLE = False

IMPERSONATE = os.environ.get("V2_IMPERSONATE", "chrome")
KEEP_HEADERS = ("content-type", "server", "cf-mitigated", "etag", "last-modified", "cache-control", "retry-after",
                "location", "content-length")


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: Optional[int]
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""           # raw bytes of a binary response (PDF, office document, gzip); empty for text
    text: str = ""              # decoded text of a text response (HTML, XML, JSON, plain text)
    content_type: str = ""
    is_pdf: bool = False
    redirects: int = 0
    ms: int = 0
    truncated: bool = False
    error: Optional[str] = None

    @property
    def is_binary(self) -> bool:
        return bool(self.body)


TEXT_TYPE_MARKERS = ("text/", "html", "xml", "json", "javascript", "rss", "atom")
BINARY_MAGIC = (b"%PDF-", b"PK\x03\x04", b"\x1f\x8b", b"\xd0\xcf\x11\xe0")  # PDF, zip (docx/xlsx), gzip, OLE (xls/doc)


def is_text(content_type: str, head: bytes) -> bool:
    """Text responses are decoded; everything else is kept as bytes. Magic bytes win over a wrong Content-Type."""
    if any(head.startswith(m) for m in BINARY_MAGIC):
        return False
    if content_type:
        return any(m in content_type for m in TEXT_TYPE_MARKERS)
    return b"\x00" not in head[:1024]


class Fetcher:
    def __init__(self) -> None:
        self._sessions: Dict[Optional[str], "AsyncSession"] = {}
        self._host_sems: Dict[str, asyncio.Semaphore] = {}
        self._robots: Dict[str, tuple] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _bind_loop(self) -> None:
        """Sessions and semaphores belong to one event loop; start fresh if the loop changed."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._sessions.clear()
            self._host_sems.clear()
            self._loop = loop

    def _session(self, proxy: Optional[str]) -> "AsyncSession":
        s = self._sessions.get(proxy)
        if s is None:
            s = AsyncSession(impersonate=IMPERSONATE, proxy=proxy) if proxy else AsyncSession(impersonate=IMPERSONATE)
            self._sessions[proxy] = s
        return s

    async def aclose(self) -> None:
        for s in self._sessions.values():
            try:
                await s.close()
            except Exception:
                pass
        self._sessions.clear()

    def _host_sem(self, host: str) -> asyncio.Semaphore:
        sem = self._host_sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(max(1, get_settings().per_host_concurrency))
            self._host_sems[host] = sem
        return sem

    async def robots_allows(self, url: str, proxy: Optional[str]) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(origin)
        if cached is None or time.time() - cached[0] > 86400:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = await self._session(proxy).get(f"{origin}/robots.txt", timeout=10, allow_redirects=True)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:
                    rp.allow_all = True
            except Exception:
                rp.allow_all = True
            cached = (time.time(), rp)
            self._robots[origin] = cached
        return cached[1].can_fetch("*", url)

    async def fetch(self, url: str, *, timeout_s: Optional[float] = None, use_proxy: bool = False,
                    respect_robots: bool = False, headers: Optional[Dict[str, str]] = None) -> FetchResult:
        """GET ``url``. ``headers`` are added to every hop (conditional ``If-None-Match``/``If-Modified-Since``
        revalidation; a 304 comes back as ``status`` 304 with an empty body)."""
        s = get_settings()
        started = time.perf_counter()
        if not CURL_AVAILABLE:
            return FetchResult(url, url, None, error="curl_cffi_not_installed")
        self._bind_loop()
        proxy = os.environ.get("GATEWAY_PROXY_URL") if use_proxy else None
        timeout = timeout_s or s.fetch_timeout_s
        current = url
        redirects = 0
        host = urls.host(url)
        if respect_robots and not await self.robots_allows(url, proxy):
            return FetchResult(url, url, None, error="robots_disallowed", ms=int((time.perf_counter() - started) * 1000))
        async with self._host_sem(host):
            while True:
                check = await asyncio.to_thread(validate_url, current)
                if not check.valid:
                    return FetchResult(url, current, None, redirects=redirects, error=f"ssrf_blocked:{check.reason}",
                                       ms=int((time.perf_counter() - started) * 1000))
                try:
                    result = await self._one(current, proxy, timeout, headers)
                except Exception as e:
                    return FetchResult(url, current, None, redirects=redirects, error=f"{type(e).__name__}: {str(e)[:200]}",
                                       ms=int((time.perf_counter() - started) * 1000))
                if result.status in (301, 302, 303, 307, 308) and result.headers.get("location"):
                    if redirects >= s.max_redirects:
                        result.error = "too_many_redirects"
                        break
                    target = urls.join(current, result.headers["location"], keep_fragment=True)
                    if target is None:
                        result.error = "bad_redirect"
                        break
                    current = target
                    redirects += 1
                    continue
                break
        result.url, result.redirects = url, redirects
        result.ms = int((time.perf_counter() - started) * 1000)
        logger.info("v2 fetch", extra={"extra_fields": {"component": "v2_fetch", "host": host, "status": result.status,
                                                       "bytes": len(result.body) or len(result.text), "redirects": redirects, "ms": result.ms,
                                                       "pdf": result.is_pdf, "conditional": bool(headers),
                                                       **({"error": result.error} if result.error else {})}})
        return result

    async def _one(self, url: str, proxy: Optional[str], timeout: float,
                   headers: Optional[Dict[str, str]] = None) -> FetchResult:
        cap_html, cap_pdf = DEFAULT_LIMITS.max_html_bytes, DEFAULT_LIMITS.max_pdf_bytes
        body = bytearray()
        truncated = False
        kw = {"headers": headers} if headers else {}
        async with self._session(proxy).stream("GET", url, timeout=timeout, allow_redirects=False, **kw) as r:
            headers = {k.lower(): v for k, v in r.headers.items() if k.lower() in KEEP_HEADERS}
            ctype = headers.get("content-type", "").lower()
            if r.status_code in (301, 302, 303, 307, 308):
                return FetchResult(url, url, r.status_code, headers=headers, content_type=ctype)
            # Documents (PDF, office files, gzip sitemaps) get the larger document cap; HTML and other text the HTML cap.
            cap = cap_html if any(m in ctype for m in TEXT_TYPE_MARKERS) else cap_pdf
            async for chunk in r.aiter_content():
                body.extend(chunk)
                if len(body) > cap:
                    truncated = True
                    break
            status = r.status_code
        raw = bytes(body)
        is_pdf = "application/pdf" in ctype or raw[:5] == b"%PDF-"
        if is_pdf or not is_text(ctype, raw[:1024]):
            return FetchResult(url, url, status, headers=headers, body=raw, content_type=ctype, is_pdf=is_pdf,
                               truncated=truncated)
        return FetchResult(url, url, status, headers=headers, text=decode_html(raw, ctype), content_type=ctype,
                           truncated=truncated)


_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([A-Za-z0-9_\-]+)""", re.I)


def decode_html(raw: bytes, content_type: str) -> str:
    """Charset from the Content-Type header, then <meta charset>, then UTF-8 with replacement."""
    m = re.search(r"charset=([A-Za-z0-9_\-]+)", content_type or "")
    candidates = [m.group(1)] if m else []
    mm = _META_CHARSET.search(raw[:4096])
    if mm:
        candidates.append(mm.group(1).decode("ascii", "ignore"))
    for enc in candidates + ["utf-8"]:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


_FETCHER: Optional[Fetcher] = None


def get_fetcher() -> Fetcher:
    global _FETCHER
    if _FETCHER is None:
        _FETCHER = Fetcher()
    return _FETCHER


def set_fetcher(f: Optional[Fetcher]) -> None:
    """Tests inject a fake fetcher."""
    global _FETCHER
    _FETCHER = f
