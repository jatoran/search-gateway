"""
Operation Categories (A6) and Provider Selection System (A5).

This module defines the standardized operation taxonomy and implements
operation-driven provider routing with explicit user control.
"""

import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from gateway.config.config import ProviderCatalog
    from gateway.config.registry import ProviderRegistry
    from gateway.rate_limit.rate_limit import RateLimiter
    from gateway.rate_limit.breaker import CircuitBreaker


class OperationCategory(str, Enum):
    """Standardized operation taxonomy (A6).
    
    Pattern: {category}:{type}
    """
    # Search operations
    SEARCH_WEB = "search:web"
    SEARCH_NEWS = "search:news"
    SEARCH_ACADEMIC = "search:academic"
    SEARCH_CODE = "search:code"
    SEARCH_SOCIAL = "search:social"      # Reddit, social
    SEARCH_REPO = "search:repo"          # GitHub repos
    SEARCH_ISSUES = "search:issues"      # GitHub issues/PRs
    SEARCH_MOVIE = "search:movie"        # TMDB movies
    SEARCH_TV = "search:tv"              # TMDB TV shows
    SEARCH_PERSON = "search:person"      # TMDB people
    
    # Extract operations  
    EXTRACT_WEB = "extract:web"
    EXTRACT_PDF = "extract:pdf"
    EXTRACT_ARTICLE = "extract:article"
    EXTRACT_STRUCTURED = "extract:structured"  # LLM-powered extraction (Firecrawl)
    
    # Fetch operations
    FETCH_URL = "fetch:url"
    FETCH_FEED = "fetch:feed"
    FETCH_STORY = "fetch:story"      # HackerNews stories
    FETCH_TOP = "fetch:top"          # HackerNews top stories
    FETCH_NEW = "fetch:new"          # HackerNews new stories
    FETCH_BEST = "fetch:best"        # HackerNews best stories
    FETCH_HOTTEST = "fetch:hottest"  # Lobste.rs hottest
    FETCH_NEWEST = "fetch:newest"    # Lobste.rs newest
    FETCH_ACTIVE = "fetch:active"    # Lobste.rs active
    FETCH_PAGE = "fetch:page"        # Wikipedia page data
    FETCH_HEADLINES = "fetch:headlines"  # NewsAPI/GNews
    FETCH_PAPER = "fetch:paper"      # Academic paper by ID
    FETCH_CITATIONS = "fetch:citations"  # S2 citations
    FETCH_REFERENCES = "fetch:references"  # S2 references
    FETCH_WORK = "fetch:work"        # OpenAlex work
    FETCH_AUTHOR = "fetch:author"    # OpenAlex author
    FETCH_INSTITUTION = "fetch:institution"  # OpenAlex institution
    FETCH_REPO = "fetch:repo"        # GitHub repo
    FETCH_SUBREDDIT = "fetch:subreddit"  # Reddit subreddit
    FETCH_POST = "fetch:post"        # Reddit post
    FETCH_PROFILE = "fetch:profile"  # Nitter user profile + timeline
    FETCH_TWEET = "fetch:tweet"      # Nitter single tweet + replies
    FETCH_VIDEO = "fetch:video"      # YouTube video
    FETCH_CHANNEL = "fetch:channel"  # YouTube channel
    FETCH_MOVIE = "fetch:movie"      # TMDB movie
    FETCH_TV = "fetch:tv"            # TMDB TV show
    
    # Crawl operations
    CRAWL_SITE = "crawl:site"
    MAP_SITE = "map:site"
    
    # Media operations
    SEARCH_VIDEO = "search:video"
    SEARCH_IMAGE = "search:image"
    
    # Knowledge operations
    SEARCH_WIKI = "search:wiki"
    
    # AI operations
    AI_GROUNDING = "ai:grounding"
    AI_SEGMENT = "ai:segment"        # Jina Segmenter
    AI_EMBED = "ai:embed"            # Jina Embeddings
    AI_RERANK = "ai:rerank"          # Jina Reranker
    SUGGEST = "suggest"


# Endpoint → default operation mapping
ENDPOINT_DEFAULT_OPERATIONS: Dict[str, str] = {
    "/v1/search": "search:web",
    "/v1/extract": "extract:web",
    "/v1/map": "map:site",
    "/v1/crawl": "crawl:site",
    "/v1/suggest": "suggest",
    "/v1/grounding": "ai:grounding",
}


