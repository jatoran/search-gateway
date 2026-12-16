"""v2 search: route the query, run a provider chain, enforce filters, and patch Keenable's one weak spot.

Routing (compared in E3 and E4):
1. deterministic first: an explicit ``kind`` or provider list, then ``site:``/``include_domains`` (always web);
2. otherwise the decision model classifies intent with the calling app's purpose (jev-1.13: 91% agreement);
3. an ``unanswerable`` verdict (a question missing its context) is rejected before spending a search, unless
   ``force`` is set.

Chains (E1): Keenable first for web and news; Brave is a capped fallback; Tavily and Jina are fallbacks only;
Google CSE is never used. For ``site:``-scoped searches whose distinctive terms appear in none of Keenable's results,
Brave is consulted as well (E1: rare exact terms on hospital sites are the one shape where Brave still wins).

``merge`` asks the kind's merge set (Keenable and DuckDuckGo for web and news) together and fuses the rankings,
because the engines' indexes barely overlap: on one app's saved searches DuckDuckGo returned 15 relevant
pages Keenable's answer did not. DuckDuckGo takes the request's domains and freshness window as query operators
(``gateway.adapters.duckduckgo``); without them it searched the whole web and the domain filter here discarded
everything it found for a news search over six outlets.
"""
from __future__ import annotations

import asyncio
import email.utils
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from gateway.models.models import SearchFilters, SearchOptions, SearchRequestModel
from gateway.v2 import urls
from gateway.v2.dates import as_datetime
from gateway.v2.llm import get_llm
from gateway.v2.models import V2SearchRequest
from gateway.v2.providers import CallTrace, V2Context, call_provider
from gateway.v2.settings import ClientV2, get_settings
from gateway.v2.store import url_key

logger = logging.getLogger("gateway.v2.search")

SITE_RE = re.compile(r"(?<![^\s(])site:([^\s)]+)", re.I)     # also inside a group: "(site:a OR site:b)"
QUOTED_RE = re.compile(r'"([^"]{2,80})"')
WORD_RE = re.compile(r"[A-Za-z0-9][\w\-\.&']*")
OPERATORS = {"OR", "AND", "NOT"}
NATIVE_FRESHNESS = {"keenable", "brave"}
NORMALIZED_URL_ENGINES = {"keenable"}   # engines returning a page's address without "www." or a trailing slash
# Engines asked, in order, for results that mention the distinctive terms Keenable's site-scoped results missed:
# Brave matched rare exact terms best (E1); DuckDuckGo is free and honours site: and quoted phrases.
LEXICAL_REPAIR = ("brave", "duckduckgo")
RRF_K = 60              # reciprocal rank fusion's constant (Cormack et al. 2009): rank 1 counts 1/61, rank 10 1/70
MERGE_WAIT_S = 3        # a merge engine refused by the per-second limit is asked again after at most this long
_sleep = asyncio.sleep  # module-level so tests can skip the wait
DROP_META = {"raw", "full_content", "content", "html"}

INTENT_QUESTION = {"intent": {"type": "choice", "instructions": "Which kind of source should answer this web search query?",
                              "criteria": {
    "news": "Recent news coverage of a company, person, event or topic, or monitoring for new announcements.",
    "entity_fact": "A specific fact or document about a named organization, place, product or event (dates, amounts, results, specifications, reports).",
    "directory": "The official page or staff/contact directory of a named organization.",
    "gov": "Government funding, grants, solicitations, procurement bids or RFPs, or regulatory filings.",
    "academic": "Scholarly papers or research studies.",
    "unanswerable": "Not a self-contained search query: a question that depends on missing context (for example 'this project').",
}}}
INTENT_KIND = {"news": "news", "entity_fact": "web", "directory": "web", "gov": "web", "academic": "academic"}


class SearchRejected(Exception):
    def __init__(self, route: Dict[str, Any]):
        super().__init__("unanswerable_query")
        self.route = route


class InvalidProviders(Exception):
    pass


@dataclass
class RouteDecision:
    kind: str
    source: str                         # request | providers | site_scope | model | default
    intent: Optional[str] = None
    confidence: Optional[float] = None
    model_error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in {"kind": self.kind, "source": self.source, "intent": self.intent,
                                  "confidence": self.confidence, "model_error": self.model_error}.items() if v is not None}


