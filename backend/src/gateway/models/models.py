import re
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, Field, field_validator


class SearchFilters(BaseModel):
    include_domains: Optional[List[str]] = None
    exclude_domains: Optional[List[str]] = None
    freshness_days: Optional[int] = None
    country: Optional[str] = None
    lang: Optional[str] = None
    safesearch: Optional[str] = None
    # Social scoping (reddit, lemmy). Without these declared, pydantic dropped
    # them silently and every scoped Reddit search arrived unscoped.
    subreddit: Optional[str] = Field(default=None, description="Scope a social search to one subreddit")
    author: Optional[str] = Field(default=None, description="Scope a social search to one author")


class SearchOptions(BaseModel):
    depth: Optional[Literal["basic", "advanced"]] = None
    max_results: Optional[int] = 10
    return_fields: Optional[List[str]] = None
    cache_mode: Optional[Literal["prefer-cache", "bypass", "only-cache", "stale-while-revalidate"]] = "prefer-cache"
    debug: Optional[bool] = False
    kind: Optional[Literal["web", "news"]] = "web"
    use_proxy: Optional[bool] = None  # route this request through the egress/VPN proxy (overrides provider default)
    # Incremental timelines (x fetch:profile): only posts newer than this post id.
    since_id: Optional[str] = Field(default=None, pattern=r"^\d{1,19}$",
                                    description="Only items newer than this id (x fetch:profile)")


class SearchRequestModel(BaseModel):
    provider: Optional[str] = Field(default="auto", description="Single provider to use, or 'auto' for automatic selection")
    providers: Optional[List[str]] = Field(default=None, description="Ordered list of providers to try")
    operation: Optional[str] = Field(default=None, description="Override operation (e.g., 'search:news')")
    query: str
    filters: Optional[SearchFilters] = None
    options: Optional[SearchOptions] = None
    fallback: Optional[List[str] | bool] = Field(default=None, description="Custom fallback chain, or false to disable fallback")


class ExtractOptions(BaseModel):
    extract_depth: Optional[Literal["basic", "advanced"]] = "basic"
    max_tokens: Optional[int] = None
    format: Optional[Literal["text", "markdown"]] = "text"
    cache_mode: Optional[Literal["prefer-cache", "bypass", "only-cache", "stale-while-revalidate"]] = "prefer-cache"
    render: Optional[Literal["auto", "always", "never"]] = None
    timeout_ms: Optional[int] = None
    respect_robots: Optional[bool] = True
    # Advanced Playwright controls
    wait_until: Optional[Literal["load", "domcontentloaded", "networkidle", "commit"]] = None
    wait_for_selector: Optional[str] = None
    wait_for_text: Optional[str] = None
    wait_for_timeout_ms: Optional[int] = None
    # After load, wait until the page's XHR/fetch requests have been idle for 0.5 s, at most this long.
    wait_for_data_ms: Optional[int] = None
    include_html: Optional[bool] = False
    headers: Optional[Dict[str, str]] = None
    cookies: Optional[List[Dict[str, Any]]] = None
    ignore_https_errors: Optional[bool] = False
    include_console_logs: Optional[bool] = False
    include_network_errors: Optional[bool] = False
    use_proxy: Optional[bool] = None  # route this request through the egress/VPN proxy (overrides provider default)


class ExtractRequestModel(BaseModel):
    provider: Optional[str] = Field(default="auto", description="Single provider to use, or 'auto' for automatic selection")
    providers: Optional[List[str]] = Field(default=None, description="Ordered list of providers to try")
    operation: Optional[str] = Field(default=None, description="Override operation (e.g., 'extract:pdf')")
    urls: List[str]
    options: Optional[ExtractOptions] = None
    fallback: Optional[List[str] | bool] = Field(default=None, description="Custom fallback chain, or false to disable fallback")


class MapRequestModel(BaseModel):
    provider: str = Field(default="tavily")
    url: str
    options: Optional[Dict[str, Any]] = None


class CrawlRequestModel(BaseModel):
    provider: str = Field(default="tavily")
    seed_urls: List[str]
    instructions: Optional[str] = None
    limits: Optional[Dict[str, Any]] = None
    options: Optional[Dict[str, Any]] = None


class RetrievePlan(BaseModel):
    discover: Dict[str, Any]
    extract: Dict[str, Any]


class RetrieveRequestModel(BaseModel):
    query: str
    provider_plan: RetrievePlan
    filters: Optional[SearchFilters] = None
    options: Optional[Dict[str, Any]] = None


