"""v2 extraction pipeline: cache, fetch tiers, page-state gate, content shaping.

Fetch order (compared in E5):
1. the URL-level page cache, accepted up to the request's ``max_age_s`` (E11); an older copy from the static tier
   with an ``ETag`` or ``Last-Modified`` is revalidated with a conditional GET, and a 304 serves it again;
2. a static ``curl_cffi`` fetch;
3. for pages that are blocked or failed: Keenable's copy within the request's ``max_age_s`` (an indexed copy younger
   than it, else a live read; its indexed copy of any age when that read fails), then its live fetch unless the first
   read already went live, then a browser; for JavaScript-only pages: the browser first;
4. paid readers (Tavily, then Jina) only when every local tier failed and the client allows it.

Every page keeps its upstream HTTP status, and ``blocked`` and ``not_found`` are results, never content.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from gateway.models.models import ExtractOptions, ExtractRequestModel
from gateway.security.url_validator import validate_url
from gateway.util.common import detect_language
from gateway.util.streamed_html import needs_resolution, resolve_streamed_html
from gateway.v2 import documents, fields, filehosts, snapshots, store
from gateway.v2.content import (HtmlAnalysis, analyze_html, article_output, compact_output, full_output, pdf_content,
                                provider_article, public_structured, strip_consent, strip_data_uris, words)
from gateway.v2.dates import document_dates, provider_dates
from gateway.v2.feeds import gunzip, xml_kind
from gateway.v2.links import attachments
from gateway.v2.detect import (encoded_paragraphs, extraction_complete, looks_js_only, page_state, structural_block,
                               title_of, visible_text)
from gateway.v2.fetcher import get_fetcher
from gateway.v2.providers import CallTrace, V2Context, call_provider
from gateway.v2.settings import ClientV2, get_settings

logger = logging.getLogger("gateway.v2.extract")

BLOCK_STATUSES = {401, 403, 407, 429, 451}
GONE_STATUSES = {404, 410}
JINA_ERROR_RE = re.compile(r"Target URL returned error (\d{3})")
UNCACHEABLE_TIERS = {"keenable_index", "keenable_live"}  # Keenable's storage terms are unpublished
KEENABLE_MAX_AGE_HOURS = 720    # the oldest bound Keenable's retrieval.max_age_hours takes
# Calls refused before Keenable read any page: the gateway's own gates (call_provider), Keenable's key or credits.
KEENABLE_REFUSALS = {"provider_not_registered", "provider_disabled", "provider_quota_exhausted", "circuit_open",
                     "rate_limited"}
CURL_CODE_RE = re.compile(r"curl: \((\d+)\)")
# Failures every other live fetcher meets too: the host does not resolve or presents an invalid certificate (a
# browser refuses it too). Only Keenable's previously indexed copy is worth trying.
UNREACHABLE_CURL_CODES = {6: "host_unresolvable", 51: "tls_certificate_invalid", 60: "tls_certificate_invalid"}
# The host takes no connection from the gateway's address: refused (curl 7), or no answer to the connection itself
# (curl 28 "Connection timed out", not a transfer that timed out). The browser shares that address, so only readers
# fetching from elsewhere are tried: Keenable's index and live fetch, and the paid readers when allowed.
CONNECT_FAILED_RE = re.compile(r"curl: \(7\)|curl: \(28\) Connection timed out", re.I)
# A site's home page: "/", "/index.html", "/home", or a locale root such as "/en" or "/en-us".
HOME_PATH_RE = re.compile(r"^/?(?:(?:index|default|home)(?:\.\w+)?|[a-z]{2}(?:[-_][a-z]{2})?)?/?$", re.I)


def keenable_max_age_hours(max_age_s: Optional[int]) -> Optional[int]:
    """The caller's ``max_age_s`` as Keenable's ``max_age_hours``: whole hours rounded up (3601 s is 2 h), 0 stays 0
    (a live read), at most 720. None when the caller sent no ``max_age_s``: Keenable then serves any usable indexed
    copy, whatever its age (the gateway's default ``V2_CACHE_TTL_S`` only absorbs duplicate retries)."""
    if max_age_s is None:
        return None
    if max_age_s <= 0:
        return 0
    return min(KEENABLE_MAX_AGE_HOURS, -(-int(max_age_s) // 3600))


def redirected_home(requested: str, final: Optional[str]) -> bool:
    """Whether a deep link was answered by sending the visitor to the same site's home page: the site's way of
    saying the page is gone (a soft 404), served with 200 ("citi.com/rewards/.../transfer-partners" -> "citi.com/")."""
    if not final:
        return False
    r, f = urlsplit(requested), urlsplit(final)
    if HOME_PATH_RE.match(r.path or "/") or not HOME_PATH_RE.match(f.path or "/"):
        return False
    rh, fh = (r.hostname or "").lower(), (f.hostname or "").lower()
    site = ".".join(rh.split(".")[-2:])
    return bool(rh) and (fh == rh or fh == site or fh.endswith("." + site))


@dataclass
class ExtractOpts:
    mode: str = "auto"
    format: str = "markdown"
    render: str = "auto"
    max_age_s: Optional[int] = None
    gate: str = "auto"
    paid_fallback: Optional[bool] = None
    max_chars: Optional[int] = None
    purpose: Optional[str] = None
    ocr: bool = True
    respect_robots: bool = False
    use_proxy: Optional[bool] = None
    static_only: bool = False             # internal callers (search page dates): no Keenable, browser or paid tiers
    deadline_s: Optional[float] = None    # per-URL deadline; default V2_ITEM_DEADLINE_S
    follow_attachments: int = 0           # extract the first N document links of each HTML page
    attachment_match: Optional[str] = None  # regular expression on an attachment's URL or link text
    schema: Optional[Dict[str, Any]] = None  # structured fields to answer from each page (fields.py)
    instructions: Optional[str] = None
    schema_model: Optional[str] = None
    field_evidence: bool = False          # list items' fields get their own evidence (fields.FieldsResult.field_evidence)
    archive: bool = False                 # keep a snapshot of each ok page when its content changed (snapshots.py)
    archive_days: Optional[int] = None


@dataclass
class Page:
    """What the fetch tiers concluded about one URL."""
    url: str
    state: str                              # ok | blocked | not_found | error | not_modified (internal: a 304)
    tier: Optional[str] = None
    final_url: Optional[str] = None
    http_status: Optional[int] = None
    kind: Optional[str] = None              # html | pdf | markdown
    body: str = ""
    content_type: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    derived: Dict[str, Any] = field(default_factory=dict)
    fetched_at: int = 0
    cache_hit: bool = False
    revalidated: bool = False               # served from the cache after the origin answered 304
    content_since: int = 0                  # when the current content was first fetched (0: unknown)
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[Dict[str, Any]] = None
    analysis: Optional[HtmlAnalysis] = None
    warnings: List[str] = field(default_factory=list)
    # A Keenable copy: read live for this request (its age is 0), and the bound on its age when it is within the
    # caller's max_age_s (Keenable's max_age_hours in seconds).
    read_live: bool = False
    age_max_s: Optional[int] = None
    # While the tiers run (on the page being fetched): the tier in progress, and the best answer so far, returned if
    # the item's deadline expires before a later tier finishes.
    running: Optional[str] = None
    fallback: Optional["Page"] = None
    keenable_went_live: bool = False      # a bounded Keenable read already read (or tried to read) the page live


@dataclass
class KeenableRead:
    """One Keenable fetch: the page it gave (None: failed, thin or the site's home page), how Keenable read it
    (``usage.sku``: ``live`` or ``index``, None when unknown), whether the copy is an older one Keenable served because
    the fresh read failed (``stale``), and whether the call was refused before any page was read."""
    page: Optional[Page]
    read: Optional[str] = None
    stale: bool = False
    refused: bool = False


def _validators(headers: Dict[str, str]) -> Dict[str, str]:
    return {k: v for k, v in {"etag": headers.get("etag"), "last_modified": headers.get("last-modified")}.items() if v}


def _conditional_headers(validators: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    if not validators:
        return None
    h = {}
    if validators.get("etag"):
        h["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        h["If-Modified-Since"] = validators["last_modified"]
    return h or None


def content_hash(page: "Page") -> str:
    """Identity of a page's content: its visible text for HTML (markup churn such as nonces and ad slots does not
    count as a change), the stored text otherwise."""
    if page.kind == "html":
        text = page.analysis.full_text if page.analysis is not None else visible_text(page.body)
    else:
        text = page.body
    return hashlib.sha256(re.sub(r"\s+", " ", text or "").strip().encode("utf-8")).hexdigest()[:32]


async def analysis_of(page: Page) -> HtmlAnalysis:
    """The page's HTML analysis, computed once. Relative dates in a cached page's text are anchored to when its
    content was fetched, not to now."""
    if page.analysis is None:
        anchor = page.content_since or page.fetched_at or None
        page.analysis = await asyncio.to_thread(analyze_html, page.body, page.final_url or page.url, anchor)
    return page.analysis


async def page_dates(page: Page) -> Dict[str, Any]:
    """Published and modified dates for an ok page of any kind (v2/dates.py)."""
    fetched = page.content_since or page.fetched_at or int(time.time())
    if page.kind == "html":
        return dict((await analysis_of(page)).dates)
    if page.kind in ("pdf", "document"):
        dd = page.meta.get("doc_dates") or {}
        return document_dates(fetched_at=fetched, created=dd.get("created"), modified=dd.get("modified"),
                              last_modified=dd.get("last_modified"), url=page.final_url or page.url)
    if page.meta.get("published_at"):
        return provider_dates(page.meta.get("published_at"), fetched_at=fetched)
    return {}


def _from_cache(cached: store.CachedPage) -> Page:
    return Page(cached.url, cached.meta.get("state", "ok"), tier=cached.tier, final_url=cached.final_url,
                http_status=cached.status, kind=cached.kind, body=cached.body, content_type=cached.content_type,
                meta=cached.meta, derived=cached.derived, fetched_at=cached.fetched_at, cache_hit=True,
                content_since=cached.content_since, warnings=list(cached.meta.get("warnings") or []),
                error=cached.meta.get("error"))


def _state_for(status: Optional[int], verdict_state: str) -> str:
    """Combine the HTTP status and the page-state verdict."""
    # A server error may be transient: never conclude the page is gone from a 5xx body (a false "gone" in monitoring);
    # call it an error so the other tiers get a chance. A challenge served with 503 stays "blocked".
    if status is not None and status >= 500 and verdict_state != "blocked":
        return "error"
    if verdict_state != "content":
        return verdict_state
    if status is None or status < 400:
        return "ok"
    if status in GONE_STATUSES:
        return "not_found"
    if status in BLOCK_STATUSES:
        return "blocked"
    return "error"


async def _judge_html(url: str, status: Optional[int], headers: Dict[str, str], html: str, gate: str):
    analysis = await asyncio.to_thread(analyze_html, html, url)
    verdict = await page_state(url, status, headers, html, analysis.article_words, mode=gate)
    return analysis, verdict, _state_for(status, verdict.state)


def _soft_404(page: Page, att: Dict[str, Any]) -> Page:
    """A deep link the site redirected to its home page: gone, not the home page's content."""
    att["outcome"] = "redirected_home"
    page.state = "not_found"
    page.warnings.append("redirected_to_home")
    page.error = {"code": "redirected_to_home", "http_status": page.http_status,
                  "message": f"the link redirected to the site's home page ({(page.final_url or '')[:200]})"}
    return page


def _as_read(page: Page) -> Page:
    """The JavaScript-only static copy, the answer when no other tier read the page; with neither a visible word nor a
    title it is an error, not an ok page. Some product pages answer every client, a browser included, with HTTP 200
    and an empty body (2026-10-26): as an ok page an app stores the empty text as the product's, and every later read
    matches it."""
    if page.state == "ok" and page.kind == "html" and page.analysis is not None and page.analysis.full_words == 0 \
            and not title_of(page.body):
        page.state = "error"
        page.error = {"code": "empty_page", "http_status": page.http_status,
                      "message": "no tier read any text from the page (an empty body, or no visible words)"}
    return page


def _verdict_meta(verdict) -> Dict[str, Any]:
    return {k: v for k, v in {"state": verdict.state, "source": verdict.source, "confidence": verdict.confidence,
                              "signals": verdict.signals or None, "model_error": verdict.model_error}.items() if v is not None}


class Pipeline:
    def __init__(self, ctx: V2Context, client_id: str, request_id: str, client: ClientV2, trace: CallTrace):
        self.ctx, self.client_id, self.request_id, self.client, self.trace = ctx, client_id, request_id, client, trace

    # ------------------------------------------------------------------ tiers

    async def _static(self, page: Page, opts: ExtractOpts, validators: Optional[Dict[str, str]] = None) -> Optional[Page]:
        conditional = _conditional_headers(validators)
        kw = {"headers": conditional} if conditional else {}
        # A file-sharing link is fetched at its file's download address, not its viewer (filehosts.py).
        download = filehosts.direct_url(page.url)
        fetcher = get_fetcher()
        fr = await fetcher.fetch(download or page.url, use_proxy=bool(opts.use_proxy),
                                 respect_robots=opts.respect_robots, **kw)
        if download and not fr.error and not fr.is_binary and filehosts.confirm_url(fr.text):
            # Drive's "can't scan this file for viruses" page: its form holds the real download address.
            fr = await fetcher.fetch(filehosts.confirm_url(fr.text), use_proxy=bool(opts.use_proxy),
                                     respect_robots=opts.respect_robots)
        att: Dict[str, Any] = {"tier": "static", "http_status": fr.status, "ms": fr.ms}
        if download:
            att["download_url"] = download
        if conditional:
            att["conditional"] = True
        page.attempts.append(att)
        if download and not fr.error and filehosts.needs_sign_in(fr.final_url):
            att["outcome"] = "sign_in_required"
            return Page(page.url, "blocked", tier="static", final_url=fr.final_url, http_status=fr.status,
                        error={"code": "sign_in_required", "message": "the shared file is not public"})
        if download and not fr.error and not fr.is_binary and not fr.is_pdf \
                and documents.detect(fr.content_type, fr.final_url, b"") is None \
                and "<html" in (fr.text or "")[:2000].lower() and (fr.status or 0) < 400:
            # An HTML answer where a file was expected (a viewer, an error page dressed as one): never read it as
            # the file.
            att["outcome"] = "error"
            return Page(page.url, "error", tier="static", final_url=fr.final_url, http_status=fr.status,
                        error={"code": "file_unavailable", "message": "the sharing link served a page, not its file"})
        if conditional and fr.status == 304 and not fr.error:
            att["outcome"] = "not_modified"
            return Page(page.url, "not_modified", tier="static", http_status=304,
                        meta={"validators": {**validators, **_validators(fr.headers)}})
        if fr.error:
            att["outcome"], att["error"] = "error", fr.error[:300]
            if fr.error == "robots_disallowed" or fr.error.startswith("ssrf_blocked"):
                return Page(page.url, "error", tier="static", final_url=fr.final_url,
                            error={"code": fr.error.split(":")[0], "message": fr.error})
            m = CURL_CODE_RE.search(fr.error)
            code = UNREACHABLE_CURL_CODES.get(int(m.group(1))) if m else None
            if code:
                return Page(page.url, "error", tier="static", final_url=fr.final_url,
                            error={"code": code, "message": fr.error[:300]})
            if CONNECT_FAILED_RE.search(fr.error) and not opts.use_proxy:   # through the proxy, it may be the proxy's
                return Page(page.url, "error", tier="static", final_url=fr.final_url,
                            error={"code": "host_unreachable", "message": fr.error[:300]})
            return None
        if fr.body[:2] == b"\x1f\x8b" and not fr.is_pdf:  # gzip, as served for compressed sitemaps
            text = await asyncio.to_thread(gunzip, fr.body)
            if text is None:
                att["outcome"], att["error"] = "error", "gzip_unreadable"
                return Page(page.url, "error", tier="static", final_url=fr.final_url, http_status=fr.status,
                            error={"code": "unsupported_content", "message": "gzip body could not be read"})
            fr.text, fr.body = text, b""
        if fr.is_binary and not fr.is_pdf:
            dtype = documents.detect(fr.content_type, fr.final_url, fr.body[:8])
            if fr.body[:4] == documents.ZIP_MAGIC:  # an Office file is a zip: its members say which kind
                dtype = documents.zip_type(fr.body) or dtype
            if dtype in documents.SUPPORTED:
                return await self._document(page, fr, dtype, att)
            att["outcome"] = "error"
            return Page(page.url, "error", tier="static", final_url=fr.final_url, http_status=fr.status,
                        error={"code": "unsupported_content",
                               "message": f"{dtype or 'binary'} content ({fr.content_type or 'no content type'})"})
        if not fr.is_pdf and documents.detect(fr.content_type, fr.final_url, b"") in ("csv", "tsv") \
                and not xml_kind(fr.text, fr.content_type) and "<html" not in fr.text[:2000].lower():
            return await self._document(page, fr, documents.detect(fr.content_type, fr.final_url, b""), att)
        xkind = xml_kind(fr.text, fr.content_type) if not fr.is_pdf else None
        if xkind:
            state = _state_for(fr.status, "content")
            att["outcome"] = state
            meta: Dict[str, Any] = {"xml_kind": xkind}
            if _validators(fr.headers):
                meta["validators"] = _validators(fr.headers)
            return Page(page.url, state, tier="static", final_url=fr.final_url, http_status=fr.status, kind="xml",
                        body=fr.text, content_type=fr.content_type or "application/xml", meta=meta,
                        warnings=["xml_truncated"] if fr.truncated else [])
        if fr.is_pdf:
            if fr.status is not None and fr.status >= 400:
                att["outcome"] = _state_for(fr.status, "content")
                return Page(page.url, att["outcome"], tier="static", final_url=fr.final_url, http_status=fr.status)
            pdf = await pdf_content(fr.body, ocr=opts.ocr)
            if pdf.error:
                att["outcome"], att["error"] = "error", pdf.error
                return None
            att["outcome"] = "ok"
            warnings = ["pdf_truncated"] if fr.truncated else []
            if words(pdf.text) < 15 * max(1, pdf.pages) and not pdf.ocr_pages:
                warnings.append("pdf_little_text")
            meta = {"title": pdf.title, "pages": pdf.pages, "ocr_pages": pdf.ocr_pages, "warnings": warnings,
                    "doc_dates": {k: v for k, v in {"created": pdf.created, "modified": pdf.modified,
                                                    "last_modified": fr.headers.get("last-modified")}.items() if v}}
            if _validators(fr.headers):
                meta["validators"] = _validators(fr.headers)
            return Page(page.url, "ok", tier="static", final_url=fr.final_url, http_status=fr.status, kind="pdf",
                        body=pdf.text, content_type="application/pdf", meta=meta)
        # React's streamed segments are put where a browser's runtime would put them, before anything reads the page;
        # the cache keeps the resolved HTML.
        html, streamed = await asyncio.to_thread(resolve_streamed_html, fr.text)
        if streamed:
            att["streamed"] = streamed
            logger.info("v2 streamed html resolved", extra={"extra_fields": {
                "component": "v2_extract", "host": urlsplit(fr.final_url or page.url).hostname, **streamed}})
        analysis, verdict, state = await _judge_html(fr.final_url, fr.status, fr.headers, html, opts.gate)
        att["outcome"] = state
        if verdict.signals:
            att["signals"] = verdict.signals
        meta = {"gate": _verdict_meta(verdict)}
        if _validators(fr.headers):
            meta["validators"] = _validators(fr.headers)
        if streamed:
            meta["streamed"] = streamed     # this copy is already resolved: never refetched for being streamed
        candidate = Page(page.url, state, tier="static", final_url=fr.final_url, http_status=fr.status, kind="html",
                         body=html, content_type=fr.content_type, meta=meta,
                         analysis=analysis, warnings=["html_truncated"] if fr.truncated else [])
        if state == "ok" and redirected_home(page.url, fr.final_url):
            return _soft_404(candidate, att)
        if state == "ok" and looks_js_only(html, analysis.article_words):
            att["outcome"] = "js_only"
            candidate.warnings.append("javascript_only_page")
        elif state == "ok" and encoded_paragraphs(html) >= 2:
            # Its article text arrives encoded for the page's script to decode (TownNews BLOX newspapers): a model
            # given the static text "decodes" it into sentences the page never shows. The browser shows the text the
            # site's script reveals; the static copy is kept only if every other tier fails.
            att["outcome"], att["encoded_paragraphs"] = "encoded_text", encoded_paragraphs(html)
            candidate.warnings += ["javascript_only_page", "encoded_text"]
        return candidate

    async def _document(self, page: Page, fr: Any, dtype: str, att: Dict[str, Any]) -> Page:
        """An Excel, CSV or Word response converted to Markdown (documents.py). Final either way: no other tier
        reads office files better than the original bytes."""
        if fr.status is not None and fr.status >= 400:
            att["outcome"] = _state_for(fr.status, "content")
            return Page(page.url, att["outcome"], tier="static", final_url=fr.final_url, http_status=fr.status)
        res = await asyncio.to_thread(documents.convert, dtype, fr.body, fr.text, max_rows=get_settings().doc_max_rows)
        if res.error:
            att["outcome"], att["error"] = "error", res.error
            msg = res.error + (" (the download was cut at the size limit)" if fr.truncated else "")
            return Page(page.url, "error", tier="static", final_url=fr.final_url, http_status=fr.status,
                        error={"code": "document_unreadable", "message": msg})
        att["outcome"] = "ok"
        meta: Dict[str, Any] = {"doc_type": dtype, "title": res.title, "document": res.info,
                                "warnings": res.warnings + (["document_truncated"] if fr.truncated else []),
                                "doc_dates": {k: v for k, v in {"created": res.created, "modified": res.modified,
                                                                "last_modified": fr.headers.get("last-modified")}.items() if v}}
        if _validators(fr.headers):
            meta["validators"] = _validators(fr.headers)
        return Page(page.url, "ok", tier="static", final_url=fr.final_url, http_status=fr.status, kind="document",
                    body=res.markdown, content_type=fr.content_type or f"application/{dtype}", meta=meta,
                    warnings=list(meta["warnings"]))

    async def _browser(self, page: Page, opts: ExtractOpts) -> Optional[Page]:
        s = get_settings()
        if not s.browser_enabled or opts.render == "never" or self.ctx.registry.get("headless_playwright") is None:
            return None
        breq = ExtractRequestModel(provider="headless_playwright", urls=[page.url], options=ExtractOptions(
            include_html=True, format="text", timeout_ms=s.browser_timeout_ms, wait_until="load",
            wait_for_data_ms=s.browser_data_wait_ms or None, use_proxy=opts.use_proxy))
        started = time.perf_counter()
        out = await call_provider(self.ctx, "headless_playwright", "extract:web", self.client_id, self.request_id, self.trace,
                                  lambda adp: adp.extract(breq), cost_action="extract", label="browser")
        att: Dict[str, Any] = {"tier": "browser", "ms": int((time.perf_counter() - started) * 1000)}
        page.attempts.append(att)
        res = (out.value or [None])[0] if out.ok else None
        meta = (getattr(res, "provider_meta", None) or {}) if res is not None else {}
        html = meta.get("html") or ""
        status = (meta.get("raw") or {}).get("status")
        att["http_status"] = status
        if "data_settled" in (meta.get("raw") or {}):
            # Whether the page's own data requests had settled when it was read (false: read at the cap).
            att["data_settled"] = meta["raw"]["data_settled"]
        if not out.ok or not html:
            att["outcome"], att["error"] = "error", (out.error or meta.get("error") or "no_html")
            return None
        final_url = (meta.get("raw") or {}).get("final_url") or page.url
        # The rendering ran the page's scripts, consent dialogs among them; the page is read without them.
        html = await asyncio.to_thread(strip_consent, html)
        analysis, verdict, state = await _judge_html(final_url, status, {}, html, opts.gate)
        att["outcome"] = state
        got = Page(page.url, state, tier="browser", final_url=final_url, http_status=status, kind="html", body=html,
                   content_type="text/html", meta={"gate": _verdict_meta(verdict)}, analysis=analysis)
        if state == "ok" and redirected_home(page.url, final_url):
            return _soft_404(got, att)
        if state == "ok" and analysis.article_words < s.min_content_words and analysis.full_words < s.min_content_words:
            att["outcome"] = "thin"
            return None
        if state == "ok" and encoded_paragraphs(html) >= 2:
            att["outcome"] = "encoded_text"      # the site's script did not reveal the text (a metered paywall)
            return None
        return got

    async def _keenable(self, page: Page, tier: str, max_age_hours: Optional[float] = None) -> KeenableRead:
        """One Keenable fetch (``adapters/keenable.py``), recorded as an attempt with the bound sent
        (``max_age_hours``), how Keenable read the page (``read``) and ``stale``."""
        started = time.perf_counter()
        out = await call_provider(self.ctx, "keenable", "extract:web", self.client_id, self.request_id, self.trace,
                                  lambda adp: adp.fetch(page.url, max_age_hours=max_age_hours), cost_action="extract",
                                  label=tier)
        att: Dict[str, Any] = {"tier": tier, "ms": int((time.perf_counter() - started) * 1000)}
        if max_age_hours is not None:
            att["max_age_hours"] = max_age_hours
        page.attempts.append(att)
        data = out.value if out.ok and isinstance(out.value, dict) else {}
        usage = data.get("usage")
        sku = usage.get("sku") if isinstance(usage, dict) else None
        read = {"fetch.live": "live", "fetch": "index"}.get(str(sku))
        stale = data.get("stale") is True
        if read:
            att["read"] = read
        if stale:
            att["stale"] = True
        refused = not out.ok and (out.error in KEENABLE_REFUSALS or out.status in (401, 402))
        text = (data.get("content") or "").strip()
        if out.ok and redirected_home(page.url, data.get("url")):
            att["outcome"] = "redirected_home"   # the index holds the home page the link now leads to
            return KeenableRead(None, read, stale)
        if not out.ok or words(text) < get_settings().min_content_words:
            att["outcome"] = "error" if not out.ok else "thin"
            if out.error:
                att["error"] = out.error
            return KeenableRead(None, read, stale, refused)
        att["outcome"] = "ok"
        got = Page(page.url, "ok", tier=tier, final_url=data.get("url") or page.url, kind="markdown", body=text,
                   content_type="text/markdown",
                   meta={k: data.get(k) for k in ("title", "published_at", "author") if data.get(k)})
        got.read_live = read == "live" and not stale
        return KeenableRead(got, read, stale)

    async def _keenable_index(self, page: Page, opts: ExtractOpts) -> Optional[Page]:
        """Keenable's copy within the caller's ``max_age_s``: an indexed copy younger than it, or a live read
        (``keenable_max_age_hours``). The tier stays ``keenable_index`` whichever Keenable served (the attempt's
        ``read`` says), so an app comparing tiers between reads never sees a change because Keenable refreshed.

        - A copy within the bound carries ``age_max_s``; one Keenable marks ``stale`` (an older copy, because its fresh
          read failed) does not.
        - A bounded read that failed, stalled or came back thin after going live falls back to the indexed copy of any
          age (``max_age_hours: -1``, never a second live read), without ``age_max_s``: the answer before bounds were
          sent. Of 16 pages Keenable had answered, 4 failed live at their callers' bounds and all 4 had a copy
          (2026-12-08).
        - Without a ``max_age_s`` the read is unbounded, as Keenable chooses."""
        hours = keenable_max_age_hours(opts.max_age_s)
        first = await self._keenable(page, "keenable_index", hours)
        if hours is None:
            return first.page
        within = first.read == "index" and not first.stale     # an indexed copy younger than the bound
        if not within:
            page.keenable_went_live = True
        if first.page is not None:
            if not first.stale:
                first.page.age_max_s = hours * 3600
            return first.page
        if within or first.stale or first.refused:
            return None     # the indexed copy is the one just read, or Keenable was never reached
        logger.info("v2 keenable any-age fallback", extra={"extra_fields": {
            "component": "v2_extract", "request_id": self.request_id, "client_id": self.client_id,
            "host": urlsplit(page.url).hostname, "max_age_hours": hours,
            "first_outcome": page.attempts[-1].get("outcome"), "first_read": first.read}})
        return (await self._keenable(page, "keenable_index", -1)).page

    async def _paid(self, page: Page, pname: str) -> Optional[Page]:
        started = time.perf_counter()
        if pname == "tavily":
            treq = ExtractRequestModel(provider="tavily", urls=[page.url], options=ExtractOptions(format="markdown"))
            fn = lambda adp: adp.extract(treq)  # noqa: E731
            cost_req = treq.model_dump()
        elif pname == "jina":
            fn = lambda adp: adp.extract(page.url, format="markdown")  # noqa: E731
            cost_req = {"urls": [page.url]}
        else:
            ereq = ExtractRequestModel(provider=pname, urls=[page.url], options=ExtractOptions(format="markdown"))
            fn = lambda adp: adp.extract(ereq)  # noqa: E731
            cost_req = ereq.model_dump()
        out = await call_provider(self.ctx, pname, "extract:web", self.client_id, self.request_id, self.trace, fn,
                                  cost_action="extract", cost_req=cost_req, label="paid")
        att: Dict[str, Any] = {"tier": pname, "ms": int((time.perf_counter() - started) * 1000)}
        page.attempts.append(att)
        res = out.value[0] if out.ok and isinstance(out.value, list) and out.value else (out.value if out.ok else None)
        text = (getattr(res, "content", "") or "").strip() if res is not None else ""
        if not out.ok or getattr(res, "content_type", "") == "error":
            att["outcome"], att["error"] = "error", out.error or ((getattr(res, "provider_meta", None) or {}).get("error"))
            return None
        m = JINA_ERROR_RE.search(text[:2000])
        if m:
            code = int(m.group(1))
            att["outcome"], att["http_status"] = _state_for(code, "content"), code
            return Page(page.url, "not_found", tier=pname, http_status=code) if code in GONE_STATUSES else None
        if words(text) < get_settings().min_content_words:
            att["outcome"] = "thin"
            return None
        att["outcome"] = "ok"
        return Page(page.url, "ok", tier=pname, final_url=page.url, kind="markdown", body=text, content_type="text/markdown",
                    meta={"title": getattr(res, "title", None)} if getattr(res, "title", None) else {})

    # ------------------------------------------------------------------ orchestration

    async def fetch_page(self, url: str, opts: ExtractOpts) -> Page:
        page = Page(url, "error")
        max_age = opts.max_age_s if opts.max_age_s is not None else get_settings().default_cache_ttl_s
        cached = store.page_lookup(url)
        # A copy cached before streamed HTML was resolved at fetch time holds React's segments out of order, and its
        # derived results were computed from them: it is fetched again in full (a 304 would keep that body).
        unresolved = (cached is not None and cached.kind == "html" and "streamed" not in cached.meta
                      and needs_resolution(cached.body))
        # A static copy cached before script-encoded text was recognized (it was read as the page) goes to the
        # browser once; a copy cached since then carries the warning.
        unresolved = unresolved or (cached is not None and cached.kind == "html" and cached.tier == "static"
                                    and "encoded_text" not in (cached.meta.get("warnings") or [])
                                    and encoded_paragraphs(cached.body) >= 2)
        # A copy cached as gone whose body is a bot check the gate now recognizes (AWS WAF's challenge was cached as
        # not_found until 2026-10-26) is fetched again, so the page is not reported gone from it.
        unresolved = unresolved or (cached is not None and cached.kind == "html"
                                    and cached.meta.get("state") == "not_found"
                                    and bool(structural_block(cached.status, {}, cached.body)))
        # A request for a rendering is not answered with a copy the browser did not make: a
        # render "always" had come back as the static copy cached minutes before (2026-10-30).
        unresolved = unresolved or (cached is not None and opts.render == "always" and cached.tier != "browser")
        if cached is not None and max_age > 0 and cached.age_s <= max_age and not unresolved:
            store.page_touch(url)
            return _from_cache(cached)
        check = await asyncio.to_thread(validate_url, url)
        if not check.valid:
            if str(check.reason).startswith("dns_resolution_failed") and not opts.static_only:
                # A host that does not resolve: like curl's code 6, only Keenable's indexed copy can help.
                page.attempts.append({"tier": "static", "outcome": "error", "error": str(check.reason)[:200]})
                got = await self._keenable_index(page, opts)
                if got is not None:
                    got.attempts, got.fetched_at = page.attempts, int(time.time())
                    return got
                page.error = {"code": "host_unresolvable", "message": str(check.reason)}
                return page
            page.error = {"code": "host_unresolvable" if str(check.reason).startswith("dns_resolution_failed")
                          else "url_not_allowed", "message": str(check.reason)}
            return page
        # A stale copy from the static tier can be revalidated: a 304 costs no transfer, no parsing and no model call.
        validators = (cached.meta.get("validators") if cached is not None and cached.tier == "static"
                      and opts.render != "always" and not unresolved else None)
        deadline = opts.deadline_s or get_settings().item_deadline_s
        try:
            async with asyncio.timeout(deadline):
                result = await self._run_tiers(page, opts, validators)
        except TimeoutError:
            if page.running:
                page.attempts.append({"tier": page.running, "outcome": "deadline_exceeded"})
            best = page.fallback
            if best is None:
                first_error = next((a.get("error") for a in page.attempts if a.get("error")), None)
                page.error = {"code": "deadline_exceeded", "message": f"no tier finished within {deadline:.0f}s",
                              **({"first_error": first_error} if first_error else {})}
                return page
            # What the earlier tiers found (a blocked page, JavaScript-only text) is the answer; only what the
            # unfinished tier might have found is lost. Ballotpedia's challenge came back deadline_exceeded while
            # Keenable's index lookups timed out, though the static tier had already seen it blocked.
            best = _as_read(best)
            best.attempts, best.fetched_at = page.attempts, int(time.time())
            best.warnings.append("deadline_exceeded")
            if best.state != "ok":
                best.error = best.error or {"code": best.state, "http_status": best.http_status,
                                            "message": f"the remaining tiers did not finish within {deadline:.0f}s"}
            return best
        if result.state == "not_modified" and cached is not None:
            hit = _from_cache(cached)
            meta = {**cached.meta, "validators": result.meta.get("validators") or validators}
            new_at = store.page_revalidated(url, cached.fetched_at, meta)
            hit.meta, hit.revalidated, hit.attempts = meta, True, page.attempts
            hit.fetched_at = new_at or int(time.time())
            return hit
        result.attempts = page.attempts
        result.fetched_at = int(time.time())
        if result.state in ("ok", "not_found") and result.tier not in UNCACHEABLE_TIERS and result.kind:
            meta = dict(result.meta)
            meta["state"] = result.state
            if result.warnings:
                meta["warnings"] = result.warnings
            if result.state == "not_found" and result.error:
                meta["error"] = result.error    # why a 200 page counts as gone (a redirect to the home page)
            try:
                row = store.CachedPage(url=url, final_url=result.final_url, status=result.http_status,
                                       tier=result.tier or "static", kind=result.kind, content_type=result.content_type,
                                       body=result.body, meta=meta, fetched_at=result.fetched_at,
                                       content_hash=await asyncio.to_thread(content_hash, result))
                store.page_put(row)
                result.derived, result.content_since = row.derived, row.content_since
            except Exception as e:  # the cache is an optimization; never fail the request on it
                logger.warning("v2 cache write failed", extra={"extra_fields": {"component": "v2_extract",
                                                                               "error": repr(e)[:200]}})
        return result

    async def _run_tiers(self, page: Page, opts: ExtractOpts, validators: Optional[Dict[str, str]] = None) -> Page:
        allow_paid = opts.paid_fallback if opts.paid_fallback is not None else self.client.allow_paid_fallback
        weak: Optional[Page] = None           # JS-only static content, used if nothing better arrives
        last_block: Optional[Page] = None     # the most informative non-ok answer
        if filehosts.direct_url(page.url):
            # A file-sharing link: only the static tier fetches the file; every other tier can only read its viewer.
            st = await self._static(page, opts, validators)
            if st is not None:
                return st
            first_error = next((a.get("error") for a in page.attempts if a.get("error")), None)
            page.error = {"code": "file_unavailable", "message": "the shared file could not be downloaded",
                          **({"first_error": first_error} if first_error else {})}
            return page
        if opts.render == "always":
            page.running = "browser"
            got = await self._browser(page, opts)
            if got is not None and got.state in ("ok", "not_found"):
                return got
            last_block = page.fallback = got or last_block
        page.running = "static"
        st = await self._static(page, opts, validators)
        if st is not None and st.state == "not_modified":
            return st
        code: Optional[str] = None
        if st is not None:
            code = (st.error or {}).get("code") if st.state == "error" else None
            if code in ("robots_disallowed", "ssrf_blocked", "unsupported_content", "document_unreadable"):
                return st
            if code in UNREACHABLE_CURL_CODES.values():
                page.running, page.fallback = "keenable_index", st
                got = await self._keenable_index(page, opts)
                return got if got is not None else st
            if st.state == "ok" and "javascript_only_page" not in st.warnings:
                return st
            if st.state == "not_found":
                return st
            if st.state == "ok":
                weak = st
            else:
                last_block = st
            page.fallback = weak or last_block
        if opts.static_only:
            if weak is not None:
                return _as_read(weak)
            if last_block is not None:
                last_block.error = last_block.error or {"code": last_block.state, "message": "static fetch only",
                                                        "http_status": last_block.http_status}
                return last_block
            page.error = {"code": "fetch_failed", "message": "static fetch failed"}
            return page
        order: List[str] = []
        if weak is not None:
            order = ["browser", "keenable_index", "keenable_live"]
        else:
            order = ["keenable_index", "keenable_live", "browser"]
        if opts.render == "always" or code == "host_unreachable":
            order = [t for t in order if t != "browser"]
        if allow_paid and weak is None:
            order += get_settings().paid_extract_chain
        for tier in order:
            page.running = tier
            if tier == "browser":
                got = await self._browser(page, opts)
            elif tier == "keenable_index":
                got = await self._keenable_index(page, opts)
            elif tier == "keenable_live":
                if page.keenable_went_live:
                    continue            # the bounded read already read the page live, or tried to
                got = (await self._keenable(page, "keenable_live", 0)).page
                hours = keenable_max_age_hours(opts.max_age_s)
                if got is not None and got.read_live and hours is not None:
                    got.age_max_s = hours * 3600
            else:
                got = await self._paid(page, tier)
            if got is None:
                continue
            if got.state in ("ok", "not_found"):
                return got
            last_block = got
            page.fallback = weak or last_block
        if weak is not None:
            return _as_read(weak)
        if last_block is not None:
            last_block.error = last_block.error or {"code": last_block.state, "message": "every tier failed",
                                                    "http_status": last_block.http_status}
            return last_block
        first_error = next((a.get("error") for a in page.attempts if a.get("error")), None)
        page.error = {"code": "fetch_failed", "message": "every tier failed",
                      **({"first_error": first_error} if first_error else {})}
        return page

    # ------------------------------------------------------------------ content

    async def shape(self, page: Page, opts: ExtractOpts, *, include_content: bool = True) -> Dict[str, Any]:
        now = int(time.time())
        cache: Dict[str, Any] = {"hit": page.cache_hit, "age_s": max(0, now - page.fetched_at) if page.fetched_at else None}
        if page.tier in UNCACHEABLE_TIERS and page.state == "ok":
            # Keenable's copy: its age is known only when Keenable read the page live for this request; otherwise
            # ``age_max_s`` bounds it when it is within the caller's max_age_s, and nothing does when it is not.
            cache["age_s"] = 0 if page.read_live else None
            if page.age_max_s is not None:
                cache["age_max_s"] = page.age_max_s
        if page.revalidated:
            cache["revalidated"] = True
        if page.content_since:
            cache["content_since"] = page.content_since
        item: Dict[str, Any] = {
            "url": page.url, "final_url": page.final_url, "status": page.state, "http_status": page.http_status,
            "tier": page.tier, "cache": cache,
        }
        if page.attempts:
            item["attempts"] = page.attempts
        if page.error:
            item["error"] = page.error
        warnings = list(page.warnings)
        gate = page.meta.get("gate")
        if page.state != "ok":
            if gate:
                item["quality"] = {"gate": gate}
            if page.kind == "html" and page.body:
                a = await analysis_of(page)
                item["title"] = a.title
            if warnings:
                item["warnings"] = warnings
            return item
        fmt = opts.format
        content, mode_used, reason = "", None, None
        quality: Dict[str, Any] = {}
        dates = await page_dates(page)
        if dates:
            for name, key in (("published", "published_at"), ("modified", "modified_at")):
                if dates.get(name):
                    item[key] = dates[name]["value"]
            item["dates"] = dates
        if page.kind == "html":
            a = await analysis_of(page)
            item.update({k: v for k, v in {"title": a.title, "author": a.author,
                                           "site_name": a.site_name, "language": a.language}.items() if v})
            if public_structured(a.structured):
                item["structured"] = public_structured(a.structured)
            found = await asyncio.to_thread(attachments, page.body, page.final_url or page.url)
            if found:
                item["attachments"] = found
            quality.update({"kept_ratio": round(a.kept_ratio, 3), "article_words": a.article_words, "full_words": a.full_words})
            if gate:
                quality["gate"] = gate
            mode = opts.mode
            if mode == "compact":
                purpose = opts.purpose or self.client.purpose
                key = f"compact:{fmt}:{hashlib.sha1((purpose or '').encode()).hexdigest()[:10]}"
                content = page.derived.get(key) or ""
                if not content and include_content:
                    content = await compact_output(page.body, page.final_url or page.url, purpose, fmt) or ""
                    if content:
                        self._remember(page, key, content)
                if content:
                    mode_used = "compact"
                else:
                    warnings.append("compact_unavailable")
                    mode = "auto"
            if mode == "article":
                content, mode_used = article_output(a, fmt), "article"
            elif mode == "full":
                content, mode_used = full_output(a, fmt), "full"
            elif mode == "auto":
                mode_used, reason, p = await self._auto_mode(page, a)
                if p is not None:
                    quality["complete_p"] = round(p, 3)
                content = article_output(a, fmt) if mode_used == "article" else full_output(a, fmt)
        elif page.kind == "xml":  # a feed or sitemap fetched directly: returned as served (/v2/discover parses it)
            content, mode_used = page.body, "xml"
        elif page.kind == "document":  # Excel, CSV or Word converted to Markdown (documents.py)
            content = page.body if fmt == "markdown" else documents.markdown_to_plain(page.body)
            mode_used = "document"
            if page.meta.get("title"):
                item["title"] = page.meta["title"]
            item["document"] = {"type": page.meta.get("doc_type"), **(page.meta.get("document") or {})}
            item["language"] = detect_language(content[:2000]) if content.strip() else None
        elif page.kind == "pdf":
            content, mode_used = page.body, "pdf"
            item["title"] = page.meta.get("title")
            item["pdf"] = {"pages": page.meta.get("pages"), "ocr_pages": page.meta.get("ocr_pages") or []}
            item["language"] = detect_language(content[:2000]) if content else None
        else:  # provider Markdown
            content, mode_used = strip_data_uris(page.body), "provider"
            for k in ("title", "author"):
                if page.meta.get(k):
                    item[k] = page.meta[k]
            if opts.mode == "article":
                # The copy may be the whole page (28/22 News' video page held 50 other videos' summaries): the
                # article is chosen from it as from an HTML page's text.
                article = await asyncio.to_thread(provider_article, content, page.meta.get("title"),
                                                  item.get("published_at"), page.meta.get("author"))
                if article:
                    full_words = words(content)
                    content, mode_used = article, "article"
                    aw = words(article)
                    quality.update({"kept_ratio": round(aw / full_words, 3) if full_words else 1.0,
                                    "article_words": aw, "full_words": full_words})
                else:
                    logger.info("v2 provider markdown holds no article", extra={"extra_fields": {
                        "component": "v2_extract", "request_id": self.request_id, "url": page.url, "tier": page.tier,
                        "words": words(content)}})
            if fmt == "text":
                content = markdown_to_text(content)
            item["language"] = detect_language(content[:2000]) if content else None
            if page.tier in UNCACHEABLE_TIERS and opts.mode in ("article", "full", "compact") and mode_used != "article":
                warnings.append("mode_not_applicable_to_provider_markdown")
        if opts.schema and page.kind != "xml":
            item["data"] = await self._fields(page, opts, content, item, mode_used)
        if opts.archive:
            item["snapshot"] = await self._archive(page, opts, item)
            if item["snapshot"].get("skipped"):
                warnings.append(f"not_archived:{item['snapshot']['skipped']}")
        item["content_mode"] = mode_used
        if reason:
            quality["mode_reason"] = reason
        if quality:
            item["quality"] = quality
        item["content_type"] = ("application/xml" if mode_used == "xml" else
                                "text/markdown" if fmt == "markdown" else "text/plain")
        item["words"] = words(content)
        if opts.max_chars and len(content) > opts.max_chars:
            content = content[:opts.max_chars]
            item["truncated"] = True
        if include_content:
            item["content"] = content
        if warnings:
            item["warnings"] = list(dict.fromkeys(warnings))
        return item

    async def _fields(self, page: Page, opts: ExtractOpts, content: str, item: Dict[str, Any],
                      mode_used: Optional[str]) -> Dict[str, Any]:
        """The caller's schema answered from the content this request returns (its mode), cached with the page.
        Every result names the fields version that produced it; a cached answer always has the current one, because
        the version is part of its key."""
        model = opts.schema_model or get_settings().fields_model
        key = fields.schema_key(opts.schema, opts.instructions, model, mode_used)
        hit = page.derived.get(key)
        # A copy the page cache does not keep (Keenable's) is answered from a cache of answers by the text they were
        # read from: re-asked on every read, the model worded 12 of a Spectrum product's fields differently on an
        # identical copy, which monitor reported as changes, and each read was paid for (2026-10-26). The hash covers
        # everything the answer is read from: the text, the title and the publication date (relative dates' anchor).
        text_hash = (hashlib.sha256("\x00".join(str(v or "") for v in (
            content, item.get("title"), item.get("site_name"), item.get("published_at"))).encode("utf-8")).hexdigest()[:32]
                     if page.tier in UNCACHEABLE_TIERS else None)
        if not isinstance(hit, dict) and text_hash:
            try:
                hit = store.derived_get(page.url, key, text_hash)
            except Exception as e:  # the cache is an optimization; never fail the request on it
                logger.warning("v2 derived cache read failed", extra={"extra_fields": {
                    "component": "v2_extract", "request_id": self.request_id, "error": repr(e)[:200]}})
        if isinstance(hit, dict):
            return {**fields.with_field_evidence(hit, opts.field_evidence), "fields_version": fields.FIELDS_VERSION,
                    "cached": True}
        structured = page.analysis.structured if page.kind == "html" and page.analysis is not None else {}
        if page.kind == "html" and not structured:
            structured = (await analysis_of(page)).structured
        anchor = fields.anchor_for(item.get("published_at"), page.content_since or page.fetched_at)
        # The page's full title: trafilatura's drops the site name ("... | Marriott Bonvoy"), which can be the very
        # subject every entry shares.
        titles = [t for t in (title_of(page.body) if page.kind == "html" and page.body else None,
                              item.get("title"), item.get("site_name")) if t]
        title = " | ".join(t for i, t in enumerate(titles)
                           if not any(fields.norm(t) in fields.norm(o) for j, o in enumerate(titles) if j < i))
        res = await fields.extract_fields(content, url=page.final_url or page.url, title=title or None,
                                          structured=structured, schema=opts.schema, instructions=opts.instructions,
                                          model=model, anchor=anchor)
        data = res.as_dict()
        logger.info("v2 fields", extra={"extra_fields": {
            "component": "v2_fields", "request_id": self.request_id, "client_id": self.client_id,
            "url": (page.final_url or page.url)[:300], "source": res.source, "model": res.model, "chunks": res.chunks,
            "missing": len(res.missing), "rejected": len(res.rejected), "failed_chunks": res.failed_chunks,
            "truncated_chunks": res.truncated_chunks, "fields_version": fields.FIELDS_VERSION,
            "error": res.error}})
        # A partial answer (part of the page unanswered) is returned but not cached: the next call reads it again.
        # The cached answer keeps the field evidence, so a later caller asking for it is served from the cache too.
        if res.error is None and not res.partial:
            self._remember(page, key, data)
            if text_hash:
                try:
                    store.derived_put(page.url, key, text_hash, data)
                except Exception as e:
                    logger.warning("v2 derived cache write failed", extra={"extra_fields": {
                        "component": "v2_extract", "request_id": self.request_id, "error": repr(e)[:200]}})
        return {**fields.with_field_evidence(data, opts.field_evidence), "fields_version": fields.FIELDS_VERSION,
                "cached": False}

    async def _archive(self, page: Page, opts: ExtractOpts, item: Dict[str, Any]) -> Dict[str, Any]:
        """Keep this version of the page in the client's history (snapshots.py): the current snapshot is extended
        when the visible content is unchanged, otherwise a new one is taken. Only copies the gateway fetched itself
        are kept (Keenable's storage terms are unpublished, as for the page cache)."""
        s = get_settings()
        if page.tier in UNCACHEABLE_TIERS:
            return {"skipped": "provider_copy"}
        if not page.body:
            return {"skipped": "empty"}
        if len(page.body) > s.snapshot_max_body_bytes:
            return {"skipped": "too_large"}
        days = opts.archive_days or s.snapshot_default_days
        chash = content_hash(page)
        try:
            ref = snapshots.touch(self.client_id, page.url, chash, days)
            if ref is None:
                body_hash, packed, raw_bytes = await asyncio.to_thread(snapshots.pack, page.body)
                ref = snapshots.save(self.client_id, url=page.url, final_url=page.final_url, kind=page.kind,
                                     content_type=page.content_type, http_status=page.http_status, tier=page.tier,
                                     title=item.get("title"), published_at=item.get("published_at"),
                                     fetched_at=page.fetched_at or int(time.time()), content_hash=chash,
                                     body_hash=body_hash, packed=packed, raw_bytes=raw_bytes, days=days)
        except snapshots.ArchiveFull as e:
            logger.warning("v2 snapshot refused", extra={"extra_fields": {
                "component": "v2_snapshots", "request_id": self.request_id, "client_id": self.client_id,
                "url": page.url[:300], "reason": str(e)}})
            return {"skipped": str(e)}
        except Exception:
            logger.exception("v2 snapshot failed", extra={"extra_fields": {
                "component": "v2_snapshots", "request_id": self.request_id, "url": page.url[:300]}})
            return {"skipped": "archive_error"}
        return ref

    async def _follow_attachments(self, item: Dict[str, Any], opts: ExtractOpts, include_content: bool) -> None:
        """Extract the first ``follow_attachments`` document links (optionally those matching ``attachment_match``)
        and nest each result under its attachment as ``item``."""
        rx = re.compile(opts.attachment_match, re.I) if opts.attachment_match else None
        picked = [a for a in item["attachments"] if not rx or rx.search(f"{a['url']} {a.get('text') or ''}")]
        sub = ExtractOpts(**{**opts.__dict__, "follow_attachments": 0, "render": "never"})
        for att in picked[:opts.follow_attachments]:
            page = await self.fetch_page(att["url"], sub)
            att["item"] = await self.shape(page, sub, include_content=include_content)
            logger.info("v2 attachment", extra={"extra_fields": {
                "component": "v2_extract", "request_id": self.request_id, "parent": item.get("url", "")[:300],
                "url": att["url"][:300], "status": att["item"].get("status"), "kind": page.kind}})

    async def _auto_mode(self, page: Page, a: HtmlAnalysis):
        """E6/E8: main content unless it kept under 20% of the page, or the decision model doubts it is complete."""
        s = get_settings()
        if not a.article_text and not a.article_md:
            return "full", "no_main_content", None
        if a.kept_ratio < s.kept_ratio_threshold:
            return "full", "low_kept_ratio", None
        if a.kept_ratio >= s.completeness_check_below:
            return "article", "kept_ratio", None
        p = page.derived.get("complete_p")
        if p is None:
            p = await extraction_complete(page.final_url or page.url, a.article_text or a.article_md, a.full_text)
            if p is not None:
                self._remember(page, "complete_p", p)
        if p is not None and p < 0.5:
            return "full", "model_incomplete", p
        return "article", "model_complete" if p is not None else "kept_ratio_unchecked", p

    def _remember(self, page: Page, name: str, value: Any) -> None:
        page.derived[name] = value
        if page.tier in UNCACHEABLE_TIERS or not page.fetched_at:
            return
        try:
            store.page_set_derived(page.url, page.fetched_at, name, value)
        except Exception as e:
            logger.debug("derived cache write failed: %r", e)

    async def extract_many(self, urls: List[str], opts: ExtractOpts, *, include_content: bool = True):
        """(pages, items) in request order; duplicate URLs are fetched once."""
        sem = asyncio.Semaphore(max(1, get_settings().per_request_concurrency))
        unique: Dict[str, str] = {}
        for u in urls:
            unique.setdefault(store.url_key(u), u)

        async def one(u: str):
            async with sem:
                started = time.perf_counter()
                try:
                    page = await self.fetch_page(u, opts)
                    item = await self.shape(page, opts, include_content=include_content)
                    if opts.follow_attachments and item.get("attachments"):
                        await self._follow_attachments(item, opts, include_content)
                except Exception as e:  # one bad page never fails the batch
                    logger.exception("v2 extract item failed", extra={"extra_fields": {
                        "component": "v2_extract", "request_id": self.request_id, "url": u[:300]}})
                    page = Page(u, "error", error={"code": "internal_error", "message": f"{type(e).__name__}"})
                    item = {"url": u, "status": "error", "error": page.error}
                item["ms"] = int((time.perf_counter() - started) * 1000)
                logger.info("v2 extract item", extra={"extra_fields": {
                    "component": "v2_extract", "request_id": self.request_id, "client_id": self.client_id,
                    "host": (store.url_key(u).split("/")[2] if "//" in u else ""), "status": item.get("status"),
                    "http_status": item.get("http_status"), "tier": item.get("tier"), "cache_hit": page.cache_hit,
                    "revalidated": page.revalidated, "age_max_s": (item.get("cache") or {}).get("age_max_s"),
                    "content_mode": item.get("content_mode"), "words": item.get("words"), "ms": item["ms"],
                    "tiers_tried": [a.get("tier") for a in page.attempts]}})
                return page, item

        done = await asyncio.gather(*(one(u) for u in unique.values()))
        by_key = {store.url_key(u): r for u, r in zip(unique.values(), done)}
        pages, items = [], []
        for u in urls:
            page, item = by_key[store.url_key(u)]
            pages.append(page)
            items.append(item if item.get("url") == u else {**item, "url": u})
        return pages, items


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def markdown_to_text(md: str) -> str:
    t = _MD_LINK.sub(r"\1", md or "")
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"\1", t)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)
    t = re.sub(r"`{1,3}", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()