@dataclass
class SearchOutcome:
    results: List[Dict[str, Any]]
    route: RouteDecision
    provider: Optional[str]
    fallback: Optional[str]
    trace: CallTrace
    any_ok: bool
    warnings: List[str] = field(default_factory=list)
    retry_after: Optional[int] = None
    merged: Optional[List[str]] = None          # merge: the engines whose results were fused


def scoped_domains(req: V2SearchRequest) -> List[str]:
    domains = [d.lower().strip() for d in (req.include_domains or []) if d and d.strip()]
    for s in SITE_RE.findall(req.query):
        host = re.sub(r"^https?://", "", s.strip("()\"'")).split("/")[0].lower()
        if host:
            domains.append(host)
    return list(dict.fromkeys(d.removeprefix("www.") for d in domains))


def on_domain(url: str, domains: List[str]) -> bool:
    host = urls.host(url).removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in domains)


def rare_terms(query: str) -> List[str]:
    """Quoted phrases and capitalized or alphanumeric tokens: the exact terms a site search is really after."""
    q = SITE_RE.sub(" ", query)
    terms = [p.strip() for p in QUOTED_RE.findall(q)]
    rest = QUOTED_RE.sub(" ", q)
    for w in WORD_RE.findall(rest):
        if w in OPERATORS or len(w) < 3:
            continue
        if any(c.isupper() for c in w) or (any(c.isdigit() for c in w) and any(c.isalpha() for c in w)):
            terms.append(w)
    return list(dict.fromkeys(terms))


def mentions_any(result: Dict[str, Any], terms: List[str]) -> bool:
    hay = " ".join(str(result.get(k) or "") for k in ("title", "snippet", "url")).lower()
    return any(t.lower() in hay for t in terms)


def dedupe_key(url: str) -> str:
    """Result identity: the cache key without ``www.`` or a trailing slash (engines disagree on both)."""
    k = url_key(url)
    scheme, _, rest = k.partition("://")
    rest = rest.removeprefix("www.")
    return rest.rstrip("/") if "?" not in rest else rest


def parse_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            d = email.utils.parsedate_to_datetime(str(s))
        except (TypeError, ValueError):
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


async def route_query(req: V2SearchRequest, client: ClientV2) -> RouteDecision:
    if req.providers:
        return RouteDecision(req.kind if req.kind != "auto" else "web", "providers")
    if req.kind != "auto":
        return RouteDecision(req.kind, "request")
    if scoped_domains(req):
        return RouteDecision("web", "site_scope")
    enabled = req.route if req.route is not None else client.route_queries
    llm = get_llm()
    if not enabled:
        return RouteDecision("web", "default")
    if not llm.available():
        return RouteDecision("web", "default", model_error="llm_unavailable")
    purpose = req.purpose or client.purpose
    state = (f"Calling app's purpose: {purpose}\n" if purpose else "") + f"Search query: {req.query}"
    res = await llm.decide(get_settings().router_model, state, INTENT_QUESTION, purpose="route")
    if not res.ok:
        return RouteDecision("web", "default", model_error=res.error)
    ans = (res.data or {}).get("intent") or {}
    intent = ans.get("choice")
    conf = (ans.get("probabilities") or {}).get(intent)
    if intent == "unanswerable":
        return RouteDecision("web", "model", intent, conf)
    if intent not in INTENT_KIND:
        return RouteDecision("web", "default", model_error="unexpected_answer")
    return RouteDecision(INTENT_KIND[intent], "model", intent, conf)


def chain_for(kind: str) -> List[str]:
    s = get_settings()
    return {"web": s.web_chain, "news": s.news_chain, "academic": s.academic_chain}.get(kind, s.web_chain)


def merge_set_for(kind: str) -> List[str]:
    s = get_settings()
    return {"web": s.web_merge, "news": s.news_merge, "academic": s.academic_merge}.get(kind, s.web_merge)


def allowed_providers() -> set:
    s = get_settings()
    return set(s.web_chain) | set(s.news_chain) | set(s.academic_chain)


