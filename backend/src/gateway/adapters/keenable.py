"""Keenable: independent web index with search and page fetch (https://docs.keenable.ai).

The primary general search engine of v2 (docs/design/07_V2_API.md, "Provider chains").

Query translation (E2, rule set v1):
- the query string passes through unchanged; Keenable handles quotes and OR itself, and rewriting lowered relevance
- a single ``site:`` operator (or a single ``include_domains`` entry) is lifted into the ``site`` parameter
  for on-site precision; a path-scoped ``site:host/path`` stays inline
- several domains (``include_domains`` entries, or ``site:`` operators naming hosts) are searched one ``site`` at a
  time, at most ``FANOUT_MAX_SITES``, and the answers interleaved by rank: Keenable takes one ``site``, and the whole
  web filtered afterwards to a list of agency and trade-press domains came back empty
- ``freshness_days`` becomes ``published_after: "<n>d"``; windows of 180 days or more are back-filled without the
  date filter when too few results return, because Keenable applies the filter strictly and drops undated pages
- results on ``cards.keenable.ai`` (Keenable's own synthetic profile pages) are dropped

Limits: 10 requests per second per organization (HTTP 429 above it); 100,000 requests a month free, one credit per
search or fetch. Storage and caching terms are unpublished, so results are marked not cacheable.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from gateway.adapters.base import AdapterConfig, BaseAdapter, ProviderError
from gateway.models.models import ExtractRequestModel, ExtractResult, SearchRequestModel, SearchResult

logger = logging.getLogger(__name__)

SITE_RE = re.compile(r"(?<![^\s(])site:([^\s)]+)", re.I)     # also inside a group: "(site:a OR site:b)"
# What is left of a query whose site: operators were lifted out: "(site:a OR site:b) x" leaves "( OR ) x".
EMPTY_GROUP_RE = re.compile(r"\(\s*(?:(?:OR|AND)\s*)*\)|^\s*(?:OR|AND)\b|\b(?:OR|AND)\s*$")
FANOUT_MAX_SITES = 8
CARD_HOST = "cards.keenable.ai"
LONG_WINDOW_DAYS = 180
BACKFILL_MIN_RESULTS = 5
_RIGHTS = {"cache_ok": False, "display_ok": True, "tos_version": "keenable-unpublished"}
# Fetch error codes about the page, not about Keenable or the key (docs.keenable.ai/errors).
PAGE_ERROR_CODES = {"target_blocked", "page_not_found", "not_stored", "target_paywalled", "content_not_extracted",
                    "target_wrong_page", "target_http_error", "target_rate_limited", "target_unreachable",
                    "target_timeout"}


class KeenablePageError(ProviderError):
    """Keenable could not read this page (blocked, gone, unreachable, no indexed copy). It says nothing about
    Keenable's health, so it never counts toward the provider's circuit breaker (``request_level``): bounded reads go
    live often, and five such pages in a row would otherwise close Keenable search to every client for 30 s."""
    request_level = True


def _json(r: Any) -> Optional[Dict[str, Any]]:
    try:
        body = r.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _host(url: str) -> str:
    return url.split("/")[2] if "//" in url else url[:100]


def _fetch_error(status: int, err: Optional[Dict[str, Any]], text: str) -> ProviderError:
    err = err or {}
    code = str(err.get("code") or "")
    message = f"keenable fetch error: {code or status}: {str(err.get('message') or text)[:300]}"
    if code in PAGE_ERROR_CODES or err.get("type") == "target_error":
        return KeenablePageError(status, message, provider="keenable")
    return ProviderError(status, message, provider="keenable")


def translate_query(query: str, *, include_domains: Optional[List[str]] = None,
                    freshness_days: Optional[int] = None) -> Tuple[Dict[str, Any], List[str]]:
    """Return Keenable request fields for a gateway query, and the translation rules applied. Several sites come
    back as ``sites``, to be searched one at a time."""
    rules: List[str] = []
    out: Dict[str, Any] = {}
    sites = SITE_RE.findall(query or "")
    include = [d for d in (include_domains or []) if d]
    text = query or ""
    hosts = [re.sub(r"^https?://", "", s.strip("()\"'")).rstrip("/") for s in sites]
    if len(sites) == 1:
        if "/" not in hosts[0]:
            out["site"] = hosts[0]
            text = SITE_RE.sub("", text)
            rules.append("site_param")
        else:
            rules.append("path_site_inline")
    elif len(sites) > 1:
        if all(h and "/" not in h for h in hosts):
            out["sites"] = list(dict.fromkeys(h.lower() for h in hosts))
            text = EMPTY_GROUP_RE.sub(" ", SITE_RE.sub("", text))
            rules.append("multi_site_fanout")
        else:
            rules.append("multi_site_inline")
    elif len(include) == 1:
        out["site"] = include[0]
        rules.append("include_domain_param")
    elif len(include) > 1:
        out["sites"] = list(dict.fromkeys(d.lower().strip() for d in include))
        rules.append("include_domains_fanout")
    if len(out.get("sites") or []) > FANOUT_MAX_SITES:
        out["sites"] = out["sites"][:FANOUT_MAX_SITES]
        rules.append(f"fanout_capped_at_{FANOUT_MAX_SITES}")
    if freshness_days:
        out["published_after"] = f"{int(freshness_days)}d"
        rules.append("freshness_published_after")
    out["query"] = re.sub(r"\s+", " ", text).strip() or (query or "").strip()
    return out, rules


class KeenableAdapter(BaseAdapter):
    name = "keenable"
    base_url = "https://api.keenable.ai"
    # Stay under the organization's 10 requests per second.
    MIN_INTERVAL_S = 0.125

    def __init__(self, api_key: Optional[str] = None, *, mode: Optional[str] = None):
        super().__init__(AdapterConfig(name=self.name, api_key=api_key or os.environ.get("KEENABLE_API_KEY"),
                                       timeout=float(os.environ.get("KEENABLE_TIMEOUT_S", "30")), max_retries=2,
                                       base_backoff=1.0))
        # pro and realtime ranked equally in E2; realtime was slightly faster.
        self.mode = (mode or os.environ.get("KEENABLE_SEARCH_MODE", "realtime")).strip().lower()
        self._pace_lock = asyncio.Lock()
        self._last_call = 0.0
        logger.info("KeenableAdapter ready: key=%s mode=%s", "set" if self.config.api_key else "missing", self.mode)

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:web", "search:news", "extract:web"],
            "filters_supported": ["include_domains", "freshness_days"],
            "options_supported": ["max_results"],
        }

    def _headers(self) -> Dict[str, str]:
        if not self.config.api_key:
            raise ProviderError(500, "KEENABLE_API_KEY not configured", provider=self.name)
        return {"X-API-Key": self.config.api_key, "Content-Type": "application/json"}

    async def _paced(self, method: str, path: str, *, retry_timeouts: bool = True, **kw: Any):
        async with self._pace_lock:
            wait = self._last_call + self.MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()
        return await self._request_with_retry(method, f"{self.base_url}{path}", headers=self._headers(),
                                              non_retryable_codes=(400, 401, 402, 403, 404, 422),
                                              retry_timeouts=retry_timeouts, **kw)

    async def raw_search(self, query: str, *, site: Optional[str] = None, published_after: Optional[str] = None,
                         max_results: int = 10, mode: Optional[str] = None) -> List[Dict[str, Any]]:
        body: Dict[str, Any] = {"query": query, "mode": mode or self.mode, "max_results": max(1, min(50, int(max_results)))}
        if site:
            body["site"] = site
        if published_after:
            body["published_after"] = published_after
        r = await self._paced("POST", "/v1/search", json=body)
        if r.status_code >= 400:
            raise ProviderError(r.status_code, f"keenable search error: {r.text[:300]}", provider=self.name)
        results = (r.json() or {}).get("results") or []
        return [x for x in results if CARD_HOST not in (x.get("url") or "")]

    async def search(self, req: SearchRequestModel, *, mode: Optional[str] = None) -> List[SearchResult]:
        filters = req.filters
        max_results = (req.options.max_results if req.options and req.options.max_results else 10)
        fresh = filters.freshness_days if filters else None
        fields, rules = translate_query(req.query, include_domains=filters.include_domains if filters else None,
                                        freshness_days=fresh)
        if fields.get("sites"):
            raw = await self._fanout(fields, fields["sites"], fresh, max_results, mode, rules)
        else:
            raw = await self._one_site(fields, fields.get("site"), fresh, max_results, mode, rules)
        out: List[SearchResult] = []
        for it in raw[:max_results]:
            out.append(SearchResult(
                url=it.get("url"), title=it.get("title"),
                snippet=it.get("snippet") or it.get("description"),
                published_at=it.get("published_at"), result_type="news" if (req.operation or "") == "search:news" else "web",
                source="keenable", rights=dict(_RIGHTS),
                provider_meta={"description": it.get("description"), "acquired_at": it.get("acquired_at"),
                               "translation": rules, "mode": mode or self.mode},
            ))
        return out

    async def _one_site(self, fields: Dict[str, Any], site: Optional[str], fresh: Optional[int], max_results: int,
                        mode: Optional[str], rules: List[str]) -> List[Dict[str, Any]]:
        raw = await self.raw_search(fields["query"], site=site, published_after=fields.get("published_after"),
                                    max_results=max_results, mode=mode)
        if fresh and int(fresh) >= LONG_WINDOW_DAYS and len(raw) < BACKFILL_MIN_RESULTS:
            # Strict publish-date filtering drops undated evidence pages; back-fill without it (E2).
            extra = await self.raw_search(fields["query"], site=site, max_results=max_results, mode=mode)
            seen = {x.get("url") for x in raw}
            raw += [x for x in extra if x.get("url") not in seen]
            if "long_window_backfill" not in rules:
                rules.append("long_window_backfill")
        return raw

    async def _fanout(self, fields: Dict[str, Any], sites: List[str], fresh: Optional[int], max_results: int,
                      mode: Optional[str], rules: List[str]) -> List[Dict[str, Any]]:
        """One search per site, interleaved by rank (each site's first result, then each one's second ...), so no
        site crowds the others out. A site whose search fails is skipped; when every one fails, the first error is
        raised."""
        answers = await asyncio.gather(*(self._one_site(fields, s, fresh, max_results, mode, rules) for s in sites),
                                       return_exceptions=True)
        lists = [a for a in answers if not isinstance(a, BaseException)]
        if not lists:
            raise next(a for a in answers if isinstance(a, BaseException))
        failed = len(answers) - len(lists)
        if failed:
            rules.append(f"fanout_sites_failed:{failed}")
        merged: List[Dict[str, Any]] = []
        seen: set = set()
        for rank in range(max((len(x) for x in lists), default=0)):
            for x in lists:
                if rank < len(x) and x[rank].get("url") not in seen:
                    seen.add(x[rank].get("url"))
                    merged.append(x[rank])
        return merged

    async def fetch(self, url: str, *, live: bool = False, max_age_hours: Optional[float] = None,
                    max_chars: int = 50000) -> Dict[str, Any]:
        """One page from Keenable as Markdown (``POST /v1/fetch``), with ``usage`` (``sku``: ``fetch`` for the indexed
        copy, ``fetch.live`` for a live read) and, when ``max_age_hours`` is sent, ``stale``.

        ``max_age_hours`` (Keenable's ``retrieval.max_age_hours``): None takes a usable indexed copy of any age, or a
        live read when there is none; ``0`` always reads live (``live=True`` is the same); ``-1`` reads only the indexed
        copy (404 ``not_stored`` without one); otherwise an indexed copy younger than that many hours, or a live read.
        ``stale: true`` is an older indexed copy Keenable returned because the fresh read failed. The deprecated
        ``GET /v1/fetch`` refuses ``max_age_hours`` (400 ``unknown_parameter``, 2026-12-08).

        A page that fails raises ``KeenablePageError`` with its status. A fetch that times out is not retried: Keenable
        stalls on the page again. Its live fetch timed out 3 of 3 attempts on Ballotpedia's AWS WAF challenge, about
        97 s, past v2's 90 s item deadline (2026-10-26), and an index lookup of a page it does not hold took 60.7 s to
        answer "Upstream forbidden" on ksn.com (2026-10-30)."""
        hours = 0 if live else max_age_hours
        body: Dict[str, Any] = {"urls": [url], "content": {"max_chars": int(max_chars)}}
        if hours is not None:
            body["retrieval"] = {"max_age_hours": hours}
        started = time.perf_counter()
        try:
            r = await self._paced("POST", "/v1/fetch", json=body, retry_timeouts=False)
            if r.status_code >= 400:       # the whole call failed (a one-URL call carries its page's 400-403 here)
                raise _fetch_error(r.status_code, _json(r), r.text)
            data = _json(r) or {}
            page = ((data.get("results") or [None])[0]) if isinstance(data.get("results"), list) else None
            if not isinstance(page, dict):
                raise ProviderError(502, f"keenable fetch error: no result in {r.text[:200]}", provider=self.name)
            if isinstance(page.get("error"), dict):
                err = page["error"]
                raise _fetch_error(int(err.get("status") or 502), err, "")
        except ProviderError as e:
            logger.info("keenable fetch", extra={"extra_fields": {
                "component": "keenable", "host": _host(url), "max_age_hours": hours, "status": e.status_code,
                "error": str(e)[:200], "ms": int((time.perf_counter() - started) * 1000)}})
            raise
        logger.info("keenable fetch", extra={"extra_fields": {
            "component": "keenable", "host": _host(url), "max_age_hours": hours, "status": 200,
            "sku": (page.get("usage") or {}).get("sku"), "stale": page.get("stale"),
            "chars": len(page.get("content") or ""), "ms": int((time.perf_counter() - started) * 1000)}})
        return page

    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        """Indexed copy first, then a live fetch (v1 compatibility: explicit provider="keenable")."""
        out: List[ExtractResult] = []
        for url in req.urls:
            data: Dict[str, Any] = {}
            err: Optional[str] = None
            for live in (False, True):
                try:
                    data = await self.fetch(url, live=live)
                    if (data.get("content") or "").strip():
                        break
                except ProviderError as e:
                    err = str(e)
            content = data.get("content") or ""
            out.append(ExtractResult(
                url=url, title=data.get("title"), content=content, content_type="text/markdown" if content else "error",
                rights=dict(_RIGHTS),
                provider_meta={"published_at": data.get("published_at"), "author": data.get("author"),
                               **({"error": err} if not content and err else {})},
            ))
        return out
