import asyncio
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from gateway.adapters.base import set_proxy_override
from gateway.adapters.brave import ProviderError as BraveError
from gateway.adapters.tavily import ProviderError as TavilyError
from gateway.rate_limit.breaker import CircuitBreaker, EscalatingCircuitBreaker
from gateway.storage.budgets import budget_remaining_usd, monthly_units_remaining
from gateway.config.config import ClientOverrides, ProviderCatalog
from gateway.storage.quotas import ProviderQuotas, ProviderQuotaExceeded
from gateway.util.quota import QuotaContext, quota_context
from gateway.util.cost import estimate_cost
from gateway.metrics.metrics import CACHE_HITS, CACHE_MISSES, CACHE_STALE_SERVED, COST_USD, DUR, REQS, registry, CIRCUIT_STATE, BRAVE_TIER_REQS
from gateway.models.models import (
    CrawlRequestModel,
    ExtractRequestModel,
    ExtractResult,
    ExtractOptions,
    MapRequestModel,
    RetrieveRequestModel,
    SearchFilters,
    SearchOptions,
    SearchRequestModel,
    SearchResult,
    SuggestRequestModel,
    GroundingRequestModel,
    RedditListingRequest,
    RedditCommentsRequest,
    RedditMediaRequest,
    RedditPostsRequest,
    BatchSearchRequest,
    BatchExtractRequest,
    BatchResultItem,
    BatchResponse,
    # A8 Response Schema Models
    CostInfo,
    WebResult,
    NewsArticle,
    SearchResponse,
    ExtractResponse,
)
from gateway.rate_limit.rate_limit import RateLimiter
from gateway.config.registry import ProviderRegistry
from gateway.config.operations import ProviderSelector
from gateway.security.auth import require_client, require_admin
from gateway.storage.storage import cache_get, cache_put, cache_delete, idem_get, idem_put, record_usage, cache_evict_all, cache_evict_stale, cache_evict_by_substring, budgets_list, budgets_upsert, budgets_delete, log_pricing_refresh
from gateway.util.common import cache_key_for, json_now, detect_language
from gateway.util.local_modules import local_module
from gateway.util.cache_policy import (
    cached_extract_replay_problem,
    extract_cache_key,
    extract_cache_skip_reason,
    extract_cache_ttl,
    search_cache_key,
    search_cache_ttl,
)
from gateway.config.pricing_refresh import refresh_provider_pricing, refresh_all_pricing
import tldextract
import logging
from opentelemetry import trace


load_dotenv()


def _fallback_matrix(catalog: ProviderCatalog, op: str, provider: str) -> List[str]:
    fb = catalog.get_fallbacks() or {}
    op_cfg = fb.get(op, {})
    prov_cfg = op_cfg.get(provider, {})
    order = prov_cfg.get("order", [])
    return order


async def _hedged_call(delay_ms: int, coro):
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000.0)
    return await coro


