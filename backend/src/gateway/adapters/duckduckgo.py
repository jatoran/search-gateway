"""
DuckDuckGo adapter for Search Gateway.

Uses the `ddgs` metasearch package for web, news, image, and video search.
No API key required - free but rate-limited.

Web and news search walk their own chain of ddgs engines one at a time
(`_run_chain`) instead of handing ddgs a comma-separated backend list:

* ddgs 9.16's multi-engine scheduler never collects the engine it submits
  last, so when the engines ahead of it fail fast the call raises
  "No results found." even though the last engine answered (verified
  2026-10-21: Brave 429 and DuckDuckGo 202, then Yahoo's 200 was dropped).
* ddgs 9.16 picks a random client profile including Android and iOS; Yahoo
  serves those a mobile layout ddgs cannot parse, so roughly two in five
  clients got no results at all. Every engine here gets a desktop profile.
* Each engine's health is kept per egress: three failures in a row rest it for
  ten minutes, so a throttled engine (DuckDuckGo's HTML endpoint answers
  202 to almost every request from a busy IP) costs a request every ten
  minutes instead of one per search.
* A dropped connection (a TLS reset through the VPN) is retried once on a
  fresh client before it counts as the engine's failure; one such reset
  failed a whole merged search on 2026-10-25.

The scraped engines take no domain or date parameters, so the request's filters
travel in the query (`scoped_query`) and in ddgs' `timelimit`:

* ``include_domains`` becomes one group, ``(query) (site:a OR site:b)``, and
  ``exclude_domains`` becomes ``-site:x``. Yahoo and Bing News honour the
  group; a ``site:`` per domain appended to an OR query binds only to its last
  term. Probed 2026-10-25 on a news search over six trade outlets: unscoped,
  0 of Yahoo's results and 0 of Bing News' were on those outlets; grouped,
  7 of 8 and 10 of 10.
* Yahoo News parses nothing for a query with ``site:`` (same probe), so news
  search leaves it out of a scoped query's chain.
* ``freshness_days`` becomes the narrowest of day, week, month or year that
  covers it; the caller trims to the exact window.
"""

from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import asyncio
import logging
import random
import re
import threading
import time

from gateway.models.models import SearchRequestModel, SearchResult, NewsArticle
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError, resolve_proxy

logger = logging.getLogger(__name__)

# Lazy import ddgs to avoid startup failure if not installed
_ddgs = None
_engine_registry = None


def _get_ddgs():
    """Lazy import DDGS to handle missing dependency gracefully."""
    global _ddgs
    if _ddgs is None:
        try:
            from ddgs import DDGS
            _ddgs = DDGS
        except ImportError:
            raise ProviderError(
                status_code=501,
                message="ddgs package not installed. Run: pip install ddgs>=9.9.3",
                provider="duckduckgo"
            )
    return _ddgs


def _get_engine_registry() -> Dict[str, Dict[str, Any]]:
    """Lazy import of ddgs' engine registry (``ENGINES[category][name] -> class``)."""
    global _engine_registry
    if _engine_registry is None:
        try:
            from ddgs.engines import ENGINES
            _engine_registry = ENGINES
        except ImportError:
            raise ProviderError(
                status_code=501,
                message="ddgs package not installed. Run: pip install ddgs>=9.9.3",
                provider="duckduckgo"
            )
    return _engine_registry


# Operating systems whose client profile gets each engine's desktop page layout.
DESKTOP_OSES = ("windows", "macos", "linux")


def _desktop_client(proxy: Optional[str], timeout: float, headers: Optional[Dict[str, str]]):
    """A primp client with a desktop browser profile."""
    import primp

    client = primp.Client(
        proxy=proxy,
        timeout=timeout,
        impersonate="random",
        impersonate_os=random.choice(DESKTOP_OSES),
    )
    if headers:
        client.headers_update(headers)
    return client