def _engine_request(req: V2SearchRequest, kind: str, max_results: int) -> SearchRequestModel:
    filters = SearchFilters(include_domains=req.include_domains, exclude_domains=req.exclude_domains,
                            freshness_days=req.freshness_days, lang=req.lang, country=req.country)
    return SearchRequestModel(provider="auto", query=req.query, operation=f"search:{kind}",
                              filters=filters, options=SearchOptions(max_results=max_results, kind="news" if kind == "news" else "web"))


async def _engine_call(adp: Any, pname: str, sreq: SearchRequestModel) -> List[Any]:
    if pname == "brave":
        return await adp.search(sreq, strict_freshness=bool(sreq.filters and sreq.filters.freshness_days))
    # DuckDuckGo answers news with its web engines on purpose: ddgs' news engines broke on the server (DuckDuckGo News
    # 403, Yahoo News unparsable for OR and site: queries, Bing News resting after empty narrow searches) and returned
    # 27 of one app's 65 relevant pages where the web engines returned 35 (2026-10-25).
    return await adp.search(sreq)


def normalize(items: List[Any], pname: str) -> List[Dict[str, Any]]:
    out = []
    for it in items or []:
        get = (lambda k: it.get(k)) if isinstance(it, dict) else (lambda k: getattr(it, k, None))
        url = get("url")
        if not url or urls.split(url) is None:   # an engine's malformed URL is no result
            continue
        meta = get("provider_meta") or {}
        meta = {k: v for k, v in meta.items() if k not in DROP_META and v is not None} if isinstance(meta, dict) else {}
        out.append({"url": url, "title": get("title"), "snippet": get("snippet"), "published_at": get("published_at"),
                    "source": pname, "site": urls.host(url) or None,
                    **({"provider_meta": meta} if meta else {})})
    return out


def post_filter(results: List[Dict[str, Any]], req: V2SearchRequest, pname: str, domains: List[str]) -> List[Dict[str, Any]]:
    """Enforce domain scope, exclusions and freshness on every engine, including those that ignore the filters."""
    excl = [d.lower().removeprefix("www.") for d in (req.exclude_domains or [])]
    cutoff = (datetime.now(timezone.utc) - timedelta(days=req.freshness_days)) if req.freshness_days else None
    out, seen = [], set()
    for r in results:
        k = dedupe_key(r["url"])
        if k in seen:
            continue
        if domains and not on_domain(r["url"], domains):
            continue
        if excl and on_domain(r["url"], excl):
            continue
        if cutoff and pname not in NATIVE_FRESHNESS:
            d = parse_date(r.get("published_at"))
            if d is not None and d < cutoff:
                continue
        seen.add(k)
        out.append(r)
    return out


def fuse(lists: List[Tuple[str, List[Dict[str, Any]]]]) -> List[Dict[str, Any]]:
    """Reciprocal rank fusion of each engine's ranked, filtered results.

    A page scores the sum of ``1 / (RRF_K + rank)`` over the engines returning it, so a page several engines agree on
    rises and each engine's best results come before any engine's tail. Ties keep merge-set order, then rank. The
    record is the first engine's, with a title, snippet or date it lacked taken from another, and the address as the
    site writes it when the first engine's was normalized; ``found_by`` lists every engine that returned the page.
    """
    scores: Dict[str, float] = {}
    first: Dict[str, Tuple[int, int]] = {}
    recs: Dict[str, Dict[str, Any]] = {}
    url_from: Dict[str, str] = {}
    for ei, (engine, rows) in enumerate(lists):
        for rank, r in enumerate(rows, 1):
            k = dedupe_key(r["url"])
            scores[k] = scores.get(k, 0.0) + 1.0 / (RRF_K + rank)
            rec = recs.get(k)
            if rec is None:
                recs[k] = {**r, "found_by": [engine]}
                first[k] = (rank, ei)
                url_from[k] = engine
                continue
            rec["found_by"].append(engine)
            for f in ("title", "snippet", "published_at"):
                if not rec.get(f) and r.get(f):
                    rec[f] = r[f]
            # Keenable's address drops "www." and a trailing slash, so an app matching the result to a page it stores
            # missed a blog post that DuckDuckGo had returned as the site writes it (2026-10-26).
            if url_from[k] in NORMALIZED_URL_ENGINES and engine not in NORMALIZED_URL_ENGINES:
                rec["url"], rec["site"], url_from[k] = r["url"], r.get("site"), engine
    return [recs[k] for k in sorted(scores, key=lambda k: (-scores[k], first[k]))]