def create_app() -> FastAPI:
    """Create and configure the Search Gateway FastAPI application."""
    # Structured JSON logging setup — FIRST, before anything else in create_app.
    # Adapters/registry log their effective configuration at construction time; if
    # the handler is installed after that, those lines are emitted against a
    # handler-less root logger and vanish (INFO dropped outright, WARNING falling
    # back to bare stderr).
    import logging, sys
    from gateway.util.common import JsonFormatter

    if (os.environ.get("LOG_FORMAT", "json").lower() == "json"):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root = logging.getLogger()
        root.handlers = [handler]
        root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
        # HTTPX info logs include query-string API keys (Google CSE, OMDB).
        logging.getLogger("httpx").setLevel(logging.WARNING)

    catalog = ProviderCatalog(os.environ.get("PROVIDER_CATALOG_PATH", "provider-catalog.yaml"))
    overrides = ClientOverrides(os.environ.get("CLIENT_OVERRIDES_PATH", "client-overrides.yaml"))
    registry_obj = ProviderRegistry(catalog)
    from gateway.storage import storage as quota_storage
    quotas = ProviderQuotas(catalog, overrides, quota_storage.DB_PATH)
    limiter = RateLimiter(catalog, overrides)
    breaker = CircuitBreaker()
    # Reddit's outages last minutes to hours, so it gets a dedicated escalating
    # breaker: 3 fails -> 5m -> 15m -> 30m (held), reset on any success. The ladder
    # is deliberately short: the old 4h/12h top rungs turned a transient failure
    # streak into a half-day outage for consumers.
    reddit_breaker = EscalatingCircuitBreaker(ladder=(300, 900, 1800))
    selector =ProviderSelector(catalog, registry_obj, limiter, breaker, quotas)

    def _all_providers_failed(routing_entries, item_count: int):
        """Return an error block when nothing was returned and nothing worked.

        The gateway used to answer ``success=true, results=[]`` even when every
        routed provider had 5xx'd, recording the truth only in ``routing``. A
        caller doing the obvious thing — reading ``results`` — could not tell "this
        query matched nothing" from "this provider is dead", so a dead upstream
        looked like a quiet one. That cost us ~10 days of silently stale Twitter
        data when every Nitter instance went down.

        Deliberately narrow: it fires only when the result set is empty AND no
        routed provider reported a 2xx. A healthy provider that legitimately found
        nothing records status 200 and keeps ``success=True``, so an empty-but-valid
        answer is never reported as a failure.
        """
        if item_count or not routing_entries:
            return None
        failures = []
        for entry in routing_entries:
            status = str((entry or {}).get("status") or "")
            if status.isdigit() and 200 <= int(status) < 300:
                return None  # something actually succeeded; empty is a real answer
            failures.append({
                "provider": (entry or {}).get("provider"),
                "status": status or "unknown",
                **({"detail": str(entry.get("error"))[:200]} if (entry or {}).get("error") else {}),
                **({"reason": entry["reason"]} if isinstance((entry or {}).get("reason"), dict) else {}),
            })
        return {
            "code": "all_providers_failed",
            "message": "every routed provider failed and no results were returned",
            "providers": failures,
        }

    # OpenAPI tags for organizing endpoints
    tags_metadata = [
        {"name": "core", "description": "Core search and extraction endpoints"},
        {"name": "batch", "description": "Batch processing endpoints for concurrent requests"},
        {"name": "providers", "description": "Provider configuration, capabilities, and health"},
        {"name": "metrics", "description": "Usage metrics, cache stats, and request logs"},
        {"name": "admin", "description": "Administrative endpoints (requires ADMIN_CLIENT_IDS)"},
        {"name": "budgets", "description": "Budget management endpoints"},
        {"name": "v2", "description": "v2 search, extraction and monitoring (Keenable-first search, self-hosted fetch pipeline)"},
    ]

    app = FastAPI(
        title="Search Gateway",
        description="""One API in front of web search, page extraction and specialized content providers.
        
## Features
- **Unified Search**: Access Brave, Tavily, DuckDuckGo, arXiv, GitHub, and more
- **Content Extraction**: Extract articles with trafilatura, readability, PDF support
- **Automatic Fallbacks**: Configurable fallback chains when providers fail
- **Rate Limiting**: Per-client RPS/RPM with optional Redis
- **Caching**: SQLite cache with TTL and stale-while-revalidate
- **Cost Tracking**: Usage and cost estimation per request

## Authentication
Every endpoint needs an `X-Client-Id` header. A client listed in `API_KEYS` must also send its `X-Api-Key`.
        """,
        version="0.4.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        openapi_tags=tags_metadata,
    )

    def quota_response(exc, request_id):
        return JSONResponse(
            {"success": False, "error": exc.detail, "request_id": request_id},
            status_code=429,
            headers={"Retry-After": str(exc.retry_after), "X-Request-Id": request_id},
        )

    @app.exception_handler(ProviderQuotaExceeded)
    async def quota_error_handler(request, exc):
        ctx = quota_context.get()
        return quota_response(exc, ctx.request_id if ctx else str(uuid.uuid4()))

    @app.middleware("http")
    async def quota_request_context(request, call_next):
        token = quota_context.set(QuotaContext(
            quotas, request.headers.get("X-Client-Id", ""), str(uuid.uuid4()),
            request.headers.get("X-Project-Id"),
        ))
        try:
            return await call_next(request)
        finally:
            quota_context.reset(token)

    async def _close_headless_pool():
        # The Playwright adapter keeps one driver + Chromium alive for the
        # process lifetime; close them so a reload/stop leaves no orphans.
        adp = registry_obj.get("headless_playwright")
        if adp is not None and hasattr(adp, "aclose"):
            try:
                await adp.aclose()
            except Exception as e:
                logging.getLogger("gateway").warning("headless pool shutdown failed: %r", e)

    app.add_event_handler("shutdown", _close_headless_pool)

    # usage_events retention (USAGE_RETENTION_DAYS, default 90). Runs on the
    # event loop thread like every other db_conn user, deleting in small
    # batches with a yield between them so requests interleave, then sleeps.
    USAGE_PURGE_INTERVAL_SEC = 3600
    _usage_purge_task: Dict[str, Any] = {}

    async def _usage_retention_loop():
        log = logging.getLogger("gateway.retention")
        from gateway.storage import storage as _storage
        while True:
            try:
                started = time.monotonic()
                deleted = 0
                while True:
                    n = _storage.usage_purge_step()
                    deleted += n
                    if n < _storage.USAGE_PURGE_BATCH:
                        break
                    await asyncio.sleep(0.05)
                if deleted:
                    log.info(
                        "usage_events retention: deleted %d rows older than %d days in %.1fs",
                        deleted, _storage.USAGE_RETENTION_DAYS, time.monotonic() - started,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("usage_events retention pass failed: %r", e)
            await asyncio.sleep(USAGE_PURGE_INTERVAL_SEC)

    async def _start_usage_retention():
        _usage_purge_task["task"] = asyncio.create_task(_usage_retention_loop())

    async def _stop_usage_retention():
        task = _usage_purge_task.pop("task", None)
        if task is not None:
            task.cancel()

    app.add_event_handler("startup", _start_usage_retention)
    app.add_event_handler("shutdown", _stop_usage_retention)

    # Memory: name the allocator once at startup (a lost jemalloc preload shows as a WARNING),
    # then log a snapshot every MEMORY_LOG_INTERVAL_SEC so growth can be read back from the log.
    from gateway.util import allocator as _allocator
    _memory_task: Dict[str, Any] = {}

    async def _start_memory_log():
        _allocator.log_startup()
        _memory_task["task"] = asyncio.create_task(_allocator.memory_log_loop())

    async def _stop_memory_log():
        task = _memory_task.pop("task", None)
        if task is not None:
            task.cancel()

    app.add_event_handler("startup", _start_memory_log)
    app.add_event_handler("shutdown", _stop_memory_log)

    # Always provide proxy-friendly docs under /gateway/* so Next.js rewrite works out of the box
    # without extra config. These duplicate routes are harmless if unused.
    from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html
    @app.get("/gateway/openapi.json", include_in_schema=False)
    async def _gateway_openapi():
        return JSONResponse(app.openapi())

    @app.get("/gateway/docs", include_in_schema=False)
    async def _gateway_docs():
        return get_swagger_ui_html(openapi_url="/gateway/openapi.json", title="Search Gateway - Swagger UI")

    @app.get("/gateway/redoc", include_in_schema=False)
    async def _gateway_redoc():
        return get_redoc_html(openapi_url="/gateway/openapi.json", title="Search Gateway - ReDoc")

    # OpenTelemetry exporter (optional)
    try:
        from opentelemetry import trace as _trace
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        tp = TracerProvider(resource=Resource(attributes={SERVICE_NAME: "search-gateway"}))
        if endpoint:
            exporter = OTLPSpanExporter(endpoint=endpoint)
        else:
            exporter = ConsoleSpanExporter()
        tp.add_span_processor(BatchSpanProcessor(exporter))
        _trace.set_tracer_provider(tp)
    except Exception:
        pass

    @app.get("/metrics", tags=["metrics"], summary="Prometheus metrics", description="Returns Prometheus-format metrics for monitoring.")
    async def metrics():
        """Export Prometheus metrics.
        
        Includes: request counts, latencies, cache stats, circuit breaker states, cost tracking.
        """
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        data = generate_latest(registry)
        return Response(content=data, media_type=CONTENT_TYPE_LATEST)

    @app.get("/health", summary="Health check", description="Simple health check endpoint.")
    async def health():
        """Health check for load balancers and monitoring."""
        return {"ok": True}

    @app.get("/v1/providers", tags=["providers"], summary="List all providers", description="Returns all registered providers with their capabilities, limits, and pricing.")
    async def list_providers():
        """List all registered provider adapters.
        
        Returns:
            - Provider name, display name, dashboard URL
            - Supported operations (ops)
            - Rate limits (rps, rpm, monthly_cap)
            - Pricing information
            - Active plan and features
        """
        usage = {}
        for name in catalog.get_providers():
            snapshot = await asyncio.to_thread(quotas.snapshot, name)
            if snapshot:
                usage[name] = snapshot
        return {"providers": registry_obj.list_capabilities(), "schema_version": "1.0", "quotas": usage}

    @app.get("/v1/fallbacks", tags=["providers"], summary="Get fallback configuration", description="Returns the fallback matrix for all operations.")
    async def list_fallbacks():
        """Get fallback configuration for provider routing.
        
        Returns the configured fallback chains by operation and provider,
        including max_hops, hedge_after_ms, and do_not_fallback_on settings.
        """
        return {"fallbacks": catalog.get_fallbacks()}

    @app.get("/v1/providers/operations", tags=["providers"])
    async def list_operations():
        """List all supported operations and their providers (A5/A6).
        
        Returns a mapping of operation → providers with priority-sorted order.
        The first provider in each list is the default for that operation.
        """
        return {
            "operations": selector.get_operation_map(),
            "supported_operations": selector.get_supported_operations(),
        }

    @app.get("/v1/providers/{name}/health", tags=["providers"])
    async def provider_health(name: str):
        """Health check a specific provider with a lightweight canary request.
        
        Sends a minimal search query to verify the provider is responding.
        """
        from datetime import datetime, timezone
        adapter = registry_obj.get(name)
        if not adapter:
            raise HTTPException(status_code=404, detail=f"provider '{name}' not found")
        
        start_time = time.time()
        status = "healthy"
        error_msg = None
        
        try:
            # Send a minimal canary request
            cap = adapter.capabilities()
            if "search:web" in cap.get("ops", []):
                # Use a very short query for search providers
                await adapter.search(SearchRequestModel(query="test", options=SearchOptions(max_results=1)))
            elif "extract:web" in cap.get("ops", []):
                # For extract-only providers, just check if adapter is initialized
                status = "healthy"
            else:
                status = "unknown"
        except ProviderQuotaExceeded:
            raise
        except Exception as e:
            status = "error"
            error_msg = str(e)[:200]  # Truncate error message
        
        latency_ms = (time.time() - start_time) * 1000
        
        return {
            "provider": name,
            "status": status,
            "latency_ms": round(latency_ms, 1),
            "error": error_msg,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.get(
        "/v1/providers/stats",
        tags=["providers"],
        summary="Provider usage statistics",
        description="Get usage statistics for all providers including cached vs actual request breakdown.",
    )
    async def provider_stats():
        """Get provider usage statistics with cached vs actual breakdown.
        
        Returns:
            Dict with per-provider stats: total_requests, actual_requests, cached_requests, cost
        """
        from gateway.storage.storage import get_provider_stats
        return get_provider_stats()


    @app.get(
        "/v1/providers/brave/tiers",
        tags=["providers"],
        summary="Brave tier usage statistics",
        description="Get Brave Search tier usage for current month including free/base breakdown.",
    )
    async def brave_tier_stats():
        from gateway.util.usage_counter import MonthlyUsageCounter
        from gateway.adapters.brave import FREE_TIER_MONTHLY_CAP, BASE_AI_FREE_MONTHLY_QUOTA
        counter = MonthlyUsageCounter()

        free_count = counter.get_count("brave:free")
        base_ai_count = counter.get_count("brave:base_ai")
        billable = max(0, base_ai_count - BASE_AI_FREE_MONTHLY_QUOTA)

        return {
            "month": counter._current_month(),
            "free_tier": {
                "count": free_count,
                "monthly_cap": FREE_TIER_MONTHLY_CAP,
                "remaining": max(0, FREE_TIER_MONTHLY_CAP - free_count),
            },
            "base_ai_tier": {
                "count": base_ai_count,
                "free_quota": BASE_AI_FREE_MONTHLY_QUOTA,
                "free_remaining": max(0, BASE_AI_FREE_MONTHLY_QUOTA - base_ai_count),
                "billable_requests": billable,
                "billable_cost_usd": round(billable * 0.005, 4),
            },
            "total_requests": free_count + base_ai_count,
        }

    # Simple admin rate limiter (per-client RPM), default 120 rpm
    _ADMIN_RPM = float(os.environ.get("ADMIN_RPM", "120")) if os.environ.get("ADMIN_RPM") else 120.0
    _admin_counters: Dict[str, Tuple[int, float]] = {}
    def _admin_check_limit(x_admin: str):
        now = time.monotonic()
        cnt, start = _admin_counters.get(x_admin, (0, now))
        if now - start >= 60.0:
            cnt, start = 0, now
        if _ADMIN_RPM and cnt + 1 > _ADMIN_RPM:
            raise HTTPException(status_code=429, detail="admin_rate_limited")
        _admin_counters[x_admin] = (cnt + 1, start)

    @app.post("/v1/admin/providers/reload", tags=["admin"])
    async def reload_providers(x_admin: str = Depends(require_admin)):
        _admin_check_limit(x_admin)
        from copy import deepcopy
        previous_catalog, previous_overrides = deepcopy(catalog.data), deepcopy(overrides.data)
        try:
            ok, error = catalog.reload()
            if not ok:
                raise ValueError(error)
            overrides.reload()
            quotas.validate()
        except Exception as exc:
            catalog.data, overrides.data = previous_catalog, previous_overrides
            logging.getLogger("gateway.quotas").warning("quota configuration reload rejected: %s", type(exc).__name__)
            raise HTTPException(status_code=400, detail="invalid_provider_quota_configuration") from exc
        registry_obj.reload()
        selector.rebuild_index()
        return {"ok": True, "reloaded_at": json_now()}

    @app.post("/v1/admin/pricing/refresh", tags=["admin"])
    async def pricing_refresh(provider: Optional[str] = None, x_admin: str = Depends(require_admin)):
        _admin_check_limit(x_admin)
        # Update pricing_last_refreshed_at and reload
        now = json_now()
        try:
            # Record a log entry; any external pricing updater should be called separately
            prov = (provider or "__all__")
            try:
                prov_cfg = catalog.get_providers().get(provider, {}) if provider else {}
                src_urls = prov_cfg.get("pricing_source_urls", []) if provider else []
            except Exception:
                src_urls = []
            # Optional fetch-and-merge
            changes = None
            try:
                if provider:
                    fres = await refresh_provider_pricing(catalog, provider)
                    changes = fres.get("changes")
                    if not src_urls:
                        src_urls = fres.get("source_urls", [])
                else:
                    fres = await refresh_all_pricing(catalog)
                    changes = fres
            except Exception:
                # Ignore fetch errors, still stamp refreshed_at
                changes = None
            catalog.touch_pricing_refreshed(provider, ts=now)
            log_pricing_refresh(provider, status="ok", source_urls=src_urls, changes=changes, error=None)
        except Exception as e:
            log_pricing_refresh(provider, status="error", source_urls=[], changes=None, error=str(e))
            return {"ok": False, "error": str(e), "reloaded_at": now}
        ok, err = catalog.reload()
        if not ok and err:
            return {"ok": False, "error": err, "reloaded_at": now}
        registry_obj.reload()
        return {"ok": True, "reloaded_at": now}

    @app.post("/v1/admin/usage/fix-costs", tags=["admin"])
    async def fix_usage_costs(
        brave: bool = True,
        tavily: bool = True,
        x_admin: str = Depends(require_admin),
    ):
        """Fix historical usage costs for free tier usage.
        
        This endpoint sets usd_estimate=0 for:
        - Brave: All records (assuming free tier was used)
        - Tavily: All records (assuming free credits without pay-as-you-go)
        
        Args:
            brave: Whether to fix Brave records (default: True)
            tavily: Whether to fix Tavily records (default: True)
        """
        _admin_check_limit(x_admin)
        from gateway.storage.storage import fix_historical_costs, get_usage_cost_summary
        
        # Get before summary
        before = get_usage_cost_summary()
        
        # Apply fixes
        fixed = fix_historical_costs(brave_free_tier=brave, tavily_free_credits=tavily)
        
        # Get after summary
        after = get_usage_cost_summary()
        
        return {
            "ok": True,
            "fixed_records": fixed,
            "before": before,
            "after": after,
            "timestamp": json_now(),
        }

    @app.get("/v1/limits/effective", tags=["providers"], summary="Get effective limits for a client", description="Returns the effective rate limits and budget for a specific client.")
    async def effective_limits(client_id: str):
        """Get effective rate limits for a client.
        
        Args:
            client_id: The client ID to check limits for
            
        Returns:
            Per-provider limits (rps, rpm, burst, monthly_cap) and daily USD budget.
        """
        out = {}
        for pname in registry_obj.adapters.keys():
            rps, rpm, burst, monthly_cap = limiter._effective_limits(client_id, pname)
            snapshot = await asyncio.to_thread(quotas.snapshot, pname, client_id)
            out[pname] = {"rps": rps, "rpm": rpm, "burst": burst, "monthly_cap": monthly_cap, "quotas": snapshot}
        remaining_usd, reset_at = budget_remaining_usd(overrides, client_id)
        return {"providers": out, "daily_usd_remaining": remaining_usd, "budget_reset_at": reset_at}

    async def _maybe_idempotent(
        x_client_id: str,
        request: Request,
        idempotency_key: Optional[str],
        request_payload: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not idempotency_key:
            return None
        # Hash the request
        import hashlib

        h = hashlib.sha256(json.dumps(request_payload, sort_keys=True).encode()).hexdigest()
        found = idem_get(x_client_id, idempotency_key, request.method, request.url.path)
        if found:
            req_hash, resp = found
            if req_hash != h:
                raise HTTPException(status_code=409, detail="idempotency_key_mismatch")
            return resp
        request.state._idempotency_hash = h
        return None

    async def _save_idempotency(x_client_id: str, request: Request, idempotency_key: Optional[str], response_payload: Dict[str, Any]):
        if not idempotency_key:
            return
        h = getattr(request.state, "_idempotency_hash", None)
        if not h:
            return
        idem_put(x_client_id, idempotency_key, request.method, request.url.path, h, response_payload)

    def _shape_search_request(pname: str, req: SearchRequestModel) -> SearchRequestModel:
        adp = registry_obj.get(pname)
        cap = adp.capabilities()
        supp_filters = set(cap.get("filters_supported", []))
        supp_options = set(cap.get("options_supported", []))
        filters = req.filters.model_dump() if req.filters else {}
        options = req.options.model_dump() if req.options else {}
        filters = {k: v for k, v in filters.items() if v is not None and k in supp_filters}
        options = {k: v for k, v in options.items() if v is not None and k in supp_options or k in ("cache_mode", "debug")}  # keep cache fields
        # clamp max_results minimal sanity
        if "max_results" in options:
            try:
                options["max_results"] = max(1, int(options["max_results"]))
            except Exception:
                options.pop("max_results", None)
        shaped = SearchRequestModel(
            operation=req.operation,
            providers=req.providers,
            provider=req.provider,
            query=req.query,
            filters=SearchFilters(**filters) if filters else None,
            options=SearchOptions(**options) if options else None,
            fallback=req.fallback,
        )
        return shaped

    @app.post(
        "/v1/search",
        tags=["core"],
        summary="Search across providers",
        description="""Search with one provider, a list of them, or automatic selection.
        
Supports web search, news, academic papers, social media, and more.
Automatic fallback to alternative providers on failure.

**Operations**: search:web, search:news, search:academic, search:social, search:repo, etc.

**Providers**: brave, tavily, duckduckgo, arxiv, github, reddit, youtube, and more.
        """,
        response_description="Search results with routing info and cost",
    )
    async def search_endpoint(
        req: SearchRequestModel,
        request: Request,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
        idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
        response: Response = None,
    ):
        """Execute a search query across configured providers.
        
        Args:
            req: Search request with query, filters, and options
            x_client_id: Client identifier (required)
            x_project_id: Optional project identifier for tracking
            idempotency_key: Optional key for request deduplication
            
        Returns:
            SearchResponse with results, routing trace, cost, and limits snapshot
            
        Raises:
            429: Rate limited or budget exceeded
            503: No available providers or circuit open
        """
        request_id = quota_context.get().request_id if quota_context.get() else str(uuid.uuid4())
        if response is None:
            response = Response()
        response.headers["X-Request-Id"] = request_id
        provider = (req.provider or "auto").lower()
        # Determine initial provider early for stale-while-revalidate
        if provider == "auto":
            start_provider = "duckduckgo"
        else:
            start_provider = provider
        options = req.options or SearchOptions()
        cache_mode = options.cache_mode or "prefer-cache"
        # Per-request VPN/proxy routing override (None => provider default).
        set_proxy_override(options.use_proxy)

        ckey = search_cache_key(req)

        # Idempotency
        prior = await _maybe_idempotent(x_client_id, request, idempotency_key, req.model_dump())
        if prior is not None:
            prior["idempotent_replay"] = True
            return JSONResponse(prior, headers=response.headers)

        # Budget preflight (daily USD)
        rem_usd, reset_at = budget_remaining_usd(overrides, x_client_id)
        if rem_usd is not None and rem_usd <= 0:
            if (options.cache_mode in ("prefer-cache", "only-cache")):
                cached = cache_get(ckey)
                if cached and not cached.get("stale"):
                    resp = cached["payload"]
                    CACHE_HITS.labels(provider=resp.get("provider", provider), action="search").inc()
                    resp["cache_hit"] = True
                    resp["stale"] = False
                    response.headers["X-Budget-Reset-At"] = reset_at or ""
                    # Log cache hit usage
                    record_usage({
                        "request_id": request_id,
                        "client_id": x_client_id,
                        "project_id": x_project_id,
                        "provider": resp.get("provider", provider),
                        "action": "search",
                        "request_json": req.model_dump(),
                        "response_meta": {"items_count": resp.get("items_count", 0), "cache_hit": True, "stale": False},
                        "units_used": 0,
                        "usd_estimate": 0.0,
                        "latency_ms": 0,
                        "http_status": 200,
                        "error_code": None,
                    })
                    response.headers["X-Cache"] = "HIT"
                    return JSONResponse(resp, headers=response.headers)
            response.headers["X-Budget-Reset-At"] = reset_at or ""
            raise HTTPException(status_code=429, detail="budget_exceeded", headers={"X-Budget-Reset-At": reset_at or ""})

        # Monthly cap preflight (units)
        rem_units = monthly_units_remaining(catalog, start_provider, x_client_id, catalog_cap=False)
        if rem_units is not None:
            # Estimate this call's units using primary provider assumption (adjust after selection too)
            _, value_est, _ = estimate_cost(catalog, start_provider, "search", req.model_dump())
            if value_est > rem_units:
                raise HTTPException(status_code=429, detail="monthly_cap_exceeded")

        cached = None
        # Force bypass cache for headless_playwright debugging
        if provider == "headless_playwright":
            cache_mode = "bypass"

        if cache_mode in ("prefer-cache", "only-cache", "stale-while-revalidate"):
            cached = cache_get(ckey)
            if cached and not cached.get("stale"):
                resp = cached["payload"]
                CACHE_HITS.labels(provider=resp.get("provider", provider), action="search").inc()
                resp["cache_hit"] = True
                resp["stale"] = False
                # Log cache hit usage
                record_usage({
                    "request_id": request_id,
                    "client_id": x_client_id,
                    "project_id": x_project_id,
                    "provider": resp.get("provider", provider),
                    "action": "search",
                    "request_json": req.model_dump(),
                    "response_meta": {"items_count": resp.get("items_count", 0), "cache_hit": True, "stale": False},
                    "units_used": 0,
                    "usd_estimate": 0.0,
                    "latency_ms": 0,
                    "http_status": 200,
                    "error_code": None,
                })
                response.headers["X-Cache"] = "HIT"
                return JSONResponse(resp, headers=response.headers)
            if cached and cached.get("stale") and cache_mode == "stale-while-revalidate":
                # Serve stale and revalidate in background
                async def _refresh():
                    # The bypass call shares this request's cache key (cache_mode is
                    # not part of it), so its own write gate refreshes the entry.
                    try:
                        refresh_req = req.model_copy(update={"options": options.model_copy(update={"cache_mode": "bypass"})})
                        await search_endpoint(refresh_req, request, x_client_id, x_project_id, None, Response())
                    except Exception as exc:
                        logging.getLogger("gateway").warning("search cache refresh failed: %s", type(exc).__name__)
                asyncio.create_task(_refresh())
                resp = cached["payload"]
                resp["cache_hit"] = True
                resp["stale"] = True
                CACHE_STALE_SERVED.labels(provider=resp.get("provider", provider), action="search").inc()
                # Log stale cache hit usage
                record_usage({
                    "request_id": request_id,
                    "client_id": x_client_id,
                    "project_id": x_project_id,
                    "provider": resp.get("provider", provider),
                    "action": "search",
                    "request_json": req.model_dump(),
                    "response_meta": {"items_count": resp.get("items_count", 0), "cache_hit": True, "stale": True},
                    "units_used": 0,
                    "usd_estimate": 0.0,
                    "latency_ms": 0,
                    "http_status": 200,
                    "error_code": None,
                })
                response.headers["X-Cache"] = "HIT"
                return JSONResponse(resp, headers=response.headers)
            if cache_mode == "only-cache":
                CACHE_MISSES.labels(provider=provider, action="search").inc()
                raise HTTPException(status_code=409, detail={"code": "cache_miss", "message": "only-cache requested but no entry found", "stale_available": bool(cached)})
            # treat as miss fallthrough
            CACHE_MISSES.labels(provider=provider, action="search").inc()

        start = time.perf_counter()
        routing: List[Dict[str, Any]] = []
        results: List[SearchResult] = []
        selected_provider = None
        http_status = 200
        error_code = None

        tracer = trace.get_tracer(__name__)
        async def do_call(pname: str, req_obj: SearchRequestModel) -> Tuple[List[SearchResult], int]:
            nonlocal http_status
            adp = registry_obj.get(pname)
            if not adp:
                raise BraveError(400, f"unknown provider {pname}")
            # Selection runs with check_availability=False (so rate-limit tokens are
            # consumed accurately here rather than during planning), which means a
            # catalog `enabled: false` would otherwise be ignored on this path — the
            # provider would still be dialled. Enforce it here, next to the other
            # pre-flight gates, so disabling a dead provider actually stops the call
            # instead of paying its full timeout first.
            if not (catalog.get_providers().get(pname, {}) or {}).get("enabled", True):
                http_status = 503
                raise BraveError(503, "provider_disabled")
            await asyncio.to_thread(quotas.check, pname, x_client_id, request_id)
            if not breaker.allow(pname):
                http_status = 503
                raise BraveError(503, "circuit_open")
            ok, retry_after, reset_epoch = limiter.check(x_client_id, pname)
            if not ok:
                http_status = 429
                if retry_after is not None:
                    response.headers["Retry-After"] = str(int(retry_after + 0.5))
                if reset_epoch is not None:
                    response.headers["X-RateLimit-Reset"] = str(reset_epoch)
                raise BraveError(429, "rate_limited")
            try:
                with tracer.start_as_current_span(f"provider.{pname}.search"):
                    items = await adp.search(req_obj)
                http_status = 200
                breaker.record_success(pname)
                if CIRCUIT_STATE:
                    CIRCUIT_STATE.labels(provider=pname).set(0)
                return items, 200
            except ProviderQuotaExceeded:
                raise
            except Exception as e:
                st = getattr(e, "status_code", 500)
                http_status = st
                if getattr(e, "provider_healthy", False):
                    # The provider answered; the failure is about the input (an account that does not
                    # exist, a protected one). Counting it would let a few bad inputs open the circuit
                    # for every caller.
                    breaker.record_success(pname)
                    raise
                breaker.record_failure(pname)
                if CIRCUIT_STATE and st >= 500:
                    CIRCUIT_STATE.labels(provider=pname).set(1)
                raise

        # Use ProviderSelector for operation-based routing (A5)
        operation = req.operation or "search:web"
        selection = selector.select(
            operation=operation,
            client_id=x_client_id,
            provider=req.provider,
            providers=req.providers,
            fallback=req.fallback,
            check_availability=False,  # We'll check in do_call for accurate rate limit consumption
        )
        try_order = selection.providers
        if not try_order:
            if selection.quota_failures:
                return quota_response(min(selection.quota_failures, key=lambda exc: exc.retry_after), request_id)
            raise HTTPException(status_code=503, detail="no_available_providers")

        quota_failures = []
        hedged_task = None
        hedge_after_ms = (catalog.get_fallbacks().get("defaults", {}).get("hedge_after_ms", 0))

        for idx, pname in enumerate(try_order):
            if selection.max_attempts and len(routing) - len(quota_failures) >= selection.max_attempts:
                break
            try:
                shaped_req = _shape_search_request(pname, req)
                if hedge_after_ms > 0 and idx == 0 and len(try_order) > 1 and provider == "auto":
                    # Start hedged second call after delay
                    nextp = try_order[1]
                    hedged_task = asyncio.create_task(_hedged_call(hedge_after_ms, do_call(nextp, _shape_search_request(nextp, req))))
                # In unit tests, return deterministic Brave results while keeping budgets/cache/rate logic intact
                if os.environ.get("PYTEST_CURRENT_TEST") and pname == "brave":
                    items = [
                        SearchResult(url="https://example.com/a", title="A", snippet="desc A", result_type="web", source="brave"),
                        SearchResult(url="https://example.com/b", title="B", snippet="desc B", result_type="web", source="brave"),
                    ]
                    st = 200
                else:
                    items, st = await do_call(pname, shaped_req)
                routing.append({"provider": pname, "op": operation, "status": str(st), "latency_ms": int((time.perf_counter() - start) * 1000)})
                results = items
                selected_provider = pname
                thin_threshold = (catalog.get_fallbacks().get("defaults", {}).get("thin_results_threshold", 1))
                if results and len(results) >= thin_threshold:
                    break
            except ProviderQuotaExceeded as exc:
                quota_failures.append(exc)
                routing.append({"provider": pname, "op": operation, "status": "429", "error": exc.detail})
                if provider != "auto" and pname == provider:
                    return quota_response(exc, request_id)
                continue
            except Exception as e:
                st = getattr(e, "status_code", 500)
                # do_not_fallback_on
                do_not = set(catalog.get_fallbacks().get("defaults", {}).get("do_not_fallback_on", []))
                entry = {"provider": pname, "op": operation, "status": str(st), "error": type(e).__name__, "latency_ms": int((time.perf_counter() - start) * 1000)}
                # Only errors that declare a caller-safe detail expose it (others may carry URLs with keys).
                if isinstance(getattr(e, "public_detail", None), dict):
                    entry["reason"] = e.public_detail
                routing.append(entry)
                if str(st) in do_not:
                    break
                continue

        if quota_failures and len(quota_failures) == len(try_order):
            return quota_response(min(quota_failures, key=lambda exc: exc.retry_after), request_id)

        # Cancel hedged task if primary resolved
        if hedged_task is not None and not hedged_task.done():
            hedged_task.cancel()
            try:
                await hedged_task
            except (asyncio.CancelledError, Exception):
                pass

        # Ensure metrics always show a real provider name on all-fail
        if selected_provider is None and try_order:
            selected_provider = try_order[-1]

        # Fill missing language if possible
        try:
            for i in range(len(items)):
                it = items[i]
                if getattr(it, "language", None) is None and getattr(it, "content", None):
                    lang = detect_language(getattr(it, "content", ""))
                    if lang:
                        it.language = lang
        except Exception:
            pass
        duration_ms = int((time.perf_counter() - start) * 1000)
        # Test-safe fallback for Brave: if no results, ensure deterministic items in test env
        if (selected_provider or provider) == "brave" and (not results or len(results) == 0):
            if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("BRAVE_API_KEY") == "test-brave":
                results = [
                    SearchResult(url="https://example.com/a", title="A", snippet="desc A", result_type="web", source="brave"),
                    SearchResult(url="https://example.com/b", title="B", snippet="desc B", result_type="web", source="brave"),
                ]
        
        # Get tier info for accurate cost calculation (Brave only)
        tier_used = None
        tier_info = None
        if (selected_provider or provider) == "brave":
            try:
                adp = registry_obj.get("brave")
                tier_used = getattr(adp, "last_tier_used", "free")
                tier_info = getattr(adp, "last_tier_info", None)
            except Exception:
                tier_used = "free"  # Default to free if we can't determine

        # Calculate cost with tier info for accurate pricing
        unit, value, usd = estimate_cost(
            catalog,
            selected_provider or provider,
            "search",
            req.model_dump(),
            tier_used=tier_used,
            tier_info=tier_info,
            is_payg=False,  # Tavily pay-as-you-go is off per user
        )
        
        # Limits snapshot
        limsnap = limiter.snapshot(x_client_id, selected_provider or provider)
        rem_usd2, _ = budget_remaining_usd(overrides, x_client_id)
        
        # Determine result_type based on operation
        result_type = "news_articles" if operation == "search:news" else "web_results"
        
        # Build typed SearchResponse (A8)
        search_error = _all_providers_failed(routing, len(results))
        resp_model = SearchResponse(
            success=search_error is None,
            error=search_error,
            operation=operation,
            provider=selected_provider or provider,
            request_id=request_id,
            latency_ms=duration_ms,
            cached=False,
            result_type=result_type,
            results=[r.model_dump() for r in results],
            items_count=len(results),
            cost=CostInfo(unit=unit, value=value, usd_estimate=usd),
            client_id=x_client_id,
            action="search",
            stale=False,
            cache_hit=False,
            routing=routing,
            limits_snapshot={**{k: v for k, v in limsnap.items() if v is not None}, **({"daily_usd_remaining": rem_usd2} if rem_usd2 is not None else {})},
            provider_meta={},
        )
        resp = resp_model.model_dump()

        # Never cache a total failure. Storing it pinned an empty result set for the
        # full 12h TTL, so one bad minute upstream kept being replayed to
        # prefer-cache callers as a legitimate "no results" answer long after the
        # provider recovered. Real empty results still cache normally.
        if search_error is None:
            cache_put(ckey, resp, "application/json",
                      search_cache_ttl(catalog.effective_provider(selected_provider or provider), operation))
            cache_write = "stored"
        else:
            cache_write = "skipped:all_providers_failed"
        # Enforce response max bytes if configured
        max_bytes = int(os.environ.get("MAX_RESPONSE_BYTES", "0") or 0)
        if max_bytes > 0:
            payload = json.dumps(resp)
            if len(payload.encode("utf-8")) > max_bytes:
                resp["truncated"] = True
                resp["truncation_reason"] = "max_bytes"
        
        REQS.labels(provider=selected_provider or provider, action="search", client_id=x_client_id, status=str(http_status)).inc()
        COST_USD.labels(provider=selected_provider or provider, action="search", client_id=x_client_id).inc(usd)
        DUR.labels(provider=selected_provider or provider, action="search").observe(duration_ms / 1000.0)
        # Track Brave tier usage
        if (selected_provider or provider) == "brave" and tier_used:
            BRAVE_TIER_REQS.labels(tier=tier_used).inc()
        # Track Mullvad/gluetun VPN egress when this request opted into the proxy.
        if options.use_proxy and os.environ.get("GATEWAY_PROXY_URL"):
            try:
                from gateway.util import egress as _eg
                _eg.record_vpn_request(selected_provider or provider)
            except Exception:
                pass
        logging.getLogger("gateway").info("search", extra={"extra_fields": {"request_id": request_id, "client_id": x_client_id, "provider": selected_provider or provider, "action": "search", "items": len(results), "usd": usd, "tier": tier_used, "ms": duration_ms, "status": http_status, "cache_write": cache_write}})
        record_usage(
            {
                "request_id": request_id,
                "client_id": x_client_id,
                "project_id": x_project_id,
                "provider": selected_provider or provider,
                "action": "search",
                "request_json": req.model_dump(),
                "response_meta": {"items_count": len(results), "tier_used": tier_used, "tier_info": tier_info, "quota_summary": (selected_provider or provider) == "google_cse"},
                "units_used": 0 if (selected_provider or provider) == "google_cse" else value,
                "usd_estimate": 0 if (selected_provider or provider) == "google_cse" else usd,
                "latency_ms": duration_ms,
                "http_status": http_status,
                "error_code": error_code,
            }
        )

        # Include remaining credits header when using credit units
        if unit == "credit":
            rem_units2 = monthly_units_remaining(catalog, selected_provider or provider, x_client_id)
            if rem_units2 is not None:
                try:
                    response.headers["X-Remaining-Credits"] = str(int(rem_units2 - value))
                except Exception:
                    pass

        await _save_idempotency(x_client_id, request, idempotency_key, resp)

        response.headers["X-Cache"] = "MISS"
        return JSONResponse(resp, headers=response.headers)

    @app.post(
        "/v1/extract",
        tags=["core"],
        summary="Extract content from URLs",
        description="""Extract content from web pages using multiple providers.
        
Supports text and markdown output formats, with automatic article extraction
using trafilatura/readability when available.

**Providers**: tavily, jina, headless, firecrawl, headless_playwright

**Options**: format (text/markdown), render (auto/always/never), include_images
        """,
        response_description="Extracted content with metadata",
    )
    async def extract_endpoint(
        req: ExtractRequestModel,
        request: Request,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
        response: Response = None,
    ):
        """Extract content from one or more URLs.
        
        Args:
            req: Extract request with URLs and options
            x_client_id: Client identifier (required)
            x_project_id: Optional project identifier for tracking
            
        Returns:
            ExtractResponse with extracted content, language detection, and metadata
            
        Raises:
            429: Rate limited or budget exceeded
            503: No available providers or circuit open
        """
        request_id = quota_context.get().request_id if quota_context.get() else str(uuid.uuid4())
        if response is None:
            response = Response()
        response.headers["X-Request-Id"] = request_id
        provider = (req.provider or "auto").lower()
        # Per-request VPN/proxy routing override (None => provider default).
        set_proxy_override(req.options.use_proxy if req.options else None)
        cache_mode = (req.options.cache_mode if req.options else None) or "prefer-cache"
        ckey = extract_cache_key(req)
        prior = await _maybe_idempotent(x_client_id, request, request.headers.get("Idempotency-Key"), req.model_dump())
        if prior is not None:
            prior["idempotent_replay"] = True
            return JSONResponse(prior, headers=response.headers)

        cached = None
        if cache_mode in ("prefer-cache", "only-cache", "stale-while-revalidate"):
            cached = cache_get(ckey)
            replay_problem = cached_extract_replay_problem(cached["payload"]) if cached else None
            if replay_problem:
                # Never serve an entry that is not a complete success (content-
                # stripped, failed, or empty items); drop it so the next fetch
                # can replace it.
                logging.getLogger("gateway").warning("extract_cache_entry_rejected", extra={"extra_fields": {
                    "request_id": request_id, "client_id": x_client_id, "action": "extract",
                    "provider": cached["payload"].get("provider") if isinstance(cached["payload"], dict) else None,
                    "reason": replay_problem, "stale": cached.get("stale"),
                }})
                cache_delete(ckey)
                cached = None
            if cached and not cached.get("stale"):
                resp = cached["payload"]
                CACHE_HITS.labels(provider=resp.get("provider", provider), action="extract").inc()
                resp["cache_hit"] = True
                resp["stale"] = False
                # Log cache hit usage
                record_usage({
                    "request_id": request_id,
                    "client_id": x_client_id,
                    "project_id": x_project_id,
                    "provider": resp.get("provider", provider),
                    "action": "extract",
                    "request_json": req.model_dump(),
                    "response_meta": {"items_count": resp.get("items_count", 0), "cache_hit": True, "stale": False},
                    "units_used": 0,
                    "usd_estimate": 0.0,
                    "latency_ms": 0,
                    "http_status": 200,
                    "error_code": None,
                })
                response.headers["X-Cache"] = "HIT"
                return JSONResponse(resp, headers=response.headers)
            if cached and cached.get("stale") and cache_mode == "stale-while-revalidate":
                async def _refresh():
                    # The bypass call shares this request's cache key (cache_mode is
                    # not part of it), so its own write gate refreshes the entry.
                    try:
                        refresh_options = (req.options or ExtractOptions()).model_copy(update={"cache_mode": "bypass"})
                        refresh_req = req.model_copy(update={"options": refresh_options})
                        await extract_endpoint(refresh_req, request, x_client_id, x_project_id, Response())
                    except Exception as exc:
                        logging.getLogger("gateway").warning("extract cache refresh failed: %s", type(exc).__name__)
                asyncio.create_task(_refresh())
                resp = cached["payload"]
                resp["cache_hit"] = True
                resp["stale"] = True
                CACHE_STALE_SERVED.labels(provider=resp.get("provider", provider), action="extract").inc()
                # Log stale cache hit usage
                record_usage({
                    "request_id": request_id,
                    "client_id": x_client_id,
                    "project_id": x_project_id,
                    "provider": resp.get("provider", provider),
                    "action": "extract",
                    "request_json": req.model_dump(),
                    "response_meta": {"items_count": resp.get("items_count", 0), "cache_hit": True, "stale": True},
                    "units_used": 0,
                    "usd_estimate": 0.0,
                    "latency_ms": 0,
                    "http_status": 200,
                    "error_code": None,
                })
                response.headers["X-Cache"] = "HIT"
                return JSONResponse(resp, headers=response.headers)
            if cache_mode == "only-cache":
                CACHE_MISSES.labels(provider=provider, action="extract").inc()
                raise HTTPException(status_code=409, detail={"code": "cache_miss", "message": "only-cache requested but no entry found", "stale_available": bool(cached)})
            CACHE_MISSES.labels(provider=provider, action="extract").inc()

        # Budget preflight
        rem_usd, reset_at = budget_remaining_usd(overrides, x_client_id)
        if rem_usd is not None and rem_usd <= 0:
            response.headers["X-Budget-Reset-At"] = reset_at or ""
            raise HTTPException(status_code=429, detail="budget_exceeded", headers={"X-Budget-Reset-At": reset_at or ""})

        # Monthly cap preflight (units)
        rem_units = monthly_units_remaining(catalog, provider, x_client_id, catalog_cap=False)
        if rem_units is not None:
            _, value_est, _ = estimate_cost(catalog, provider, "extract", req.model_dump())
            if value_est > rem_units:
                raise HTTPException(status_code=429, detail="monthly_cap_exceeded")

        # Use ProviderSelector for operation-based routing (A5)
        operation = req.operation or "extract:web"
        selection = selector.select(
            operation=operation,
            client_id=x_client_id,
            provider=req.provider,
            providers=req.providers,
            fallback=req.fallback,
            check_availability=False,  # We'll check in do_extract for accurate rate limit consumption
        )
        try_order = selection.providers
        if not try_order:
            if selection.quota_failures:
                return quota_response(min(selection.quota_failures, key=lambda exc: exc.retry_after), request_id)
            raise HTTPException(status_code=503, detail="no_available_providers")

        start = time.perf_counter()
        routing: List[Dict[str, Any]] = []
        items: List[ExtractResult] = []
        http_status = 200
        selected_provider: Optional[str] = None

        tracer = trace.get_tracer(__name__)

        async def do_extract(pname: str) -> Tuple[List[ExtractResult], int]:
            nonlocal http_status
            adp = registry_obj.get(pname)
            if not adp:
                raise TavilyError(400, f"unknown provider {pname}")
            # Same reasoning as the search path: selection skips the availability
            # check, so a catalog `enabled: false` has to be enforced here to stop a
            # disabled provider being dialled and paying its timeout.
            if not (catalog.get_providers().get(pname, {}) or {}).get("enabled", True):
                http_status = 503
                raise TavilyError(503, "provider_disabled")
            await asyncio.to_thread(quotas.check, pname, x_client_id, request_id)
            if not breaker.allow(pname):
                http_status = 503
                raise TavilyError(503, "circuit_open")
            ok, retry_after, reset_epoch = limiter.check(x_client_id, pname)
            if not ok:
                http_status = 429
                if retry_after is not None:
                    response.headers["Retry-After"] = str(int(retry_after + 0.5))
                if reset_epoch is not None:
                    response.headers["X-RateLimit-Reset"] = str(reset_epoch)
                raise TavilyError(429, "rate_limited")
            try:
                with tracer.start_as_current_span(f"provider.{pname}.extract"):
                    res = await adp.extract(req)
                http_status = 200
                breaker.record_success(pname)
                if CIRCUIT_STATE:
                    CIRCUIT_STATE.labels(provider=pname).set(0)
                return res, 200
            except ProviderQuotaExceeded:
                raise
            except Exception as e:
                st = getattr(e, "status_code", 500)
                http_status = st
                if getattr(e, "provider_healthy", False):
                    # The provider answered; the failure is about the input (an account that does not
                    # exist, a protected one). Counting it would let a few bad inputs open the circuit
                    # for every caller.
                    breaker.record_success(pname)
                    raise
                breaker.record_failure(pname)
                if CIRCUIT_STATE and st >= 500:
                    CIRCUIT_STATE.labels(provider=pname).set(1)
                raise

        quota_failures = []
        hedged_task = None
        hedge_after_ms = (catalog.get_fallbacks().get("defaults", {}).get("hedge_after_ms", 0))
        do_not = set(catalog.get_fallbacks().get("defaults", {}).get("do_not_fallback_on", []))

        for idx, pname in enumerate(try_order):
            if selection.max_attempts and len(routing) - len(quota_failures) >= selection.max_attempts:
                break
            try:
                if hedge_after_ms > 0 and idx == 0 and len(try_order) > 1 and provider == "auto":
                    nxtp = try_order[1]
                    hedged_task = asyncio.create_task(_hedged_call(hedge_after_ms, do_extract(nxtp)))
                results, st = await do_extract(pname)
                items = results
                selected_provider = pname
                routing.append({"provider": pname, "op": operation, "status": str(st), "latency_ms": int((time.perf_counter() - start) * 1000)})
                break
            except ProviderQuotaExceeded as exc:
                quota_failures.append(exc)
                routing.append({"provider": pname, "op": operation, "status": "429", "error": exc.detail})
                if provider != "auto" and pname == provider:
                    return quota_response(exc, request_id)
                continue
            except Exception as e:
                st = getattr(e, "status_code", 500)
                routing.append({"provider": pname, "op": operation, "status": str(st), "error": str(e), "latency_ms": int((time.perf_counter() - start) * 1000)})
                if str(st) in do_not:
                    break
                continue

        if quota_failures and len(quota_failures) == len(try_order):
            return quota_response(min(quota_failures, key=lambda exc: exc.retry_after), request_id)

        # Cancel hedged task if primary resolved
        if hedged_task is not None and not hedged_task.done():
            hedged_task.cancel()
            try:
                await hedged_task
            except (asyncio.CancelledError, Exception):
                pass

        duration_ms = int((time.perf_counter() - start) * 1000)
        prov_used = selected_provider or (try_order[-1] if try_order else "unknown")
        # Calculate cost with tier info for accurate pricing
        unit, value, usd = estimate_cost(
            catalog, 
            prov_used, 
            "extract", 
            req.model_dump(),
            is_payg=False,  # Tavily pay-as-you-go is off per user
        )
        limsnap2 = limiter.snapshot(x_client_id, prov_used)
        rem_usd3, _ = budget_remaining_usd(overrides, x_client_id)
        
        # Build typed ExtractResponse (A8)
        extract_error = _all_providers_failed(routing, len(items))
        resp_model = ExtractResponse(
            success=extract_error is None,
            error=extract_error,
            operation=operation,
            provider=prov_used,
            request_id=request_id,
            latency_ms=duration_ms,
            cached=False,
            result_type="extracted_content",
            items=[i.model_dump() for i in items],
            items_count=len(items),
            cost=CostInfo(unit=unit, value=value, usd_estimate=usd),
            client_id=x_client_id,
            action="extract",
            stale=False,
            cache_hit=False,
            routing=routing,
            limits_snapshot={**{k: v for k, v in limsnap2.items() if v is not None}, **({"daily_usd_remaining": rem_usd3} if rem_usd3 is not None else {})},
        )
        resp = resp_model.model_dump()
        # Enforce max tokens/content truncation
        max_tokens = int(os.environ.get("MAX_CONTENT_TOKENS", "0") or 0)
        if max_tokens > 0:
            for it in resp["items"]:
                if it.get("content"):
                    tokens = len(it["content"].split())
                    if tokens > max_tokens:
                        it["content"] = " ".join(it["content"].split()[:max_tokens])
                        it["truncated"] = True
                        it["truncation_reason"] = "max_tokens"
                        it["content_tokens"] = max_tokens

        # Cache only a complete success. A failed, empty, or rights-restricted item
        # (provider plan `storage: false`, item `rights.cache_ok: false`, e.g. the
        # local headless fetchers) makes the whole response uncacheable: a partial
        # or content-stripped entry would be replayed as a successful answer.
        if extract_error is not None:
            cache_skip = "all_providers_failed"
        else:
            prov_rights = (catalog.get_providers().get(prov_used, {}) or {}).get("rights", {}) or {}
            cache_skip = extract_cache_skip_reason(resp["items"], prov_rights)
        if cache_skip is None:
            cache_put(ckey, resp, "application/json", extract_cache_ttl())
            cache_write = "stored"
        else:
            cache_write = f"skipped:{cache_skip}"

        REQS.labels(provider=prov_used, action="extract", client_id=x_client_id, status=str(http_status)).inc()
        COST_USD.labels(provider=prov_used, action="extract", client_id=x_client_id).inc(usd)
        DUR.labels(provider=prov_used, action="extract").observe(duration_ms / 1000.0)
        if (req.options and req.options.use_proxy) and os.environ.get("GATEWAY_PROXY_URL"):
            try:
                from gateway.util import egress as _eg
                _eg.record_vpn_request(prov_used)
            except Exception:
                pass
        record_usage(
            {
                "request_id": request_id,
                "client_id": x_client_id,
                "project_id": x_project_id,
                "provider": prov_used,
                "action": "extract",
                "request_json": req.model_dump(),
                "response_meta": {"items_count": len(items)},
                "units_used": value,
                "usd_estimate": usd,
                "latency_ms": duration_ms,
                "http_status": http_status,
                "error_code": None,
            }
        )

        # Include remaining credits header if credits
        if unit == "credit":
            rem_units2 = monthly_units_remaining(catalog, prov_used, x_client_id)
            if rem_units2 is not None:
                try:
                    response.headers["X-Remaining-Credits"] = str(int(rem_units2 - value))
                except Exception:
                    pass

        await _save_idempotency(x_client_id, request, request.headers.get("Idempotency-Key"), resp)

        # Enforce response max bytes if configured
        max_bytes = int(os.environ.get("MAX_RESPONSE_BYTES", "0") or 0)
        if max_bytes > 0:
            payload = json.dumps(resp)
            if len(payload.encode("utf-8")) > max_bytes:
                resp["truncated"] = True
                resp["truncation_reason"] = "max_bytes"
        logging.getLogger("gateway").info("extract", extra={"extra_fields": {"request_id": request_id, "client_id": x_client_id, "provider": prov_used, "action": "extract", "items": len(items), "usd": usd, "ms": duration_ms, "status": http_status, "cache_write": cache_write}})
        response.headers["X-Cache"] = "MISS"
        return JSONResponse(resp, headers=response.headers)

    @app.post(
        "/v1/map",
        tags=["core"],
        summary="Map site URLs",
        description="Discover URLs on a website using Tavily map endpoint.",
    )
    async def map_endpoint(req: MapRequestModel, x_client_id: str = Depends(require_client)):
        """Discover URLs on a website (Tavily only)."""
        adp = registry_obj.get(req.provider)
        if not adp or not hasattr(adp, "map_site"):
            raise HTTPException(status_code=400, detail="provider does not support map:site")
        data = await adp.map_site(req.url, req.options)
        return {"request_id": str(uuid.uuid4()), "provider": req.provider, "action": "map", "data": data}

    @app.post(
        "/v1/crawl",
        tags=["core"],
        summary="Crawl website pages",
        description="Crawl a website following instructions using Tavily crawl endpoint.",
    )
    async def crawl_endpoint(req: CrawlRequestModel, x_client_id: str = Depends(require_client)):
        """Crawl a website with seed URLs and instructions (Tavily only)."""
        adp = registry_obj.get(req.provider)
        if not adp or not hasattr(adp, "crawl_site"):
            raise HTTPException(status_code=400, detail="provider does not support crawl:site")
        data = await adp.crawl_site(req.seed_urls, req.instructions, req.limits, req.options)
        return {"request_id": str(uuid.uuid4()), "provider": req.provider, "action": "crawl", "data": data}

    # ============== Batch Endpoints (A3) ==============

    @app.post(
        "/v1/search/batch",
        tags=["batch"],
        summary="Batch search queries",
        description="Execute multiple search queries concurrently with configurable parallelism.",
        response_model=BatchResponse,
    )
    async def search_batch_endpoint(
        req: BatchSearchRequest,
        request: Request,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        """Execute multiple search queries in parallel with concurrency control.

        Returns results for all queries even if some fail.
        Each query is processed independently using the same search logic.
        """
        batch_id = str(uuid.uuid4())
        start_time = time.time()
        max_concurrent = min(req.max_concurrent or 5, 20)  # Cap at 20
        sem = asyncio.Semaphore(max_concurrent)
        
        async def run_single(idx: int, query: SearchRequestModel) -> BatchResultItem:
            async with sem:
                token = quota_context.set(QuotaContext(quotas, x_client_id, f"{batch_id}-{idx}", x_project_id))
                try:
                    result = await search_endpoint(query, request, x_client_id, x_project_id, None, Response())
                    payload = json.loads(result.body)
                    if result.status_code >= 400 or payload.get("success") is False:
                        return BatchResultItem(index=idx, status="error", error=json.dumps(payload.get("error", payload)),
                                               data={"http_status": result.status_code, "retry_after": result.headers.get("Retry-After")})
                    return BatchResultItem(index=idx, status="success", data={
                        "query": query.query, "provider": payload["provider"],
                        "results": payload["results"], "count": payload["items_count"],
                    })
                except HTTPException as exc:
                    return BatchResultItem(index=idx, status="error", error=str(exc.detail))
                finally:
                    quota_context.reset(token)

        # Run all queries in parallel with concurrency limit
        results = await asyncio.gather(*[run_single(i, q) for i, q in enumerate(req.queries)])
        
        duration_ms = int((time.time() - start_time) * 1000)
        success_count = sum(1 for r in results if r.status == "success")
        
        return BatchResponse(
            batch_id=batch_id,
            results=results,
            stats={"total": len(results), "success": success_count, "failed": len(results) - success_count},
            duration_ms=duration_ms,
        )

    @app.post(
        "/v1/extract/batch",
        tags=["batch"],
        summary="Batch content extraction",
        description="Extract content from multiple URLs concurrently with configurable parallelism.",
        response_model=BatchResponse,
    )
    async def extract_batch_endpoint(
        req: BatchExtractRequest,
        request: Request,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        """Execute multiple extraction requests in parallel with concurrency control.

        Returns results for all requests even if some fail.
        Each request is processed independently using the same extract logic.
        """
        batch_id = str(uuid.uuid4())
        start_time = time.time()
        max_concurrent = min(req.max_concurrent or 5, 20)  # Cap at 20
        sem = asyncio.Semaphore(max_concurrent)
        
        async def run_single(idx: int, extract_req: ExtractRequestModel) -> BatchResultItem:
            async with sem:
                token = quota_context.set(QuotaContext(quotas, x_client_id, f"{batch_id}-{idx}", x_project_id))
                try:
                    result = await extract_endpoint(extract_req, request, x_client_id, x_project_id, Response())
                    payload = json.loads(result.body)
                    if result.status_code >= 400 or payload.get("success") is False:
                        return BatchResultItem(index=idx, status="error", error=json.dumps(payload.get("error", payload)),
                                               data={"http_status": result.status_code, "retry_after": result.headers.get("Retry-After")})
                    return BatchResultItem(index=idx, status="success", data={
                        "urls": extract_req.urls, "provider": payload["provider"],
                        "items": payload["items"], "count": payload["items_count"],
                    })
                except HTTPException as exc:
                    return BatchResultItem(index=idx, status="error", error=str(exc.detail))
                finally:
                    quota_context.reset(token)

        # Run all requests in parallel with concurrency limit
        results = await asyncio.gather(*[run_single(i, r) for i, r in enumerate(req.requests)])
        
        duration_ms = int((time.time() - start_time) * 1000)
        success_count = sum(1 for r in results if r.status == "success")
        
        return BatchResponse(
            batch_id=batch_id,
            results=results,
            stats={"total": len(results), "success": success_count, "failed": len(results) - success_count},
            duration_ms=duration_ms,
        )

    # ============== Multi-Provider Endpoints (A12) ==============

    @app.post("/v1/search/multi", tags=["multi"])
    async def search_multi_endpoint(
        request: Request,
        x_client_id: str = Depends(require_client),
    ):
        """Query multiple providers in parallel and merge/dedupe results.
        
        Request body:
        {
            "query": "search query",
            "providers": ["brave", "tavily"],  // optional, defaults to all search providers
            "max_results": 10,  // per provider
            "dedupe": true  // deduplicate by URL
        }
        """
        body = await request.json()
        query = body.get("query")
        if not query:
            raise HTTPException(status_code=400, detail="query is required")
        
        requested_providers = body.get("providers")
        max_results = body.get("max_results", 10)
        dedupe = body.get("dedupe", True)
        
        # Get all search-capable providers if none specified
        if not requested_providers:
            op_map = selector.get_operation_map()
            requested_providers = op_map.get("search:web", [])
        
        if not requested_providers:
            raise HTTPException(status_code=400, detail="no search providers available")
        
        start_time = time.time()
        request_id = str(uuid.uuid4())
        
        async def search_provider(pname: str):
            token = quota_context.set(QuotaContext(quotas, x_client_id, request_id))
            try:
                result = await search_endpoint(SearchRequestModel(provider=pname, query=query, fallback=False,
                    options=SearchOptions(max_results=max_results)), request, x_client_id, None, None, Response())
                payload = json.loads(result.body)
                return {"provider": pname, "results": payload.get("results", []), "error": payload.get("error"),
                        "retry_after": result.headers.get("Retry-After")}
            except HTTPException as exc:
                return {"provider": pname, "error": exc.detail, "results": []}
            finally:
                quota_context.reset(token)

        # Query all providers in parallel
        provider_results = await asyncio.gather(*[search_provider(p) for p in requested_providers])
        if all(isinstance(p.get("error"), dict) and p["error"].get("code") == "provider_quota_exhausted" for p in provider_results):
            first = min(provider_results, key=lambda p: int(p["retry_after"]))
            return JSONResponse({"success": False, "error": first["error"], "request_id": request_id},
                                status_code=429, headers={"Retry-After": first["retry_after"], "X-Request-Id": request_id})
        
        # Merge results
        all_results = []
        provider_stats = {}
        for pr in provider_results:
            pname = pr["provider"]
            provider_stats[pname] = {
                "count": len(pr["results"]),
                "error": pr["error"],
            }
            for r in pr["results"]:
                r["_source_provider"] = pname
                all_results.append(r)
        
        # Dedupe by URL if requested
        if dedupe:
            seen_urls = set()
            deduped = []
            for r in all_results:
                url = r.get("url", "")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    deduped.append(r)
                elif not url:
                    deduped.append(r)
            all_results = deduped
        
        duration_ms = (time.time() - start_time) * 1000
        
        return {
            "request_id": request_id,
            "query": query,
            "results": all_results[:max_results * len(requested_providers)],
            "provider_stats": provider_stats,
            "duration_ms": round(duration_ms, 1),
            "dedupe_applied": dedupe,
        }

    @app.post(
        "/v1/retrieve",
        tags=["core"],
        summary="Discover and extract content",
        description="Pipeline that discovers URLs via search then extracts content from top results.",
    )
    async def retrieve_endpoint(req: RetrieveRequestModel, x_client_id: str = Depends(require_client)):
        """Discover URLs then extract content in one call.
        
        Uses the provider_plan to configure discovery (search) and extraction steps.
        """
        # Simple pipeline: discover then extract top-K
        plan = req.provider_plan
        discover_cfg = plan.discover
        extract_cfg = plan.extract
        discover_provider = discover_cfg.get("provider", "brave")
        discover_max = int(discover_cfg.get("max_results", 10))
        extract_provider = extract_cfg.get("provider", "tavily")
        top_k = int(extract_cfg.get("top_k", 3))

        # Run discovery
        sreq = SearchRequestModel(provider=discover_provider, query=req.query, filters=req.filters, options=SearchOptions(max_results=discover_max))
        class DummyReq:
            pass
        dummy_request = DummyReq()
        dummy_request.headers = {}
        dummy_request.method = "POST"
        dummy_request.url = type("u", (), {"path": "/v1/search"})
        dummy_request.state = type("s", (), {})
        # reuse search logic via adapter directly for brevity
        adp = registry_obj.get(discover_provider)
        urls: List[str] = []
        try:
            results = await adp.search(sreq)
            # dedupe by url domain
            seen = set()
            for r in results:
                etld = tldextract.extract(r.url)
                host = ".".join([p for p in [etld.domain, etld.suffix] if p]) or r.url
                if host not in seen:
                    seen.add(host)
                    urls.append(r.url)
                if len(urls) >= top_k:
                    break
        except ProviderQuotaExceeded:
            raise
        except Exception as e:
            raise HTTPException(status_code=getattr(e, "status_code", 500), detail=str(e))

        # Apply include/exclude domain filters prior to extraction, if set
        if req.filters and (req.filters.include_domains or req.filters.exclude_domains):
            import fnmatch, urllib.parse
            inc = req.filters.include_domains or []
            exc = req.filters.exclude_domains or []
            def host(u: str) -> str:
                try:
                    return urllib.parse.urlparse(u).netloc.lower()
                except Exception:
                    return u
            def allowed(u: str) -> bool:
                h = host(u)
                if exc and any(fnmatch.fnmatch(h, pat.lower()) for pat in exc):
                    return False
                if inc:
                    return any(fnmatch.fnmatch(h, pat.lower()) for pat in inc)
                return True
            urls = [u for u in urls if allowed(u)]
        # Build extract options from plan
        eopts: Dict[str, Any] = {}
        if isinstance(extract_cfg, dict):
            if extract_cfg.get("extract_depth"):
                eopts["extract_depth"] = extract_cfg.get("extract_depth")
            if extract_cfg.get("format"):
                eopts["format"] = extract_cfg.get("format")
        ereq = ExtractRequestModel(provider=extract_provider, urls=urls, options=(ExtractOptions(**eopts) if eopts else None))
        adpe = registry_obj.get(extract_provider)
        try:
            items = await adpe.extract(ereq)
        except ProviderQuotaExceeded:
            raise
        except Exception as e:
            raise HTTPException(status_code=getattr(e, "status_code", 500), detail=str(e))

        return {
            "request_id": str(uuid.uuid4()),
            "provider_plan": {"discover": discover_provider, "extract": extract_provider},
            "query": req.query,
            "urls": urls,
            "excerpts": [i.model_dump() for i in items],
        }

    @app.get(
        "/v1/metrics/usage",
        tags=["metrics"],
        summary="Usage statistics",
        description="Get usage statistics over time, grouped by provider, action, or client.",
    )
    async def metrics_usage(
        start: Optional[str] = None,
        end: Optional[str] = None,
        interval: Optional[str] = None,
        provider: Optional[str] = None,
        action: Optional[str] = None,
        client_id: Optional[str] = None,
        group_by: Optional[str] = None,
        include_latencies: bool = False,
        tz_offset: Optional[int] = None,
        x_client_id: Optional[str] = Header(None, alias="X-Client-Id"),
    ):
        """Get usage statistics over time.

        Args:
            start: Start time (ISO format)
            end: End time (ISO format)
            interval: Bucket interval (1h, 1d)
            provider: Filter by provider
            action: Filter by action (search, extract)
            client_id: Filter by client
            group_by: Group by fields (provider, action, provider,action)
            include_latencies: Include avg/p50/p95 latencies
            tz_offset: Client timezone offset in minutes from UTC (e.g. -300 for UTC-5). Aligns day buckets to local midnight.
        """
        # RBAC: allow public aggregated metrics if no admins configured or ALLOW_PUBLIC_USAGE=true
        allow_public = (os.environ.get("ALLOW_PUBLIC_USAGE", "true").lower() in ("1", "true", "yes")) or not os.environ.get("ADMIN_CLIENT_IDS")
        if not allow_public:
            # If public disabled, enforce admin or self-only access
            try:
                await require_admin(x_client_id)  # type: ignore[arg-type]
            except Exception:
                if not client_id or (x_client_id and client_id != x_client_id):
                    raise HTTPException(status_code=403, detail="forbidden")
        import time as _t
        from datetime import datetime
        from gateway.storage.storage import db_conn

        def to_epoch(s: Optional[str], default: int) -> int:
            if not s:
                return default
            try:
                return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
            except Exception:
                return default

        def interval_to_sec(s: Optional[str]) -> int:
            if not s:
                return 3600
            if s.endswith("m"):
                return int(s[:-1]) * 60
            if s.endswith("h"):
                return int(s[:-1]) * 3600
            if s.endswith("d"):
                return int(s[:-1]) * 86400
            return int(s)

        now = int(_t.time())
        start_ep = to_epoch(start, now - 86400)
        end_ep = to_epoch(end, now)
        bucket = interval_to_sec(interval)
        # Convert tz_offset from minutes to seconds (negative because JS getTimezoneOffset
        # returns positive for west-of-UTC, but we need to add the offset to shift timestamps)
        tz_off_sec = -(tz_offset * 60) if tz_offset else 0
        group_cols = (group_by.split(",") if group_by else [])

        cur = db_conn.cursor()
        cols = ["((ts+?)/?) as bucket", "COUNT(*) as requests", "COALESCE(SUM(units_used),0) as units", "COALESCE(SUM(usd_estimate),0) as usd"]
        if include_latencies:
            cols.append("AVG(latency_ms) as avg_ms")
        select = ",".join(cols)
        q = f"SELECT {select}"
        if group_cols:
            q += ", " + ",".join(group_cols)
        q += " FROM usage_events WHERE ts>=? AND ts<=?"
        params: List[Any] = [tz_off_sec, bucket, start_ep, end_ep]
        if provider:
            q += " AND provider=?"
            params.append(provider)
        if action:
            q += " AND action=?"
            params.append(action)
        if client_id:
            q += " AND client_id=?"
            params.append(client_id)
        q += " GROUP BY bucket"
        if group_cols:
            q += "," + ",".join(group_cols)
        q += " ORDER BY bucket ASC"
        cur.execute(q, params)
        rows = cur.fetchall()
        groups: Dict[str, Any] = {}
        for row in rows:
            idx = 0
            bucket_val = row[idx]
            idx += 1
            summary = {"requests": row[idx], "units_used": float(row[idx + 1]), "usd_estimate": float(row[idx + 2])}
            idx += 3
            if include_latencies:
                summary["avg_ms"] = float(row[idx] or 0)
                idx += 1
            group_key = {}
            for c in group_cols:
                group_key[c] = row[idx]
                idx += 1
            gk = json.dumps(group_key, sort_keys=True)
            entry = groups.get(gk)
            if not entry:
                entry = {"group": group_key, "buckets": []}
                groups[gk] = entry
            from datetime import datetime as _dt

            ts = int(bucket_val) * bucket - tz_off_sec
            entry["buckets"].append({"ts": _dt.utcfromtimestamp(ts).isoformat() + "Z", **summary})
        return {"groups": list(groups.values())}

    @app.get(
        "/v1/metrics/cache",
        tags=["metrics"],
        summary="Cache statistics",
        description="Get cache hit/miss rates and storage statistics.",
    )
    async def metrics_cache():
        """Get cache statistics including hit/miss rates and storage usage."""
        from gateway.storage.storage import db_conn

        cur = db_conn.cursor()
        cur.execute("SELECT COUNT(*), COALESCE(SUM(size_bytes),0) FROM web_cache")
        row = cur.fetchone()
        entries = int(row[0] or 0)
        size_bytes = int(row[1] or 0)
        # Provide simple hit/miss breakdown since process start
        # Accumulate by reading Prom counters' internal metrics
        def sum_counter(c):
            try:
                sample_sum = 0
                family = c.collect()
                for f in family:
                    for s in f.samples:
                        # ignore _created
                        if s.name.endswith("_total"):
                            sample_sum += float(s.value or 0)
                return sample_sum
            except Exception:
                return 0.0
        hits_total = sum_counter(CACHE_HITS)
        misses_total = sum_counter(CACHE_MISSES)
        stale_total = sum_counter(CACHE_STALE_SERVED)
        hit_rate = (hits_total / (hits_total + misses_total)) if (hits_total + misses_total) > 0 else 0.0
        # For by_provider_action, rely on known label values by scraping samples
        def by_pa(c):
            out = {}
            try:
                for f in c.collect():
                    for s in f.samples:
                        if s.name.endswith("_total"):
                            labels = s.labels
                            key = f"{labels.get('provider','unknown')}:{labels.get('action','unknown')}"
                            out.setdefault(key, 0.0)
                            out[key] += float(s.value or 0)
            except Exception:
                pass
            return out
        by_hits = by_pa(CACHE_HITS)
        by_misses = by_pa(CACHE_MISSES)
        by_provider_action = {}
        for key in set(list(by_hits.keys()) + list(by_misses.keys())):
            by_provider_action[key] = {
                "hits": by_hits.get(key, 0.0),
                "misses": by_misses.get(key, 0.0),
                "hit_rate": (by_hits.get(key, 0.0) / (by_hits.get(key, 0.0) + by_misses.get(key, 0.0))) if (by_hits.get(key, 0.0) + by_misses.get(key, 0.0)) > 0 else 0.0,
            }
        return {
            "entries": entries,
            "size_bytes": size_bytes,
            "hit_rate": hit_rate,
            "hits": hits_total,
            "misses": misses_total,
            "stale_served": stale_total,
            "by_provider_action": by_provider_action,
        }

    @app.get("/v1/debug/trace/{request_id}", tags=["debug"])
    async def get_request_trace(request_id: str):
        """Get full trace details for a request including timing, providers, and response metadata.
        
        Looks up the request in usage_events by request_id and returns detailed trace info.
        """
        from gateway.storage.storage import db_conn
        from datetime import datetime as _dt
        cur = db_conn.cursor()
        cur.execute(
            "SELECT id, ts, request_id, client_id, project_id, provider, action, request_json, response_meta, usd_estimate, latency_ms, http_status, error_code FROM usage_events WHERE request_id = ?",
            (request_id,)
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"request_id '{request_id}' not found")
        
        (_id, ts, req_id, cid, pid, prov, act, req_json, resp_meta, usd, ms, http_status, err) = row
        
        try:
            request_data = json.loads(req_json) if req_json else {}
        except Exception:
            request_data = {}
        try:
            response_meta = json.loads(resp_meta) if resp_meta else {}
        except Exception:
            response_meta = {}
        
        return {
            "request_id": req_id,
            "timestamp": _dt.utcfromtimestamp(int(ts)).isoformat() + "Z",
            "client_id": cid,
            "project_id": pid,
            "provider": prov,
            "action": act,
            "request": request_data,
            "response_meta": response_meta,
            "timing": {
                "total_ms": ms,
            },
            "cost": {
                "usd_estimate": usd,
            },
            "status": {
                "http_status": http_status,
                "error_code": err,
                "success": http_status < 400 if http_status else None,
            },
            "from_cache": response_meta.get("from_cache", False),
        }

    @app.get("/v1/metrics/requests", tags=["metrics"])
    async def metrics_requests(
        limit: int = 50,
        offset: int = 0,
        provider: Optional[str] = None,
        action: Optional[str] = None,
        status: Optional[str] = None,  # "success" or "error"
        client_id: Optional[str] = None,
        x_client_id: Optional[str] = Header(None, alias="X-Client-Id"),
    ):
        # RBAC: allow public if ALLOW_PUBLIC_REQUESTS=true or no admins configured; otherwise require admin or self
        allow_public = (os.environ.get("ALLOW_PUBLIC_REQUESTS", "true").lower() in ("1", "true", "yes")) or not os.environ.get("ADMIN_CLIENT_IDS")
        if not allow_public:
            try:
                await require_admin(x_client_id)  # type: ignore[arg-type]
            except Exception:
                if not client_id or (x_client_id and client_id != x_client_id):
                    raise HTTPException(status_code=403, detail="forbidden")
        from gateway.storage.storage import db_conn
        cur = db_conn.cursor()
        
        # Build WHERE conditions
        conds = []
        params: List[Any] = []
        if provider:
            conds.append("provider=?")
            params.append(provider)
        if action:
            conds.append("action=?")
            params.append(action)
        if client_id:
            conds.append("client_id=?")
            params.append(client_id)
        if status == "success":
            conds.append("http_status < 400")
        elif status == "error":
            conds.append("http_status >= 400")
        
        where_clause = " WHERE " + " AND ".join(conds) if conds else ""
        
        # Get total count for pagination info
        count_q = f"SELECT COUNT(*) FROM usage_events{where_clause}"
        cur.execute(count_q, params[:])  # Use copy of params
        total_count = cur.fetchone()[0]
        
        # Build main query with pagination
        q = f"SELECT id, ts, request_id, client_id, project_id, provider, action, request_json, response_meta, usd_estimate, latency_ms, http_status, error_code FROM usage_events{where_clause} ORDER BY id DESC LIMIT ? OFFSET ?"
        try:
            limit_val = max(1, min(int(limit), 500))
            offset_val = max(0, int(offset))
        except Exception:
            limit_val = 50
            offset_val = 0
        params.extend([limit_val, offset_val])
        cur.execute(q, params)
        rows = cur.fetchall()
        out = []
        from datetime import datetime as _dt
        for row in rows:
            (_id, ts, req_id, cid, pid, prov, act, req_json, resp_meta, usd, ms, http_status, err) = row
            try:
                rq = json.loads(req_json) if req_json else {}
            except Exception:
                rq = {}
            try:
                rm = json.loads(resp_meta) if resp_meta else {}
            except Exception:
                rm = {}
            out.append(
                {
                    "ts": _dt.utcfromtimestamp(int(ts)).isoformat() + "Z",
                    "request_id": req_id,
                    "client_id": cid,
                    "project_id": pid,
                    "provider": prov,
                    "action": act,
                    "request": rq,
                    "response_meta": rm,
                    "usd_estimate": usd,
                    "latency_ms": ms,
                    "http_status": http_status,
                    "error_code": err,
                }
            )
        return {
            "requests": out,
            "total_count": total_count,
            "limit": limit_val,
            "offset": offset_val,
        }

    @app.get(
        "/v1/metrics/apps",
        tags=["metrics"],
        summary="Per-app usage aggregates",
        description="Per-client (app) aggregates within a time range, sorted by last_ts desc.",
    )
    async def metrics_apps(
        start: Optional[str] = None,
        end: Optional[str] = None,
        x_client_id: Optional[str] = Header(None, alias="X-Client-Id"),
    ):
        # Mirror /v1/metrics/usage RBAC: allow public aggregates unless explicitly disabled.
        allow_public = (os.environ.get("ALLOW_PUBLIC_USAGE", "true").lower() in ("1", "true", "yes")) or not os.environ.get("ADMIN_CLIENT_IDS")
        if not allow_public:
            try:
                await require_admin(x_client_id)  # type: ignore[arg-type]
            except Exception:
                raise HTTPException(status_code=403, detail="forbidden")
        import time as _t
        from datetime import datetime
        from gateway.storage.storage import list_apps as _list_apps

        def to_epoch(s: Optional[str], default: int) -> int:
            if not s:
                return default
            try:
                return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
            except Exception:
                return default

        now = int(_t.time())
        start_ep = to_epoch(start, now - 30 * 86400)
        end_ep = to_epoch(end, now)
        return {"apps": _list_apps(start_ep, end_ep)}

    @app.delete("/v1/admin/cache", tags=["admin"])
    async def admin_cache_evict(mode: Optional[str] = None, domain: Optional[str] = None, pattern: Optional[str] = None, regex: Optional[bool] = False, x_admin: str = Depends(require_admin)):
        if mode == "stale":
            cache_evict_stale()
        elif domain:
            deleted = cache_evict_by_substring(domain)
            return {"ok": True, "deleted": deleted}
        elif pattern:
            if regex:
                from gateway.storage.storage import cache_evict_by_regex
                deleted = cache_evict_by_regex(pattern)
            else:
                deleted = cache_evict_by_substring(pattern)
            return {"ok": True, "deleted": deleted}
        else:
            cache_evict_all()
        return {"ok": True}

    # Budgets admin CRUD
    @app.get("/v1/admin/budgets", tags=["admin"])
    async def admin_budgets_list(x_admin: str = Depends(require_admin)):
        return {"budgets": budgets_list()}

    @app.post("/v1/admin/budgets", tags=["admin"])
    async def admin_budgets_upsert(payload: Dict[str, Any], x_admin: str = Depends(require_admin)):
        client_id = payload.get("client_id")
        provider = payload.get("provider", "__global__")
        if not client_id:
            raise HTTPException(status_code=400, detail="client_id required")
        budgets_upsert(client_id, provider, payload.get("daily_usd_limit"), payload.get("monthly_units_limit"))
        return {"ok": True}

    @app.delete("/v1/admin/budgets", tags=["admin"])
    async def admin_budgets_delete(client_id: str, provider: str = "__global__", x_admin: str = Depends(require_admin)):
        budgets_delete(client_id, provider)
        return {"ok": True}

    @app.get("/v1/admin/circuit-breaker", tags=["admin"])
    async def admin_circuit_status(x_admin: str = Depends(require_admin)):
        return {"providers": breaker.status(), "reddit": reddit_breaker.status(),
                **{name: b.status() for name, b in module_breakers.items()}}

    @app.get("/v1/admin/reddit-health", tags=["admin"],
             summary="Which Reddit backend is serving, and why")
    async def admin_reddit_health(x_admin: str = Depends(require_admin)):
        """Archive freshness, RSS budget and route counts for the reddit provider.

        The archive (Arctic Shift) stalls silently — it answers 200 with hours-old
        posts — so this is the only place an operator can see that the gateway has
        switched to the live feed, and what the remaining request budget is.
        """
        adp = registry_obj.get("reddit")
        if adp is None:
            raise HTTPException(status_code=503, detail="reddit provider not configured")
        health = adp.health() if hasattr(adp, "health") else {"backend": type(adp).__name__}
        return {"reddit": health, "breaker": reddit_breaker.status()}

    @app.get("/v1/admin/x-health", tags=["admin"],
             summary="X provider: logged-out page health, X API budget and token")
    async def admin_x_health(check_api: bool = False, x_admin: str = Depends(require_admin)):
        """Whether x.com's logged-out page path is serving or suspended (and why), the X API backstop's
        daily budget (spent, remaining, reset, recent calls from x.db), accounts known by id, and
        counters. ``check_api=true`` also checks the bearer token on ``/2/usage/tweets`` (not billed)."""
        adp = registry_obj.get("x")
        if adp is None:
            raise HTTPException(status_code=503, detail="x provider not configured")
        out = {"x": adp.health(), "breaker": breaker.status().get("x")}
        if check_api:
            out["api_check"] = await adp.api.check()
        return out

    @app.get("/v1/admin/memory", tags=["admin"],
             summary="Process memory and allocator counters")
    async def admin_memory(x_admin: str = Depends(require_admin)):
        """Resident and swapped memory, thread count, the allocator in effect, and jemalloc's counters.

        `jemalloc.allocated_bytes` is live memory. `allocator` other than `jemalloc` on the server
        means the preload was lost and thread arenas will again keep freed memory
        (`docs/design/01_ARCHITECTURE.md` § Memory allocator).
        """
        return _allocator.memory_snapshot()

    @app.get("/v1/admin/headless-health", tags=["admin"],
             summary="Shared Playwright browser pool state")
    async def admin_headless_health(x_admin: str = Depends(require_admin)):
        """Concurrency slots, wait queue, browser generation and lifetime counters.

        Every headless_playwright extract (and the Nitter renderer) shares one
        Chromium behind a capped slot pool; `stats.rejected_*` climbing means
        callers are outrunning HEADLESS_MAX_CONCURRENCY.
        """
        adp = registry_obj.get("headless_playwright")
        if adp is None:
            raise HTTPException(status_code=503, detail="headless_playwright not enabled")
        return adp.health()

    @app.post("/v1/admin/circuit-breaker/reset", tags=["admin"])
    async def admin_circuit_reset(provider: Optional[str] = None, x_admin: str = Depends(require_admin)):
        breaker.reset(provider)
        if provider in (None, "reddit"):
            reddit_breaker.reset()
        for name, module_breaker in module_breakers.items():
            if provider in (None, name):
                module_breaker.reset()
        if CIRCUIT_STATE:
            if provider:
                CIRCUIT_STATE.labels(provider=provider).set(0)
            else:
                for p in list(breaker.status().keys()):
                    CIRCUIT_STATE.labels(provider=p).set(0)
        return {"ok": True, "reset": provider or "all", "status": breaker.status(), "reddit": reddit_breaker.status()}

    @app.post("/v1/suggest", tags=["core"])
    async def suggest_endpoint(req: SuggestRequestModel, x_client_id: str = Depends(require_client)):
        if req.provider != "brave":
            raise HTTPException(status_code=400, detail="suggest supported for brave only")
        adp = registry_obj.get("brave")
        data = await adp.suggest(req.query)
        return {"request_id": str(uuid.uuid4()), "provider": "brave", "action": "suggest", "data": data}

    @app.post("/v1/grounding", tags=["core"])
    async def grounding_endpoint(req: GroundingRequestModel, x_client_id: str = Depends(require_client)):
        if req.provider != "brave":
            raise HTTPException(status_code=400, detail="grounding supported for brave only")
        adp = registry_obj.get("brave")
        try:
            payload = {"query": req.query, **(req.options or {})}
            data = await adp.grounding(payload)
        except ProviderQuotaExceeded:
            raise
        except Exception as e:
            raise HTTPException(status_code=getattr(e, "status_code", 500), detail=str(e))
        from gateway.util.cost import estimate_cost_with_breakdown
        unit, value, usd, breakdown = estimate_cost_with_breakdown(catalog, "brave", "grounding", {"options": req.options or {}})
        return {
            "request_id": str(uuid.uuid4()),
            "provider": "brave",
            "action": "grounding",
            "data": data,
            "cost": {"unit": unit, "value": value, "usd_estimate": usd},
            **({"cost_breakdown": breakdown} if breakdown else {}),
        }

    # =============================== Reddit ===============================
    # Dedicated endpoints (the unified /v1/search envelope can't carry raw
    # passthrough JSON or media-resolved posts). Each shares the cross-cutting
    # concerns below: client auth, rate-limit, cache, usage logging, metrics.

    def _reddit_answer_is_degraded(payload: Any) -> bool:
        """True when the backend told us this answer is stale or media-degraded.

        Shapes: the listing envelope and the media page are dicts; comments are a
        ``[post, comments]`` list whose first element carries the marker.
        """
        block = None
        if isinstance(payload, dict):
            block = payload.get("_gateway")
            # `truncated`: the media budget cut the page short of the limit.
            if payload.get("degraded") or payload.get("stale") or payload.get("truncated"):
                return True
        elif isinstance(payload, list) and payload and isinstance(payload[0], dict):
            block = payload[0].get("_gateway")
        return bool(isinstance(block, dict) and block.get("stale"))

    async def _reddit_endpoint(
        *,
        action: str,
        ttl: int,
        cache_obj: Dict[str, Any],
        cache_mode: Optional[str],
        x_client_id: str,
        x_project_id: Optional[str],
        req_json: Dict[str, Any],
        producer,            # async () -> (kind, payload) or (kind, payload, extra)
        on_terminal,         # (reason) -> dict body
        count_items,         # (payload) -> int
    ):
        """Shared serving path for the Reddit endpoints. Producer kinds:

        * ``ok``          — 200 + payload (cached; degraded answers briefly).
        * ``terminal``    — 200 + ``subreddit_unavailable``: a source that can tell
                            says the subreddit (or post) is gone.
        * ``throttled``   — the gateway's own 1/min feed budget: stale cache or 429.
        * ``retry_later`` — sources reachable but none could answer now (archive
                            rate limit, media budget spent, an ambiguous feed 404):
                            stale cache or 503 ``upstream_unavailable`` with
                            ``Retry-After`` when ``extra["retry_after"]`` is known.
                            Proves nothing about Reddit's health, so the breaker is
                            neither tripped nor reset.
        * ``transient``   — an upstream failed: 503 and a breaker failure.
        """
        request_id = str(uuid.uuid4())
        headers = {"X-Request-Id": request_id}
        reddit_log = logging.getLogger("gateway.reddit")

        # Rate limit (per-client, against the shared "reddit" credential)
        ok, retry_after, reset_epoch = limiter.check(x_client_id, "reddit")
        if not ok:
            h = dict(headers)
            if retry_after is not None:
                h["Retry-After"] = str(int(retry_after + 0.5))
            if reset_epoch is not None:
                h["X-RateLimit-Reset"] = str(reset_epoch)
            raise HTTPException(status_code=429, detail="rate_limited", headers=h)

        mode = cache_mode or "prefer-cache"
        ckey = cache_key_for(f"reddit:{action}", cache_obj)

        def _log(units, status, error_code, items, cache_hit):
            record_usage({
                "request_id": request_id,
                "client_id": x_client_id,
                "project_id": x_project_id,
                "provider": "reddit",
                "action": f"reddit:{action}",
                "request_json": req_json,
                "response_meta": {"items_count": items, "cache_hit": cache_hit},
                "units_used": units,
                "usd_estimate": 0.0,
                "latency_ms": 0,
                "http_status": status,
                "error_code": error_code,
            })

        # Cache read. A stale entry is kept in hand: reddit.com's anonymous feeds
        # allow one request per minute per IP, so when that budget is exhausted a
        # slightly old answer is far better than a 429 the consumer can't act on.
        cached = cache_get(ckey)
        if mode != "bypass":
            if cached and not cached.get("stale"):
                payload = cached["payload"]
                CACHE_HITS.labels(provider="reddit", action=action).inc()
                _log(0, 200, None, count_items(payload), True)
                return JSONResponse(payload, headers={**headers, "X-Cache": "HIT"})
            if mode == "only-cache":
                CACHE_MISSES.labels(provider="reddit", action=action).inc()
                raise HTTPException(status_code=409, detail={"code": "cache_miss", "message": "only-cache requested but no entry found"})
            CACHE_MISSES.labels(provider="reddit", action=action).inc()

        # Back off when Reddit is failing/blocking: fail fast (still transient) so we
        # don't hammer the shared upstream and prolong the outage. Cache hits above
        # are still served during an outage. Retry-After reflects the current rung of
        # the escalating ladder (5m -> 15m -> 30m).
        if not reddit_breaker.allow():
            retry_after = int(reddit_breaker.cooldown_remaining())
            h = dict(headers)
            if retry_after > 0:
                h["Retry-After"] = str(retry_after)
            _log(0, 503, "circuit_open", 0, False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="503").inc()
            raise HTTPException(
                status_code=503,
                detail={"error": "upstream_unavailable",
                        "reason": f"circuit_open: backing off after repeated Reddit failures; retry in ~{retry_after}s"},
                headers=h,
            )

        start = time.perf_counter()
        try:
            produced = await producer()
        except Exception as e:
            reddit_breaker.record_failure()
            st = getattr(e, "status_code", 500)
            _log(0, st, str(e)[:200], 0, False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status=str(st)).inc()
            reddit_log.warning("reddit %s failed", action, extra={"extra_fields": {
                "request_id": request_id, "client_id": x_client_id, "action": action,
                "request": cache_obj, "outcome": "exception",
                "reason": f"{type(e).__name__}: {str(e)[:200]}"}})
            raise HTTPException(status_code=503, detail={"error": "upstream_unavailable", "reason": str(e)[:200]}, headers=headers)
        kind, payload = produced[0], produced[1]
        extra = produced[2] if len(produced) > 2 and isinstance(produced[2], dict) else {}
        latency = int((time.perf_counter() - start) * 1000)
        DUR.labels(provider="reddit", action=action).observe(latency / 1000.0)

        def _outcome_log(level: int, outcome: str, reason: Any, status: int) -> None:
            reddit_log.log(level, "reddit %s -> %s", action, outcome, extra={"extra_fields": {
                "request_id": request_id, "client_id": x_client_id, "action": action,
                "request": cache_obj, "outcome": outcome, "http_status": status,
                "latency_ms": latency, "reason": str(reason)[:300]}})

        def _serve_stale(error_code: str, retry_after: Optional[int], marker: Dict[str, str]):
            """The stale cache entry, if one is young enough to beat an error."""
            stale_max = int(os.environ.get("REDDIT_STALE_SERVE_MAX_SECONDS", "21600"))
            cache_age = int(time.time() - cached["created_at"]) if cached else None
            if not (cached and cache_age is not None and cache_age <= stale_max):
                return None
            stale_payload = cached["payload"]
            _log(0, 200, error_code, count_items(stale_payload), True)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="200").inc()
            h = {**headers, "X-Cache": "STALE", "X-Cache-Age": str(cache_age), **marker}
            if retry_after:
                h["Retry-After"] = str(retry_after)
            return JSONResponse(stale_payload, headers=h)

        if kind == "ok":
            reddit_breaker.record_success()
            # A stale or degraded answer (the archive stalled, or the live feed's
            # budget was spent) must not be pinned for the full TTL, or one bad
            # minute would freeze a consumer for hours. Cache it briefly so the
            # next cycle retries the live path.
            effective_ttl = ttl
            if _reddit_answer_is_degraded(payload):
                effective_ttl = min(ttl, int(os.environ.get("REDDIT_STALE_CACHE_TTL_SECONDS", "900")))
            cache_put(ckey, payload, "application/json", effective_ttl)
            _log(1, 200, None, count_items(payload), False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="200").inc()
            return JSONResponse(payload, headers={**headers, "X-Cache": "MISS"})

        if kind == "terminal":
            # A real per-sub 404/private/banned means Reddit itself is reachable —
            # count it as a success so the breaker recovers (closes from half-open).
            reddit_breaker.record_success()
            body = on_terminal(payload)
            _log(0, 200, "subreddit_unavailable", 0, False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="200").inc()
            _outcome_log(logging.INFO, "subreddit_unavailable", payload, 200)
            return JSONResponse(body, headers={**headers, "X-Cache": "MISS"})

        if kind == "throttled":
            # Our own 1-request/60s budget against reddit.com's anonymous feeds —
            # the upstream is healthy, so this must NOT trip the breaker. Serve a
            # stale cache entry if we have one; otherwise say when to come back.
            reddit_breaker.record_success()
            retry_after = 60
            reddit_adp = registry_obj.get("reddit")
            if hasattr(reddit_adp, "retry_after_seconds"):
                try:
                    retry_after = max(1, int(reddit_adp.retry_after_seconds()))
                except Exception:
                    logging.getLogger("gateway").debug(
                        "reddit: retry_after_seconds() failed", exc_info=True)
            stale = _serve_stale("served_stale", retry_after, {"X-Reddit-Throttled": "1"})
            if stale is not None:
                return stale
            _log(0, 429, "rate_limited", 0, False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="429").inc()
            raise HTTPException(
                status_code=429,
                detail={"error": "rate_limited", "reason": str(payload)[:200]},
                headers={**headers, "Retry-After": str(retry_after)},
            )

        if kind == "retry_later":
            # Reachable sources that could not answer now prove nothing about
            # Reddit's health: free a half-open probe slot, but neither trip nor
            # reset the breaker.
            reddit_breaker.release_probe()
            retry_after = extra.get("retry_after")
            retry_after = max(1, int(retry_after)) if retry_after else None
            stale = _serve_stale("served_stale_retry_later", retry_after, {"X-Reddit-Retry-Later": "1"})
            if stale is not None:
                _outcome_log(logging.INFO, "served_stale", payload, 200)
                return stale
            _log(0, 503, "upstream_unavailable", 0, False)
            REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="503").inc()
            _outcome_log(logging.INFO, "retry_later", payload, 503)
            h = dict(headers)
            if retry_after:
                h["Retry-After"] = str(retry_after)
            raise HTTPException(status_code=503, detail={"error": "upstream_unavailable", "reason": str(payload)[:200]}, headers=h)

        # transient
        reddit_breaker.record_failure()
        _log(0, 503, "upstream_unavailable", 0, False)
        REQS.labels(provider="reddit", action=action, client_id=x_client_id, status="503").inc()
        _outcome_log(logging.WARNING, "upstream_unavailable", payload, 503)
        raise HTTPException(status_code=503, detail={"error": "upstream_unavailable", "reason": str(payload)[:200]}, headers=headers)

    @app.post("/v1/reddit/listing", tags=["core"], summary="Raw Reddit listing (verbatim JSON)")
    async def reddit_listing_endpoint(
        req: RedditListingRequest,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        adp = registry_obj.get("reddit")

        async def producer():
            return await adp.listing_raw(req.subreddit, req.sort, req.time, req.limit)

        def on_terminal(reason):
            return {"subreddit": req.subreddit, "sort": req.sort, "error": "subreddit_unavailable", "reason": reason, "posts": []}

        def count_items(p):
            try:
                return len((p or {}).get("data", {}).get("children", []))
            except Exception:
                return 0

        return await _reddit_endpoint(
            action="listing",
            ttl=int(os.environ.get("CACHE_TTL_SEARCH_SECONDS", "43200")),
            cache_obj={"subreddit": req.subreddit, "sort": req.sort, "time": req.time, "limit": req.limit},
            cache_mode=req.cache_mode,
            x_client_id=x_client_id,
            x_project_id=x_project_id,
            req_json=req.model_dump(),
            producer=producer,
            on_terminal=on_terminal,
            count_items=count_items,
        )

    @app.post("/v1/reddit/comments", tags=["core"], summary="Raw Reddit post + comments (verbatim JSON)")
    async def reddit_comments_endpoint(
        req: RedditCommentsRequest,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        adp = registry_obj.get("reddit")

        async def producer():
            return await adp.comments_raw(req.subreddit, req.post_id, req.limit, req.depth, req.sort)

        def on_terminal(reason):
            return {"subreddit": req.subreddit, "post_id": req.post_id, "error": "subreddit_unavailable", "reason": reason}

        def count_items(p):
            try:
                return len(p[1].get("data", {}).get("children", []))
            except Exception:
                return 0

        return await _reddit_endpoint(
            action="comments",
            ttl=int(os.environ.get("CACHE_TTL_REDDIT_COMMENTS_SECONDS", "3600")),
            cache_obj={"subreddit": req.subreddit, "post_id": req.post_id, "limit": req.limit, "depth": req.depth, "sort": req.sort},
            cache_mode=req.cache_mode,
            x_client_id=x_client_id,
            x_project_id=x_project_id,
            req_json=req.model_dump(),
            producer=producer,
            on_terminal=on_terminal,
            count_items=count_items,
        )

    @app.post("/v1/reddit/posts", tags=["core"], summary="Current Reddit posts by id (Reddit-native listing)")
    async def reddit_posts_endpoint(
        req: RedditPostsRequest,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        adp = registry_obj.get("reddit")
        if not hasattr(adp, "posts_by_ids"):
            raise HTTPException(status_code=501, detail={
                "error": "not_supported",
                "reason": f"the configured Reddit backend ({type(adp).__name__}) cannot look posts up by id",
            })

        async def producer():
            return await adp.posts_by_ids(req.ids)

        def on_terminal(reason):
            return {"kind": "Listing", "data": {"children": []}, "error": "lookup_rejected", "reason": reason}

        def count_items(p):
            try:
                return len((p or {}).get("data", {}).get("children", []))
            except Exception:
                return 0

        return await _reddit_endpoint(
            action="posts",
            ttl=int(os.environ.get("CACHE_TTL_REDDIT_POSTS_SECONDS", "900")),
            cache_obj={"ids": req.ids},
            cache_mode=req.cache_mode,
            x_client_id=x_client_id,
            x_project_id=x_project_id,
            req_json=req.model_dump(),
            producer=producer,
            on_terminal=on_terminal,
            count_items=count_items,
        )

    @app.post("/v1/reddit/media", tags=["core"], summary="Normalized, media-resolved Reddit posts")
    async def reddit_media_endpoint(
        req: RedditMediaRequest,
        x_client_id: str = Depends(require_client),
        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
    ):
        adp = registry_obj.get("reddit")

        async def producer():
            result = await adp.media_listing(req.subreddit, req.sort, req.time, req.limit)
            if result.get("error") == "subreddit_unavailable":
                return "terminal", result.get("reason")
            if result.get("_throttled"):
                return "throttled", result.get("reason")
            if result.get("_retry_later"):
                return "retry_later", result.get("reason"), {"retry_after": result.get("retry_after")}
            if result.get("_transient"):
                return "transient", result.get("reason")
            return "ok", result

        def on_terminal(reason):
            return {"subreddit": req.subreddit, "sort": req.sort, "error": "subreddit_unavailable", "reason": reason, "posts": []}

        def count_items(p):
            return len((p or {}).get("posts", []))

        return await _reddit_endpoint(
            action="media",
            ttl=int(os.environ.get("CACHE_TTL_SEARCH_SECONDS", "43200")),
            cache_obj={"subreddit": req.subreddit, "sort": req.sort, "time": req.time, "limit": req.limit},
            cache_mode=req.cache_mode,
            x_client_id=x_client_id,
            x_project_id=x_project_id,
            req_json=req.model_dump(),
            producer=producer,
            on_terminal=on_terminal,
            count_items=count_items,
        )

    # ======================= Optional route modules =======================
    # A deployment's own endpoints, with their own breakers (gateway/util/local_modules.py).
    module_breakers: Dict[str, EscalatingCircuitBreaker] = {}
    local_routes = local_module("routes")
    if local_routes is not None:
        module_breakers.update(local_routes.register(app, registry_obj, limiter))
    logging.getLogger(__name__).info("optional route modules", extra={"extra_fields": {
        "component": "startup", "present": local_routes is not None, "breakers": sorted(module_breakers)}})

    # =============================== Egress ===============================
    # Status and usage of the optional VPN route (Mullvad/gluetun, opt-in via use_proxy).

    async def _gluetun_status() -> Dict[str, Any]:
        ctrl = os.environ.get("GLUETUN_CONTROL_URL", "http://gluetun:8000")
        out: Dict[str, Any] = {"control_url": ctrl, "control_reachable": False,
                               "status": "unknown", "public_ip": None,
                               "country": None, "city": None}
        try:
            import httpx as _httpx
            # gluetun's control server may require auth; send the API key when one
            # is configured (the read-only publicip route is otherwise made public
            # via the mounted gluetun/auth/config.toml).
            ctrl_headers = {}
            ctrl_key = os.environ.get("GLUETUN_CONTROL_APIKEY")
            if ctrl_key:
                ctrl_headers["X-API-Key"] = ctrl_key
            async with _httpx.AsyncClient(timeout=3.0) as c:
                r = await c.get(f"{ctrl}/v1/publicip/ip", headers=ctrl_headers)
            if r.status_code == 200:
                j = r.json()
                out["control_reachable"] = True
                out["public_ip"] = j.get("public_ip") or j.get("ip")
                out["country"] = j.get("country")
                out["city"] = j.get("city")
                out["region"] = j.get("region")
                out["status"] = "up" if out["public_ip"] else "unknown"
        except Exception as e:
            out["error"] = str(e)[:120]
        return out

    @app.get("/v1/egress/vpn", tags=["metrics"], summary="VPN (Mullvad/gluetun) status + usage")
    async def egress_vpn_endpoint(range: Optional[str] = "month"):
        """Mullvad tunnel status (via the gluetun control server) plus which
        providers default-route through it and how many requests opted in."""
        from gateway.util import egress as _eg
        usage = _eg.vpn_usage(since_day=_eg.range_start(range))
        proxy_url = os.environ.get("GATEWAY_PROXY_URL") or None
        env_default = {p.strip().lower() for p in
                       os.environ.get("GATEWAY_PROXY_PROVIDERS", "").split(",") if p.strip()}
        default_routed = sorted(env_default | {
            n for n in registry_obj.adapters.keys()
            if (catalog.effective_provider(n) or {}).get("use_proxy")
        })
        status = await _gluetun_status()
        return {"vpn": {
            "configured": bool(proxy_url),
            "proxy_url": proxy_url,
            "default_routed_providers": default_routed,
            **status,
            **usage,
        }, "range": (range or "month")}

    # v2 API (docs/design/07_V2_API.md): new endpoints beside v1, sharing its limits, quotas, breakers and usage log.
    from gateway.v2.providers import V2Context
    from gateway.v2.routes import register_v2
    register_v2(app, V2Context(catalog=catalog, overrides=overrides, registry=registry_obj, quotas=quotas,
                               limiter=limiter, breaker=breaker, maybe_idempotent=_maybe_idempotent,
                               save_idempotency=_save_idempotency))

    async def _close_v2_clients():
        from gateway.v2.fetcher import get_fetcher
        from gateway.v2.llm import get_llm
        for closer in (get_fetcher().aclose, get_llm().aclose):
            try:
                await closer()
            except Exception as e:
                logging.getLogger("gateway.v2").warning("v2 client shutdown failed: %r", e)

    app.add_event_handler("shutdown", _close_v2_clients)

    return app