class _StatusRecorder:
    """Wraps a ddgs HttpClient and remembers, per thread, the last response status.

    ddgs engines drop the status of a refused response and return no results,
    so without this a throttled engine (HTTP 202 or 429) is indistinguishable
    from a page that parsed empty.
    """

    def __init__(self, inner: Any):
        self._inner = inner
        self._local = threading.local()

    def request(self, *args: Any, **kwargs: Any) -> Any:
        self._local.status = None
        response = self._inner.request(*args, **kwargs)
        self._local.status = getattr(response, "status_code", None)
        return response

    @property
    def last_status(self) -> Optional[int]:
        return getattr(self._local, "status", None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@dataclass
class _EngineHealth:
    """Failure streak and rest period of one engine on one egress path."""

    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_reason: str = ""


def _describe_failure(status: Optional[int]) -> str:
    """Why an engine call that raised nothing still produced no results."""
    if status is None:
        return "no response"
    if status == 200:
        return "HTTP 200 but no parsable results"
    if status == 202:
        return "HTTP 202 (throttled: anomaly page)"
    if status == 429:
        return "HTTP 429 (rate limited)"
    return f"HTTP {status}"


_ABSOLUTE_LINK = re.compile(r"^https?://[^/\s]+", re.IGNORECASE)


def _absolute_link(value: Any) -> Optional[str]:
    """A row's link when it is an absolute http(s) URL; anything else names no page a caller can open.

    Yahoo's text engine began returning its own relative redirect paths (``/go/v1/AfBc...``) in December 2026:
    callers read them as result URLs, and the chain counted them as answers."""
    link = str(value or "").strip()
    return link if _ABSOLUTE_LINK.match(link) else None


def _result_dict(result: Any) -> Dict[str, Any]:
    if isinstance(result, dict):
        return dict(result)
    if is_dataclass(result):
        return asdict(result)
    return dict(vars(result))


# Transport failures worth one more try on a fresh client. ddgs wraps them as
# DDGSException raised from primp's (or httpx's) own exception; timeouts are
# wrapped separately and spend the budget, so they are not retried.
TRANSIENT_ERRORS = frozenset({"RequestError", "ConnectError", "BodyError"})

SITE_OP_RE = re.compile(r"(?<![^\s(])site:\S", re.I)


def _is_transient(exc: BaseException) -> bool:
    return any(type(e).__name__ in TRANSIENT_ERRORS for e in (exc, exc.__cause__) if e is not None)


def _domains(values: Optional[Sequence[str]]) -> List[str]:
    out = []
    for v in values or []:
        host = re.sub(r"^https?://", "", str(v or "").strip()).split("/")[0].lower().removeprefix("www.")
        if host:
            out.append(host)
    return list(dict.fromkeys(out))


def scoped_query(query: str, include_domains: Optional[Sequence[str]] = None,
                 exclude_domains: Optional[Sequence[str]] = None) -> str:
    """The query with its domain filters as operators the scraped engines honour (see the module docstring).

    A query that already names sites keeps its own scope: a second, ANDed site group would match nothing.
    """
    q = (query or "").strip()
    include = _domains(include_domains)
    exclude = _domains(exclude_domains)
    if include and not SITE_OP_RE.search(q):
        sites = " OR ".join(f"site:{d}" for d in include)
        q = f"({q}) " + (f"({sites})" if len(include) > 1 else sites)
    for d in exclude:
        q += f" -site:{d}"
    return q


def timelimit_for(days: Optional[int]) -> Optional[str]:
    """ddgs' coarsest-fitting time limit for a freshness window in days; None when it is over a year."""
    if not days or days <= 0:
        return None
    for limit, span in (("d", 1), ("w", 7), ("m", 31), ("y", 366)):
        if days <= span:
            return limit
    return None


class DuckDuckGoAdapter(BaseAdapter):
    """
    DuckDuckGo search adapter using the ddgs library.

    Supports:
    - search:web - Web search
    - search:news - News search
    - search:image - Image search
    - search:video - Video search

    No API key required. Rate-limited by the scraped engines.

    Web and news search try the engines of TEXT_ENGINES / NEWS_ENGINES one at
    a time (see the module docstring) and merge results until max_results.
    """

    name = "duckduckgo"

    # Engine chains, best first. Reachability verified 2026-10-21 with desktop profiles:
    #   yahoo       -> text 7/page and news, every request. Bing-backed,
    #                  like DuckDuckGo's own results. Ignores `region`, so it moves
    #                  last when a request names a region other than US English.
    #   duckduckgo  -> html.duckduckgo.com answers the first request and then 202
    #                  (no results) for a long while.
    #   brave       -> search.brave.com mostly answers 429.
    #   bing (news) -> works, fewer results than Yahoo News.
    #   wikipedia, mojeek, google, startpage -> nothing (2026-08-11 and 2026-10-21);
    #                  yandex ignores region (Russian results).
    TEXT_ENGINES: Tuple[str, ...] = ("yahoo", "duckduckgo", "brave")
    NEWS_ENGINES: Tuple[str, ...] = ("yahoo", "bing", "duckduckgo")
    REGION_BLIND_ENGINES = frozenset({"yahoo"})
    # News engines that parse nothing for a query with site: (Yahoo News, 2026-10-25).
    SITE_BLIND_NEWS_ENGINES = frozenset({"yahoo"})
    REGION_AGNOSTIC = frozenset({"us-en", "wt-wt"})

    ENGINE_TIMEOUT_S = 10
    ENGINE_FAILURE_THRESHOLD = 3
    ENGINE_COOLDOWN_S = 600.0
    MIN_ENGINE_BUDGET_S = 1.0

    def __init__(self, config: Optional[AdapterConfig] = None, clock: Callable[[], float] = time.monotonic):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self._ddgs_instance = None
        self._ddgs_proxy_instance = None
        self._clock = clock
        # (category, engine, proxy) -> ddgs engine instance with a desktop profile
        self._engines: Dict[Tuple[str, str, Optional[str]], Any] = {}
        # (category, engine, egress) -> health
        self._engine_health: Dict[Tuple[str, str, str], _EngineHealth] = {}
        self._warned: set = set()

    # ------------------------------------------------------------------
    # Engine chain
    # ------------------------------------------------------------------

    def _warn_once(self, key: str, message: str, **fields: Any) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning(message, extra={"extra_fields": {"provider": self.name, **fields}})

    def _make_engine(self, category: str, engine_name: str, proxy: Optional[str]) -> Any:
        """Build one ddgs engine with a desktop profile and a status recorder."""
        engine = _get_engine_registry()[category][engine_name](proxy=proxy, timeout=self.ENGINE_TIMEOUT_S)
        try:
            engine.http_client.client = _desktop_client(
                proxy, self.ENGINE_TIMEOUT_S, getattr(engine, "headers_update", None)
            )
        except Exception as exc:  # primp or ddgs changed shape; keep ddgs' own client
            self._warn_once(
                "desktop_client",
                "duckduckgo: could not set a desktop profile; using ddgs' own client",
                error=f"{type(exc).__name__}: {exc}",
            )
        engine.http_client = _StatusRecorder(engine.http_client)
        return engine

    def _engine(self, category: str, engine_name: str, proxy: Optional[str]) -> Any:
        key = (category, engine_name, proxy)
        engine = self._engines.get(key)
        if engine is None:
            engine = self._make_engine(category, engine_name, proxy)
            self._engines[key] = engine
        return engine

    def _health(self, category: str, engine_name: str, egress: str) -> _EngineHealth:
        return self._engine_health.setdefault((category, engine_name, egress), _EngineHealth())

    def _chain_order(self, category: str, chain: Sequence[str], region: str) -> List[str]:
        available = _get_engine_registry().get(category, {})
        order = []
        for engine_name in chain:
            if engine_name in available:
                order.append(engine_name)
            else:
                self._warn_once(
                    f"missing:{category}:{engine_name}",
                    "duckduckgo: engine not in the installed ddgs; skipped",
                    category=category,
                    engine=engine_name,
                    available=sorted(available),
                )
        if region not in self.REGION_AGNOSTIC:
            order = [e for e in order if e not in self.REGION_BLIND_ENGINES] + [
                e for e in order if e in self.REGION_BLIND_ENGINES
            ]
        return order

    def _record_success(self, category: str, engine_name: str, egress: str) -> None:
        health = self._health(category, engine_name, egress)
        if health.consecutive_failures >= self.ENGINE_FAILURE_THRESHOLD:
            logger.info(
                "duckduckgo engine recovered",
                extra={"extra_fields": {
                    "provider": self.name, "category": category, "engine": engine_name, "egress": egress,
                    "failures": health.consecutive_failures,
                }},
            )
        health.consecutive_failures = 0
        health.cooldown_until = 0.0
        health.last_reason = ""

    def _drop_engine(self, category: str, engine_name: str) -> None:
        """Forget the engine's client, so the next attempt builds a fresh one."""
        self._engines = {k: v for k, v in self._engines.items() if k[:2] != (category, engine_name)}

    def _record_failure(self, category: str, engine_name: str, egress: str, reason: str) -> None:
        health = self._health(category, engine_name, egress)
        health.consecutive_failures += 1
        health.last_reason = reason
        # A broken profile or a stale session lives in the client: the next
        # attempt builds a fresh one.
        self._drop_engine(category, engine_name)
        if health.consecutive_failures >= self.ENGINE_FAILURE_THRESHOLD:
            health.cooldown_until = self._clock() + self.ENGINE_COOLDOWN_S
            logger.warning(
                "duckduckgo engine resting after repeated failures",
                extra={"extra_fields": {
                    "provider": self.name, "category": category, "engine": engine_name, "egress": egress,
                    "failures": health.consecutive_failures, "rest_s": self.ENGINE_COOLDOWN_S, "reason": reason,
                }},
            )

    def _search_engine_sync(
        self, engine: Any, query: str, region: str, safesearch: str, timelimit: Optional[str]
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Run one engine (in a worker thread); return its rows and last HTTP status."""
        results = engine.search(query, region=region, safesearch=safesearch, timelimit=timelimit, page=1) or []
        recorder = engine.http_client
        status = recorder.last_status if isinstance(recorder, _StatusRecorder) else None
        return [_result_dict(r) for r in results], status

    async def _attempt(
        self, category: str, engine_name: str, proxy: Optional[str], query: str, region: str, safesearch: str,
        timelimit: Optional[str], budget: float,
    ) -> Tuple[List[Dict[str, Any]], Optional[int], str, bool]:
        """One engine call: (rows, last HTTP status, why it produced nothing, whether that was a transport error)."""
        engine = self._engine(category, engine_name, proxy)
        loop = asyncio.get_running_loop()
        try:
            rows, status = await asyncio.wait_for(
                loop.run_in_executor(None, self._search_engine_sync, engine, query, region, safesearch, timelimit),
                timeout=budget,
            )
        except asyncio.TimeoutError:
            return [], None, f"no answer within {budget:.1f}s", False
        except Exception as exc:  # ddgs raises DDGSException/TimeoutException and transport errors
            return [], None, f"{type(exc).__name__}: {exc}", _is_transient(exc)
        return rows, status, "" if rows else _describe_failure(status), False

    async def _run_chain(
        self,
        category: str,
        chain: Sequence[str],
        query: str,
        *,
        max_results: int,
        region: str,
        safesearch: str,
        timelimit: Optional[str],
        url_key: str,
    ) -> List[Dict[str, Any]]:
        """Try the chain's engines one at a time until max_results are collected.

        Raises ProviderError naming every engine's reason when none answered.
        """
        proxy = resolve_proxy(self.config.proxy, self.config.use_proxy_default)
        egress = "vpn" if proxy else "direct"
        order = self._chain_order(category, chain, region)
        if not order:
            raise ProviderError(
                status_code=501,
                message=f"DuckDuckGo {category} search failed: none of {', '.join(chain)} is in the installed ddgs",
                provider=self.name,
            )

        started = self._clock()
        ready = [e for e in order if self._health(category, e, egress).cooldown_until <= started]
        if not ready:
            # Never refuse without trying: an all-resting chain is tried in full.
            logger.warning(
                "duckduckgo: every engine is resting; trying them all",
                extra={"extra_fields": {"provider": self.name, "category": category, "egress": egress, "engines": order}},
            )
            ready = order
        resting = [e for e in order if e not in ready]

        deadline = started + float(self.config.timeout)
        collected: Dict[str, Dict[str, Any]] = {}
        reasons: List[str] = [
            f"{e}: resting ({self._health(category, e, egress).last_reason})" for e in resting
        ]

        for engine_name in ready:
            remaining = deadline - self._clock()
            if remaining < self.MIN_ENGINE_BUDGET_S:
                reasons.append(f"{engine_name}: not tried, {self.config.timeout:.0f}s budget spent")
                break
            attempt_started = self._clock()
            rows, status, reason, transient = await self._attempt(
                category, engine_name, proxy, query, region, safesearch, timelimit, remaining
            )
            if transient and deadline - self._clock() >= self.MIN_ENGINE_BUDGET_S:
                logger.info(
                    "duckduckgo engine retrying after a transport error",
                    extra={"extra_fields": {
                        "provider": self.name, "category": category, "engine": engine_name, "egress": egress,
                        "reason": reason,
                    }},
                )
                self._drop_engine(category, engine_name)
                rows, status, reason, _ = await self._attempt(
                    category, engine_name, proxy, query, region, safesearch, timelimit, deadline - self._clock()
                )
                if not rows:
                    reason = f"{reason} (after a retry)"
            elapsed_ms = int((self._clock() - attempt_started) * 1000)
            # Rows without a link are no answer (DuckDuckGo's text engine returned one such row on 2026-10-25, and the
            # chain stopped there as if it had answered).
            raw_links = [row.get(url_key) or row.get("href") or row.get("url") for row in rows]
            keyed = [(_absolute_link(link), row) for link, row in zip(raw_links, rows)]
            relative = sum(1 for link, (key, _) in zip(raw_links, keyed) if link and not key)
            if relative:
                logger.warning(
                    "duckduckgo engine returned relative links",
                    extra={"extra_fields": {
                        "provider": self.name, "category": category, "engine": engine_name,
                        "relative": relative, "results": len(rows),
                    }},
                )
            if rows and not any(key for key, _ in keyed):
                rows, reason = [], (f"HTTP {status} but no result had an absolute URL ({relative} relative)"
                                    if relative else f"HTTP {status} but no result had a URL")

            if rows:
                self._record_success(category, engine_name, egress)
                added = 0
                for key, row in keyed:
                    if key and key not in collected:
                        collected[key] = row
                        added += 1
                logger.info(
                    "duckduckgo engine answered",
                    extra={"extra_fields": {
                        "provider": self.name, "category": category, "engine": engine_name, "egress": egress,
                        "status": status, "results": len(rows), "added": added, "ms": elapsed_ms,
                    }},
                )
            else:
                reasons.append(f"{engine_name}: {reason}")
                logger.warning(
                    "duckduckgo engine failed",
                    extra={"extra_fields": {
                        "provider": self.name, "category": category, "engine": engine_name, "egress": egress,
                        "status": status, "reason": reason, "ms": elapsed_ms,
                    }},
                )
                self._record_failure(category, engine_name, egress, reason)

            if len(collected) >= max_results:
                break

        if collected:
            return list(collected.values())[:max_results]

        message = f"DuckDuckGo {category} search failed: " + "; ".join(reasons)
        logger.error(message, extra={"extra_fields": {"provider": self.name, "category": category, "egress": egress}})
        raise ProviderError(status_code=502, message=message, provider=self.name)

    @property
    def ddgs(self):
        """Lazy-initialize a DDGS instance (image and video search), proxied
        through the egress/VPN proxy when the per-request override / provider
        default selects it."""
        DDGS = _get_ddgs()
        proxy = resolve_proxy(self.config.proxy, self.config.use_proxy_default)
        if proxy:
            if self._ddgs_proxy_instance is None:
                self._ddgs_proxy_instance = DDGS(proxy=proxy)
            return self._ddgs_proxy_instance
        if self._ddgs_instance is None:
            self._ddgs_instance = DDGS()
        return self._ddgs_instance
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:web", "search:news", "search:image", "search:video"],
            "filters_supported": ["region", "timelimit", "safesearch"],
            "options_supported": ["max_results"],
        }
    
    @staticmethod
    def _search_params(req: SearchRequestModel) -> Tuple[int, str, Optional[str], str]:
        """(max_results capped at 50, region, timelimit, safesearch) for a request.

        ``timelimit`` is the filters' own, else the one covering ``freshness_days``.
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 50)

        region = "us-en"
        timelimit = None
        safesearch = "moderate"
        if req.filters:
            if hasattr(req.filters, 'region') and req.filters.region:
                region = req.filters.region
            if hasattr(req.filters, 'timelimit') and req.filters.timelimit:
                timelimit = req.filters.timelimit
            if hasattr(req.filters, 'safesearch') and req.filters.safesearch:
                safesearch = req.filters.safesearch
            if not timelimit:
                timelimit = timelimit_for(getattr(req.filters, "freshness_days", None))
        return max_results, region, timelimit, safesearch

    @staticmethod
    def _query(req: SearchRequestModel) -> str:
        """The request's query with its domain filters as operators."""
        f = req.filters
        return scoped_query(req.query, getattr(f, "include_domains", None), getattr(f, "exclude_domains", None))

    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Execute web search through the TEXT_ENGINES chain.

        Args:
            req: Search request with query and options

        Returns:
            List of SearchResult objects
        """
        max_results, region, timelimit, safesearch = self._search_params(req)
        results = await self._run_chain(
            "text",
            self.TEXT_ENGINES,
            self._query(req),
            max_results=max_results,
            region=region,
            safesearch=safesearch,
            timelimit=timelimit,
            url_key="href",
        )

        items = []
        for r in results:
            items.append(
                SearchResult(
                    url=r.get("href") or r.get("link"),
                    title=r.get("title"),
                    snippet=r.get("body") or r.get("snippet"),
                    result_type="web",
                    source="duckduckgo",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "ddg-2025"},
                    provider_meta={"raw": r},
                )
            )
        return items
    
    async def search_news(self, req: SearchRequestModel) -> List[NewsArticle]:
        """
        Execute news search through the NEWS_ENGINES chain, without the
        engines that cannot parse a site-scoped query when it is one.

        Args:
            req: Search request with query and options

        Returns:
            List of NewsArticle objects
        """
        max_results, region, timelimit, safesearch = self._search_params(req)
        query = self._query(req)
        chain = self.NEWS_ENGINES
        if SITE_OP_RE.search(query):
            chain = tuple(e for e in chain if e not in self.SITE_BLIND_NEWS_ENGINES)
        results = await self._run_chain(
            "news",
            chain,
            query,
            max_results=max_results,
            region=region,
            safesearch=safesearch,
            timelimit=timelimit,
            url_key="url",
        )

        items = []
        for r in results:
            items.append(
                NewsArticle(
                    url=r.get("url") or r.get("link"),
                    title=r.get("title"),
                    snippet=r.get("body") or r.get("excerpt"),
                    source=r.get("source"),
                    published_at=r.get("date"),
                    image_url=r.get("image"),
                    provider_meta={"raw": r},
                )
            )
        return items
    
    async def search_images(self, req: SearchRequestModel) -> List[Dict[str, Any]]:
        """
        Execute image search.
        
        Returns list of image result dicts.
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            results = await loop.run_in_executor(
                None,
                lambda: list(self.ddgs.images(
                    req.query,
                    max_results=max_results,
                ))
            )
        except Exception as e:
            logger.error(f"DuckDuckGo image search error: {e}")
            raise ProviderError(
                status_code=502,
                message=f"DuckDuckGo image search failed: {e}",
                provider=self.name
            )
        
        return results
    
    async def search_videos(self, req: SearchRequestModel) -> List[Dict[str, Any]]:
        """
        Execute video search.
        
        Returns list of video result dicts.
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            results = await loop.run_in_executor(
                None,
                lambda: list(self.ddgs.videos(
                    req.query,
                    max_results=max_results,
                ))
            )
        except Exception as e:
            logger.error(f"DuckDuckGo video search error: {e}")
            raise ProviderError(
                status_code=502,
                message=f"DuckDuckGo video search failed: {e}",
                provider=self.name
            )
        
        return results