async def _merge_call(ctx: V2Context, pname: str, kind: str, client_id: str, request_id: str, trace: CallTrace,
                      sreq: SearchRequestModel) -> Any:
    """One merge engine's call; a refusal by the per-second limit is waited out once, since a merge that drops an
    engine for a burst of saved searches loses exactly the recall it was asked for."""
    for attempt in (1, 2):
        out = await call_provider(ctx, pname, f"search:{kind}", client_id, request_id, trace,
                                  lambda adp, p=pname: _engine_call(adp, p, sreq), cost_req=sreq.model_dump(),
                                  label="merge")
        if out.ok or attempt == 2 or out.error != "rate_limited" or out.retry_after is None \
                or out.retry_after > MERGE_WAIT_S:
            return out
        await _sleep(max(1, out.retry_after))
    return out


async def run_search(ctx: V2Context, req: V2SearchRequest, client_id: str, request_id: str,
                     client: ClientV2) -> SearchOutcome:
    s = get_settings()
    trace = CallTrace()
    if req.providers:
        bad = [p for p in req.providers if p.lower() not in allowed_providers()]
        if bad:
            raise InvalidProviders(f"providers not available in v2: {', '.join(bad)} "
                                   f"(allowed: {', '.join(sorted(allowed_providers()))})")
    decision = await route_query(req, client)
    if decision.intent == "unanswerable" and not req.force and (decision.confidence or 0) >= s.unanswerable_min_p:
        raise SearchRejected(decision.as_dict())
    warnings: List[str] = []
    if decision.intent == "unanswerable":
        warnings.append("router_judged_query_unanswerable")
    chain = [p.lower() for p in req.providers] if req.providers else chain_for(decision.kind)
    if not req.providers and not s.brave_fallback:
        chain = [p for p in chain if p != "brave"]
    domains = scoped_domains(req)
    sreq = _engine_request(req, decision.kind, req.max_results)
    results: List[Dict[str, Any]] = []
    provider: Optional[str] = None
    fallback: Optional[str] = None
    any_ok = False
    retry_after: Optional[int] = None
    merged: Optional[List[str]] = None

    def note_refusal(out: Any) -> None:
        nonlocal retry_after
        if out.status == 429 and out.retry_after:
            retry_after = min(retry_after or out.retry_after, out.retry_after)

    if req.merge:
        # Every engine of the merge set at once, fused by rank; the rest of the chain answers only if none has results.
        engines = list(dict.fromkeys(p.lower() for p in req.providers)) if req.providers else merge_set_for(decision.kind)
        outs = await asyncio.gather(*(_merge_call(ctx, p, decision.kind, client_id, request_id, trace, sreq)
                                      for p in engines))
        lists = []
        for pname, out in zip(engines, outs):
            if not out.ok:
                note_refusal(out)
                warnings.append(f"merge_engine_failed:{pname}_{out.status or 'failed'}")
                continue
            any_ok = True
            got = post_filter(normalize(out.value, pname), req, pname, domains)[:req.max_results]
            out.entry["results"] = len(got)
            if got:
                lists.append((pname, got))
        if lists:
            results, provider, merged = fuse(lists), "merge", [p for p, _ in lists]
        chain = [] if req.providers else [p for p in chain if p not in engines]
    if not results:
        first = chain[0] if chain else None
        for pname in chain:
            out = await call_provider(ctx, pname, f"search:{decision.kind}", client_id, request_id, trace,
                                      lambda adp, p=pname: _engine_call(adp, p, sreq), cost_req=sreq.model_dump())
            if not out.ok:
                note_refusal(out)
                continue
            any_ok = True
            got = post_filter(normalize(out.value, pname), req, pname, domains)
            out.entry["results"] = len(got)
            if got:
                results, provider = got, pname
                break
        fallback = "chain" if provider and (req.merge or provider != first) else None

    # Lexical-miss check for site-scoped searches answered by Keenable: when none of its results mention the query's
    # distinctive terms (a solicitation number, a quoted name), other engines are asked for results that do. When
    # none can, the answer says so, and each result says whether it mentions them, so an exact-number search that
    # came back with neighbouring notices is never mistaken for a hit.
    keenable_answered = provider == "keenable" or (provider == "merge" and "keenable" in (merged or []))
    terms = rare_terms(req.query) if keenable_answered and domains else []
    if terms and not any(mentions_any(r, terms) for r in results):
        tried = {e["provider"] for e in trace.entries}
        misses: List[str] = []
        repaired = False
        for rp in LEXICAL_REPAIR:
            if rp in tried or (rp == "brave" and not s.brave_fallback):
                continue
            out = await call_provider(ctx, rp, "search:web", client_id, request_id, trace,
                                      lambda adp, p=rp: _engine_call(adp, p, sreq), cost_req=sreq.model_dump(),
                                      label="lexical_miss")
            if not out.ok:
                misses.append(f"{rp}_{out.status or 'failed'}")
                continue
            got = post_filter(normalize(out.value, rp), req, rp, domains)
            out.entry["results"] = len(got)
            hits = [r for r in got if mentions_any(r, terms)]
            if not hits:
                misses.append(f"{rp}_no_match")
                continue
            repaired_results, seen = [], set()
            for r in hits + results + got:
                k = dedupe_key(r["url"])
                if k not in seen:
                    seen.add(k)
                    repaired_results.append(r)
            results, fallback, repaired = repaired_results, "lexical_miss", True
            break
        if not repaired:
            warnings.append("lexical_miss_unrepaired" + (":" + ",".join(misses) if misses else ""))
    # A merged answer is the union of each engine's top max_results, so it never holds less than one engine's answer.
    if not merged:
        results = results[:req.max_results]
    if terms:
        for r in results:
            r["term_match"] = mentions_any(r, terms)
    for r in results:
        if r.get("published_at"):
            r["date_source"] = "provider"
    if req.page_dates and results:
        results = await _page_dates(ctx, req, client_id, request_id, client, trace, results, warnings)
    for n, r in enumerate(results, 1):
        r["rank"] = n
    return SearchOutcome(results=results, route=decision, provider=provider, fallback=fallback, trace=trace,
                         any_ok=any_ok, warnings=warnings, retry_after=retry_after, merged=merged)