class SuggestRequestModel(BaseModel):
    provider: str = Field(default="brave")
    query: str


class GroundingRequestModel(BaseModel):
    provider: str = Field(default="brave")
    query: str
    options: Optional[Dict[str, Any]] = None


class SearchResult(BaseModel):
    url: str
    title: Optional[str] = None
    snippet: Optional[str] = None
    published_at: Optional[str] = None
    result_type: Optional[str] = "web"
    source: Optional[str] = None
    score: Optional[float] = None
    rights: Optional[Dict[str, Any]] = None
    provider_meta: Optional[Dict[str, Any]] = None


class ExtractResult(BaseModel):
    url: str
    title: Optional[str] = None
    content: str
    content_type: str
    content_tokens: Optional[int] = None
    language: Optional[str] = None
    fetched_at: Optional[str] = None
    truncated: Optional[bool] = None
    truncation_reason: Optional[str] = None
    unsafe_html_removed: Optional[bool] = None
    rights: Optional[Dict[str, Any]] = None
    provider_meta: Optional[Dict[str, Any]] = None


# ============== Response Schema Models (A8) ==============

class ResultType(str, Enum):
    """Enumeration of result types for discriminated responses."""
    WEB_RESULTS = "web_results"
    NEWS_ARTICLES = "news_articles"
    EXTRACTED_CONTENT = "extracted_content"
    # Future: academic_papers, movies, tv_shows, books, games, podcasts, videos, wiki_articles


class CostInfo(BaseModel):
    """Cost information for a request."""
    unit: str = Field(..., description="Unit type: 'request', 'credit', 'token'")
    value: float = Field(..., description="Number of units consumed")
    usd_estimate: float = Field(..., description="Estimated USD cost")


class WebResult(BaseModel):
    """Web search result with standard fields."""
    url: str
    title: Optional[str] = None
    snippet: Optional[str] = None
    source: Optional[str] = None
    favicon: Optional[str] = None
    score: Optional[float] = None
    rights: Optional[Dict[str, Any]] = None
    provider_meta: Optional[Dict[str, Any]] = None


class NewsArticle(BaseModel):
    """News article result with news-specific fields."""
    url: str
    title: Optional[str] = None
    snippet: Optional[str] = None
    source: Optional[str] = None
    published_at: Optional[str] = None
    image_url: Optional[str] = None
    author: Optional[str] = None
    rights: Optional[Dict[str, Any]] = None
    provider_meta: Optional[Dict[str, Any]] = None


class GatewayResponse(BaseModel):
    """Common response envelope for all gateway operations."""
    success: bool = Field(default=True, description="Whether the request succeeded")
    operation: str = Field(..., description="Operation performed, e.g. 'search:web'")
    provider: str = Field(..., description="Provider that handled the request")
    request_id: str = Field(..., description="Unique request identifier")
    latency_ms: int = Field(..., description="Total request latency in milliseconds")
    cached: bool = Field(default=False, description="Whether result was served from cache")
    result_type: str = Field(..., description="Type of results: 'web_results', 'news_articles', etc.")
    # Set (with success=False) only when the result set is empty AND every routed
    # provider failed. A genuinely empty result from a healthy provider keeps
    # success=True and leaves this null, so `error` distinguishes "nothing matched"
    # from "nothing worked" without the caller having to parse `routing`.
    error: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Populated when every routed provider failed and no results were returned",
    )


class SearchResponse(GatewayResponse):
    """Response for search operations."""
    result_type: str = Field(default="web_results", description="Type of search results")
    results: List[Union[WebResult, NewsArticle, SearchResult]] = Field(default_factory=list)
    items_count: int = Field(default=0)
    cost: CostInfo
    # Backwards compatibility fields
    client_id: Optional[str] = None
    action: Optional[str] = None
    stale: Optional[bool] = None
    cache_hit: Optional[bool] = None
    routing: Optional[List[Dict[str, Any]]] = None
    limits_snapshot: Optional[Dict[str, Any]] = None
    provider_meta: Optional[Dict[str, Any]] = None


class ExtractResponse(GatewayResponse):
    """Response for extract operations."""
    result_type: str = Field(default="extracted_content", description="Type of extracted results")
    items: List[ExtractResult] = Field(default_factory=list)
    items_count: int = Field(default=0)
    cost: CostInfo
    # Backwards compatibility fields
    client_id: Optional[str] = None
    action: Optional[str] = None
    stale: Optional[bool] = None
    cache_hit: Optional[bool] = None
    routing: Optional[List[Dict[str, Any]]] = None
    limits_snapshot: Optional[Dict[str, Any]] = None