@dataclass
class ProviderAvailability:
    """Tracks why a provider is available or unavailable."""
    available: bool
    reason: Optional[str] = None  # "missing_api_key", "rate_limited", "circuit_open", "disabled", "not_registered"


@dataclass
class SelectionResult:
    """Result of provider selection."""
    providers: List[str] = field(default_factory=list)
    operation: str = ""
    selection_mode: str = ""  # "explicit_provider", "explicit_list", "operation_based"
    skipped: Dict[str, str] = field(default_factory=dict)  # provider -> reason
    quota_failures: List[Any] = field(default_factory=list)
    max_attempts: Optional[int] = None


class ProviderSelector:
    """Operation-driven provider routing with explicit user control (A5).
    
    Selection algorithm:
    1. If explicit provider specified → use that provider
    2. If providers list specified → use those in order
    3. Else, get providers for operation sorted by priority
    4. Filter out unavailable providers (missing API key, rate limited, circuit open)
    5. Apply fallback chain with max_hops limit
    """
    
    def __init__(
        self,
        catalog: "ProviderCatalog",
        registry: "ProviderRegistry",
        limiter: "RateLimiter",
        breaker: "CircuitBreaker",
        quotas=None,
    ):
        self.catalog = catalog
        self.registry = registry
        self.limiter = limiter
        self.breaker = breaker
        self.quotas = quotas
        self._op_to_providers: Dict[str, List[str]] = {}
        self.rebuild_index()
    
    def rebuild_index(self) -> None:
        """Build operation → providers mapping from catalog."""
        self._op_to_providers.clear()
        for name, cfg in self.catalog.get_providers().items():
            if not cfg.get("enabled", True):
                continue
            # `auto_select: false` keeps a provider out of operation-based (auto)
            # routing; it stays callable by explicit provider name. Used to add v2
            # providers without changing which provider a v1 `auto` request reaches.
            if cfg.get("auto_select") is False:
                continue
            for op in cfg.get("ops", []):
                if op not in self._op_to_providers:
                    self._op_to_providers[op] = []
                self._op_to_providers[op].append(name)
        
        # Sort by priority (lower = higher priority)
        for op, provs in self._op_to_providers.items():
            provs.sort(key=lambda p: self._get_priority(p, op))
    
    def _get_priority(self, provider: str, operation: str) -> int:
        """Get priority for provider+operation (lower = higher priority)."""
        cfg = self.catalog.get_providers().get(provider, {})
        priorities = cfg.get("priority", {})
        return priorities.get(operation, 100)  # Default low priority
    
    def check_availability(
        self, 
        provider: str, 
        client_id: str,
        check_rate_limit: bool = True,
    ) -> ProviderAvailability:
        """Check if provider is available for use.
        
        Args:
            provider: Provider name
            client_id: Client ID for rate limit checks
            check_rate_limit: Whether to check rate limits (can be slow)
        
        Returns:
            ProviderAvailability with status and reason
        """
        # Check if adapter exists
        if not self.registry.get(provider):
            return ProviderAvailability(False, "not_registered")
        
        # Check if enabled
        cfg = self.catalog.get_providers().get(provider, {})
        if not cfg.get("enabled", True):
            return ProviderAvailability(False, "disabled")
        
        # Check API key requirements
        env_keys = cfg.get("env_keys", {}) or {}
        for key_name in env_keys.values():
            if key_name and not os.environ.get(key_name):
                return ProviderAvailability(False, "missing_api_key")
        
        # Check circuit breaker
        if not self.breaker.allow(provider):
            return ProviderAvailability(False, "circuit_open")
        
        # Check rate limit (use snapshot to avoid consuming tokens)
        if check_rate_limit:
            snap = self.limiter.snapshot(client_id, provider)
            # If we have RPM tracking and it's at 0, provider is rate limited
            if snap.get("rpm_remaining") is not None and snap["rpm_remaining"] <= 0:
                return ProviderAvailability(False, "rate_limited")
            # If we have RPS tracking and it's at 0, also rate limited
            if snap.get("rps_remaining") is not None and snap["rps_remaining"] <= 0:
                return ProviderAvailability(False, "rate_limited")
        
        return ProviderAvailability(True)
    
    def select(
        self,
        operation: str,
        client_id: str,
        *,
        provider: Optional[str] = None,
        providers: Optional[List[str]] = None,
        fallback: Optional[List[str] | bool] = None,
        check_availability: bool = True,
    ) -> SelectionResult:
        """Select providers for an operation.
        
        Args:
            operation: The operation to perform (e.g., "search:web")
            client_id: Client ID for availability checks
            provider: Single provider override
            providers: Ordered list of providers to try
            fallback: Custom fallback chain or False to disable
            check_availability: Whether to filter by availability
        
        Returns:
            SelectionResult with ordered list of providers to try
        """
        result = SelectionResult(operation=operation)
        
        # Mode 1: Explicit single provider
        if provider and provider.lower() != "auto":
            base_order = [provider]
            result.selection_mode = "explicit_provider"
        # Mode 2: Explicit providers list
        elif providers:
            base_order = list(providers)
            result.selection_mode = "explicit_list"
        # Mode 3: Operation-based selection
        else:
            base_order = list(self._op_to_providers.get(operation, []))
            result.selection_mode = "operation_based"
        
        if not base_order:
            return result
        
        # Filter out unavailable providers
        available_order: List[str] = []
        for p in base_order:
            if check_availability:
                avail = self.check_availability(p, client_id)
                if avail.available:
                    available_order.append(p)
                else:
                    result.skipped[p] = avail.reason or "unknown"
            else:
                available_order.append(p)
        
        # Apply fallback chain unless disabled
        if fallback is False:
            result.providers = available_order[:1] if available_order else []
            return result
        
        # Extend with custom fallback providers
        if fallback and isinstance(fallback, list):
            for p in fallback:
                if p not in available_order:
                    if check_availability:
                        avail = self.check_availability(p, client_id)
                        if avail.available:
                            available_order.append(p)
                        else:
                            result.skipped[p] = avail.reason or "unknown"
                    else:
                        available_order.append(p)
        
        # Extend with catalog fallback chain for primary provider
        if available_order:
            primary = base_order[0]
            fb_cfg = self.catalog.get_fallbacks() or {}
            op_cfg = fb_cfg.get(operation, {})
            prov_cfg = op_cfg.get(primary, {})
            catalog_fallbacks = prov_cfg.get("order", [])
            
            for p in catalog_fallbacks:
                if p not in available_order:
                    if check_availability:
                        avail = self.check_availability(p, client_id)
                        if avail.available:
                            available_order.append(p)
                        else:
                            result.skipped[p] = avail.reason or "unknown"
                    else:
                        available_order.append(p)
        
        # Exhausted providers do not consume fallback hops. Keep explicit providers
        # so the execution path can serve cache, then return their precise 429.
        if self.quotas and result.selection_mode != "explicit_provider":
            from gateway.storage.quotas import ProviderQuotaExceeded
            from gateway.util.quota import quota_context
            ctx = quota_context.get()
            eligible = []
            for p in available_order:
                if not self.check_availability(p, client_id, check_rate_limit=False).available:
                    continue
                try:
                    self.quotas.check(p, client_id, ctx.request_id if ctx else "")
                    eligible.append(p)
                except ProviderQuotaExceeded as exc:
                    result.quota_failures.append(exc)
                    result.skipped[p] = "provider_quota_exhausted"
            available_order = eligible

        # Apply max_hops limit
        try:
            max_hops = int(self.catalog.get_fallbacks().get("defaults", {}).get("max_hops", 1) or 0)
        except (ValueError, TypeError):
            max_hops = 1
        
        if self.quotas:
            # Preserve candidates in case a quota fills between planning and the
            # upstream reservation. Refusals must not spend fallback hops.
            result.providers = available_order
            result.max_attempts = 1 + max_hops
        else:
            result.providers = available_order[:1 + max_hops]
        return result
    
    def get_providers_for_operation(self, operation: str) -> List[str]:
        """Get all providers that support an operation, sorted by priority."""
        return list(self._op_to_providers.get(operation, []))
    
    def get_supported_operations(self) -> List[str]:
        """Get all operations that have at least one provider."""
        return list(self._op_to_providers.keys())
    
    def get_operation_map(self) -> Dict[str, Dict[str, Any]]:
        """Get full operation → providers mapping with metadata."""
        result: Dict[str, Dict[str, Any]] = {}
        for op in self._op_to_providers:
            providers = self._op_to_providers[op]
            result[op] = {
                "providers": providers,
                "default": providers[0] if providers else None,
                "count": len(providers),
            }
        return result