PAGE_DATES_MAX_AGE_S = 86400   # a publication date does not change; a day-old copy is as good as a new fetch
PAGE_DATES_DEADLINE_S = 15.0


async def _page_dates(ctx: V2Context, req: V2SearchRequest, client_id: str, request_id: str, client: ClientV2,
                      trace: CallTrace, results: List[Dict[str, Any]], warnings: List[str]) -> List[Dict[str, Any]]:
    """Fill ``published_at`` from the page for undated results (static fetch only: no Keenable credits, browser or
    paid readers), then drop results that the page dates put outside ``freshness_days``."""
    from gateway.v2.extract import ExtractOpts, Pipeline, page_dates  # extract does not import search
    undated = [r for r in results if not r.get("published_at")]
    if undated:
        opts = ExtractOpts(render="never", gate="off", paid_fallback=False, max_age_s=PAGE_DATES_MAX_AGE_S,
                           static_only=True, deadline_s=PAGE_DATES_DEADLINE_S)
        pipe = Pipeline(ctx, client_id, request_id, client, trace)
        pages, _ = await pipe.extract_many([r["url"] for r in undated], opts, include_content=False)
        missing = 0
        for r, page in zip(undated, pages):
            dates = await page_dates(page) if page.state == "ok" else {}
            pub = dates.get("published")
            if pub:
                r["published_at"], r["date_source"], r["dates"] = pub["value"], "page", dates
            else:
                missing += 1
        if missing:
            warnings.append(f"page_dates_unknown:{missing}")
    if not req.freshness_days:
        return results
    cutoff = datetime.now(timezone.utc) - timedelta(days=req.freshness_days)
    kept = [r for r in results if not (r.get("date_source") == "page" and (as_datetime(r["published_at"]) or cutoff) < cutoff)]
    if len(kept) < len(results):
        warnings.append(f"page_dates_dropped_stale:{len(results) - len(kept)}")
    return kept