# ============== Batch Models ==============

class BatchSearchRequest(BaseModel):
    """Request for batch search operations."""
    queries: List[SearchRequestModel] = Field(..., description="List of search requests to execute")
    max_concurrent: Optional[int] = Field(default=5, ge=1, le=20, description="Maximum concurrent requests")


class BatchExtractRequest(BaseModel):
    """Request for batch extract operations."""
    requests: List[ExtractRequestModel] = Field(..., description="List of extract requests to execute")
    max_concurrent: Optional[int] = Field(default=5, ge=1, le=20, description="Maximum concurrent requests")


class BatchResultItem(BaseModel):
    """Individual result within a batch response."""
    index: int = Field(..., description="Original index of this request in the batch")
    status: Literal["success", "error"] = Field(..., description="Whether this individual request succeeded")
    data: Optional[Dict[str, Any]] = Field(default=None, description="Result data if successful")
    error: Optional[str] = Field(default=None, description="Error message if failed")


class BatchResponse(BaseModel):
    """Response from batch operations."""
    batch_id: str = Field(..., description="Unique ID for this batch")
    results: List[BatchResultItem] = Field(..., description="Results for each request in order")
    stats: Dict[str, int] = Field(..., description="Summary stats: total, success, failed")
    duration_ms: int = Field(..., description="Total batch execution time in milliseconds")


# ============== Reddit Models ==============

_RedditCacheMode = Literal["prefer-cache", "bypass", "only-cache", "stale-while-revalidate"]


class RedditListingRequest(BaseModel):
    """Raw passthrough listing (Consumer A). Returns Reddit's native listing JSON verbatim."""
    subreddit: str = Field(..., description="Subreddit name, without the r/ prefix")
    sort: Optional[str] = Field(default="hot", description="hot | new | top | controversial | rising (accepts combined 'top:week')")
    time: Optional[str] = Field(default=None, description="hour|day|week|month|year|all (only for top/controversial)")
    limit: Optional[int] = Field(default=100, description="Number of posts (clamped to 100)")
    cache_mode: Optional[_RedditCacheMode] = "prefer-cache"


class RedditCommentsRequest(BaseModel):
    """Raw passthrough post+comments (Consumer A). Returns Reddit's native [post, comments] array verbatim."""
    subreddit: str = Field(..., description="Subreddit name, without the r/ prefix")
    post_id: str = Field(..., description="Reddit post id (t3 base36, without the t3_ prefix)")
    limit: Optional[int] = Field(default=500, description="Comment limit (clamped to 500)")
    depth: Optional[int] = Field(default=5, description="Comment tree depth")
    sort: Optional[str] = Field(default="top", description="top | best | new | controversial | old | qa")
    cache_mode: Optional[_RedditCacheMode] = "prefer-cache"


_REDDIT_POST_ID = re.compile(r"^[0-9a-z]{1,16}$")


class RedditPostsRequest(BaseModel):
    """Current objects and numbers for known posts (re-reading a post's settled score)."""
    ids: List[str] = Field(..., min_length=1, max_length=100,
                           description="Reddit post ids (base36, with or without the t3_ prefix); at most 100")
    cache_mode: Optional[_RedditCacheMode] = "prefer-cache"

    @field_validator("ids")
    @classmethod
    def _normalize_ids(cls, v: List[str]) -> List[str]:
        out: List[str] = []
        for raw in v:
            pid = str(raw).strip().lower()
            if pid.startswith("t3_"):
                pid = pid[3:]
            if not _REDDIT_POST_ID.match(pid):
                raise ValueError(f"not a Reddit post id: {raw!r}")
            if pid not in out:
                out.append(pid)
        return out


class RedditMediaRequest(BaseModel):
    """Normalized, media-resolved listing (Consumer B). limit = target count of media-bearing posts."""
    subreddit: str = Field(..., description="Subreddit name, without the r/ prefix")
    sort: Optional[str] = Field(default="hot", description="hot | new | top | rising (accepts combined 'top:week')")
    time: Optional[str] = Field(default=None, description="hour|day|week|month|year|all (only for top)")
    limit: Optional[int] = Field(default=100, description="Target count of posts that HAVE usable media")
    cache_mode: Optional[_RedditCacheMode] = "prefer-cache"
