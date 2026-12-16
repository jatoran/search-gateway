# Providers & Adapters

This document describes the provider adapter pattern, catalog system, and routing algorithm.

---

## Adapter Pattern

### Base Classes

All providers implement one of two base classes:

| Class | Used For | Authentication |
|-------|----------|----------------|
| `BaseAdapter` | Providers requiring API keys | Manual |
| `NoAuthAdapter` | Free/public APIs | User-Agent only |

### BaseAdapter Structure

```python
from gateway.adapters.base import BaseAdapter, ProviderError

class ExampleAdapter(BaseAdapter):
    name = "example"
    base_url = "https://api.example.com"
    
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key
        self._client = None
    
    @property
    def client(self) -> httpx.AsyncClient:
        if not self._client:
            self._client = httpx.AsyncClient(timeout=15.0)
        return self._client
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:web", "search:news"],
            "filters_supported": ["date", "region"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search",
            headers=headers,
            params={"q": req.query}
        )
        if response.status_code >= 400:
            raise ProviderError(response.status_code, response.text)
        # Parse and return SearchResult[]
```

### Retry Logic

`_request_with_retry()` provides automatic retry with exponential backoff:

- **Retryable errors**: 429 (rate limit), 5xx (server errors), timeout, network errors
- **Non-retryable errors**: 400, 401, 403, 404
- **Backoff formula**: `base_backoff * 2^attempt + random(0, 0.5)`
- **Max retries**: 2 (configurable per adapter)

---

## Provider Catalog

**File**: `provider-catalog.yaml`

### Structure

```yaml
providers:
  brave:
    display_name: "Brave Search"
    dashboard_url: "https://brave.com/search/api/"
    active_plan: "free"
    
    plans:
      free:
        limits:
          rps: 1
          monthly_cap: 15000
        pricing_usd:
          search: 0.003
        rights:
          cache_ok: true
          display_ok: true
          tos_version: "brave-2025"
      
      paid:
        limits:
          rps: 10
          monthly_cap: 1000000
        pricing_usd:
          search: 0.002
    
    ops:
      - search:web
      - search:news
    
    fallback:
      max_hops: 2
      hedge_after_ms: 1000
      do_not_fallback_on: ["401", "403"]
```

### Fields Explained

| Field | Purpose |
|-------|---------|
| `display_name` | Human-readable name for UI |
| `dashboard_url` | Link to provider portal |
| `active_plan` | Which plan is currently active |
| `plans.{name}.limits` | Rate limits: rps, rpm, monthly_cap |
| `plans.{name}.pricing_usd` | Cost per operation (for budgets) |
| `plans.{name}.rights` | Caching/display permissions |
| `ops` | Supported operations |
| `fallback` | Routing behavior on failure |
| `auto_select` | `false` keeps the provider out of v1 `auto` routing (still selectable by name); v2 chains are configured separately ([07_V2_API.md](./07_V2_API.md#provider-chains)) |

---

## Provider request quotas

`backend/src/gateway/storage/quotas.py` enforces every non-null `daily_cap` and `monthly_cap` as an upstream-attempt cap shared by every client using a provider.
These request caps are separate from provider billing credits and the optional per-client budgets in `storage/budgets.py`.
Limits resolve as catalog defaults, then `active_plan.limits`, then non-null `clients.<id>.provider_overrides.<provider>` values.
A plan may set a cap to `null` to remove it; zero blocks all upstream attempts.
A client override changes the threshold checked for that client, never creates a separate counter.

| Provider | Active daily cap | Active monthly cap | Reset timezone |
|---|---:|---:|---|
| google_cse | 100 | none | America/Los_Angeles |
| youtube | 100 | none | America/Los_Angeles |
| google_books | 1000 | none | America/Los_Angeles |
| newsapi | 100 | none | UTC |
| gnews | 100 | none | UTC |
| omdb | 1000 | none | UTC |
| brave | none | 2000 | UTC |
| keenable | none | 100000 | UTC |
| tavily | none | 1000 | UTC |
| firecrawl | none | 500 | UTC |
| nitter | none | 1000 | UTC |

`quota_timezone` is a provider-level IANA timezone and defaults to UTC where the provider's reset rule is unknown.
Daily windows begin at local midnight; monthly windows begin at local midnight on the first of the calendar month.
`America/Los_Angeles` handles daylight saving changes, including 23-hour and 25-hour days.
UTC calendar-month limits are gateway policy, not a claim about an account's provider-specific subscription anniversary.
Nitter remains subject to its existing enabled/disabled setting.
YouTube's configured 100-request cap is a gateway request cap, not a model of YouTube's weighted API units.

`provider_quota_usage` in the existing SQLite database stores counters independently of the 90-day `usage_events` retention policy.
Each check-and-reserve uses its own connection and `BEGIN IMMEDIATE`, increments all applicable windows together, and commits before the upstream attempt.
This works across processes sharing the database; the deployed container currently runs one Uvicorn worker.
The reset boundary is resolved after acquiring the write lock.
Reservations survive errors, cancellation and restarts and are never refunded.
Database failures prevent upstream calls.
Old counter rows remain available for audit; their size grows by at most two rows per capped provider per day.

An uninitialized window is seeded atomically from retained non-cache usage events, excluding quota response summaries and known local refusals.
Historical events only describe what the old gateway recorded: earlier hidden retries, intermediate fallback calls and direct use of the same API key cannot be reconstructed.
The counters cover traffic through this gateway, not calls made outside it.

`backend/src/gateway/util/quota.py:upstream_call` reserves immediately before HTTP attempts in BaseAdapter, Brave and Tavily, before each Nitter renderer attempt, and before each x page read and X API call.
Retries, multi-URL extraction, batch calls, health canaries, map/crawl and retrieve therefore use the same provider counter.
Cache hits and idempotent replays consume no reservations; a stale-cache background refresh does consume reservations if it reaches upstream.
New adapters with request caps must use this boundary for every upstream attempt.

An explicitly named exhausted provider returns HTTP 429 with `success: false`, an `error.code` of `provider_quota_exhausted`, provider, period, cap, used count, timezone and UTC `reset_at`.
`Retry-After` is the ceiling of seconds until all exhausted windows for that provider reset.
Automatic routing and ordered provider lists skip exhausted providers without spending fallback hops; the final reservation rechecks availability under concurrency.
If all eligible providers are exhausted, the response uses the earliest provider retry time.
Local quota refusals do not trip upstream circuit breakers and are never cached.
Batch endpoints retain their aggregate response contract and include per-item HTTP status and retry delay in error data.

`GET /v1/providers` includes a `quotas` map with used/cap/reset values without making upstream calls.
`GET /v1/limits/effective?client_id=<id>` includes the same counters with that client's effective caps.
Each refusal increments durable diagnostic counters; structured refusal logs emit at most once per provider/window per minute and report suppressed counts.
Reservation logs include the request ID and client ID.
The gateway container retains five 10 MB Docker log files.

Google CSE billing uses the reserved daily ordinal: attempts 1-100 cost zero and later attempts cost $0.005 each, independent of `active_plan` or a higher client cap.
Every Google attempt writes its own usage event, including failures and calls followed by fallback; the response summary carries zero additional accounting cost to avoid double counting.
Error attempts are conservatively estimated as billable after the allowance because an upstream timeout does not prove the query was unbilled.
Historical USD estimates are not rewritten.
Google's published allowance and price are documented in the [Custom Search JSON API pricing](https://developers.google.com/custom-search/v1/overview#pricing).

## Operation Taxonomy

**File**: `backend/src/gateway/config/operations.py`

Operations follow the pattern `{category}:{type}`:

### Search Operations
- `search:web` → General web search
- `search:news` → News articles
- `search:academic` → Research papers
- `search:code` → Code repositories
- `search:social` → Social media posts
- `search:video`, `search:image`

### Extract Operations
- `extract:web` → Scrape URL content
- `extract:article` → Article text extraction
- `extract:structured` → LLM-powered data extraction

### Site Operations
- `map:site` → Discover URLs (sitemap crawl)
- `crawl:site` → Multi-page async crawl

### AI Operations
- `ai:grounding` → RAG with search results
- `ai:segment` → Text segmentation
- `ai:embed` → Generate embeddings

---

## Provider Selection Algorithm

**ProviderSelector.select()** implements the routing logic:

```python
def select(
    operation: str,              # "search:web"
    client_id: str,
    provider: Optional[str] = None,
    providers: Optional[List[str]] = None,
    fallback: bool | List[str] = True,
) -> SelectionResult:
    
    # Step 1: Explicit provider override
    if provider:
        if not self.check_availability(provider, client_id).available:
            raise HTTPException(429, "provider_unavailable")
        return SelectionResult(providers=[provider])
    
    # Step 2: Explicit provider list
    if providers:
        available = [
            p for p in providers
            if self.check_availability(p, client_id).available
        ]
        return SelectionResult(providers=available)
    
    # Step 3: Auto-select from operation map
    candidates = self.get_providers_for_operation(operation)
    
    # Step 4: Filter by availability
    available = []
    for p in candidates:
        avail = self.check_availability(p, client_id)
        if avail.available:
            available.append(p)
    
    # Step 5: Apply fallback configuration
    if fallback is False:
        available = available[:1]  # Only primary provider
    elif isinstance(fallback, list):
        available = [p for p in available if p in fallback]
    
    return SelectionResult(providers=available)
```

### Availability Checks

```python
def check_availability(provider: str, client_id: str) -> ProviderAvailability:
    # 1. Check circuit breaker
    if breaker.is_open(provider):
        return ProviderAvailability(False, "circuit_open")
    
    # 2. Check rate limit (optional - can be slow)
    if check_rate_limit:
        allowed, retry_after, _ = limiter.check(client_id, provider)
        if not allowed:
            return ProviderAvailability(False, f"rate_limited (retry_after={retry_after}s)")
    
    # 3. Check if adapter exists
    adapter = registry.get(provider)
    if not adapter:
        return ProviderAvailability(False, "adapter_not_found")
    
    return ProviderAvailability(True)
```

---

## Fallback Chains

When a provider fails, the gateway automatically tries fallback providers:

**Example**: `search:web` chain
1. **brave** (primary) → 429 rate limited
2. **tavily** (fallback) → Success ✓

**Fallback Configuration**:
```yaml
brave:
  fallback:
    max_hops: 2                    # Max fallback attempts
    hedge_after_ms: 1000           # Hedge with parallel request after 1s
    do_not_fallback_on: ["401"]    # Don't fallback on auth errors
```

**Example with Hedging**:
```python
# Request to slow provider
start = time.time()
coro = adapter.search(query)

# After 1s, start parallel request to fallback
async def hedged():
    await asyncio.sleep(1.0)
    return await fallback_adapter.search(query)

# Race both requests
result = await asyncio.first_completed([coro, hedged()])
```

---

## Provider Registry

**File**: `backend/src/gateway/config/registry.py`

The registry instantiates all adapters:

```python
class ProviderRegistry:
    def __init__(self, catalog: ProviderCatalog):
        self.catalog = catalog
        self.adapters = {}
        self.reload()
    
    def reload(self):
        self.adapters = {
            'brave': BraveAdapter(api_key=os.getenv('BRAVE_API_KEY')),
            'tavily': TavilyAdapter(api_key=os.getenv('TAVILY_API_KEY')),
            'firecrawl': FirecrawlAdapter(api_key=os.getenv('FIRECRAWL_API_KEY')),
            # ... one per provider
        }
```

### Adapter Inventory

| Category | Providers |
|----------|-----------|
| **Search** | Keenable, Brave, Tavily, Google CSE, DuckDuckGo |
| **Extract** | Firecrawl, Jina, Headless, Headless Playwright |
| **Academic** | arXiv, Semantic Scholar, OpenAlex, Unpaywall |
| **Social** | Reddit (live reddit.com session + Arctic Shift archive + public Atom feeds, routed by health), GitHub, HackerNews, Lobsters, Lemmy, X (x.com's public pages + capped X API backstop) |
| **News** | NewsAPI, Google News |
| **Media** | YouTube, TMDB, OMDB, IGDB, MusicBrainz, Podcast Index, Comic Vine |
| **Discovery** | Wikipedia, Google Books |

---

## Adding a New Provider

### 1. Create Adapter

`backend/src/gateway/adapters/newprovider.py`:

```python
from gateway.adapters.base import BaseAdapter
from gateway.models.requests import SearchRequestModel
from gateway.models.responses import SearchResult

class NewProviderAdapter(BaseAdapter):
    name = "newprovider"
    base_url = "https://api.newprovider.com"
    
    def __init__(self, api_key: str):
        self.api_key = api_key
    
    def capabilities(self):
        return {"ops": ["search:web"]}
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        # Implementation
        pass
```

### 2. Register in Registry

`backend/src/gateway/config/registry.py`:

```python
from gateway.adapters.newprovider import NewProviderAdapter

def reload(self):
    self.adapters['newprovider'] = NewProviderAdapter(
        api_key=os.getenv('NEWPROVIDER_API_KEY')
    )
```

### 3. Add to Catalog

`backend/config/provider-catalog.yaml`:

```yaml
providers:
  newprovider:
    display_name: "New Provider"
    active_plan: "free"
    plans:
      free:
        limits:
          rps: 5
          monthly_cap: 10000
        pricing_usd:
          search: 0.001
    ops:
      - search:web
```

### 4. Add API Key

`.env`:
```
NEWPROVIDER_API_KEY=your_api_key_here
```

---

## Provider-Specific Features

### Keenable
- **Role:** v2's primary web and news search engine and the fetch tier used when the gateway's own fetch fails ([07_V2_API.md](./07_V2_API.md)).
  - In v1 it has `auto_select: false`: reachable only as `provider: "keenable"`, never chosen by `auto`.
- **Operations:** `search:web`, `search:news`, `extract:web` (`backend/src/gateway/adapters/keenable.py`).
- **Query translation:**
  - The query passes through unchanged; a single `site:` operator or `include_domains` entry becomes the `site` parameter, and a path-scoped `site:host/path` stays inline.
  - `freshness_days` becomes `published_after: "<n>d"`; windows of 180 days or more are back-filled without the filter when fewer than five results return.
  - Results on `cards.keenable.ai` (Keenable's own profile pages) are dropped.
- **Fetch:** `POST /v1/fetch` with one URL returns Markdown of Keenable's indexed copy or a live read, with `usage.sku` (`fetch` for the indexed copy, `fetch.live` for a live read).
  - `retrieval.max_age_hours` bounds the copy: an indexed copy younger than that many hours, else a live read; `0` always reads live (`live=True`), `-1` reads only the indexed copy (404 `not_stored` without one), and omitting it takes any usable indexed copy.
  - With a bound, `stale: true` marks an older indexed copy Keenable returned because its fresh read failed.
  - v2 sends the request's `max_age_s` as the bound ([07_V2_API.md § Fetch tiers](./07_V2_API.md#fetch-tiers)); v1 `provider: "keenable"` reads the indexed copy, then live.
  - The deprecated `GET /v1/fetch` (sunset 2027-03-01) refuses `max_age_hours` (400 `unknown_parameter`).
  - A page Keenable cannot read (`target_*`, `page_not_found`, `not_stored`, `content_not_extracted`) raises `KeenablePageError`, which never counts toward the circuit breaker.
- **Limits:** 10 requests per second per organization (the adapter paces calls 125 ms apart and the catalog limits clients to 8 rps); 100,000 requests a month, one per search or fetch.
- **Rights:** results are marked `cache_ok: false` because Keenable's storage terms are unpublished.
- **Key:** `KEENABLE_API_KEY`.

### Brave Search
- **Tier Detection**: Automatically detects free vs base_ai tier from API responses
- **Metrics**: Tracks per-tier usage (`BRAVE_TIER_REQS`)
- **Features**: Goggles support, freshness filters
- **Freshness:** `BraveAdapter.freshness_param` maps days to Brave's accepted values (`pd`, `pw`, `pm`, `py`, or a `YYYY-MM-DDtoYYYY-MM-DD` range).
  - v2 sends that value (`strict_freshness=True`); v1 still sends its historical `<n>d` value, which Brave does not document.

### Tavily
- **Extract response:** Tavily returns `results` (`url`, `raw_content`) and `failed_results` (`url`, `error`); each failed URL becomes an item with `content_type: "error"`.
  - Before 2026-10-23 the adapter read a non-existent `items` key, so all 1,957 production Tavily extract calls in the preceding 60 days returned no items.

### Firecrawl
- **Operations**: `extract:web`, `map:site`, `crawl:site`, `extract:structured`
- **LLM Extraction**: Supports schema-based data extraction
- **Async Crawl**: Returns job ID for background crawling

### Jina AI

`JinaAdapter.extract` accepts the gateway's `ExtractRequestModel` and returns one result per URL, while preserving direct single-URL adapter calls.
This allows automatic extraction to fall through to Jina when Tavily or Firecrawl has exhausted its shared quota.
- **Reader**: Converts any URL to markdown (`r.jina.ai/{url}`)
- **Grounding**: RAG with search results
- **Segmentation**: Semantic chunking
- **Embeddings**: `jina-embeddings-v3`

### Headless (Local)
- **No API Key**: Runs locally with httpx + trafilatura
- **Article Extraction**: Uses readability + trafilatura
- **Render Detection**: Auto-detects JS-required pages
- **Zero Cost**: Perfect for development
- **Markdown Sanitization**: When `format: "markdown"` is requested, HTML is aggressively cleaned before conversion:
  - Removes all `<script>`, `<style>`, `<noscript>` tags
  - Strips navigation, header, and footer elements
  - Removes inline `style` attributes
  - Removes all `data-*` attributes (serialized application state)
  - Ensures clean, content-focused output without embedded JavaScript or CSS

### Headless Playwright
- **Browser Automation**: Uses Playwright for full JS rendering
- **Advanced Waiting**: Supports `wait_for_selector`, `wait_for_text`, `wait_for_timeout_ms`
- **Network Control**: Optional console logs and network error capture
- **Markdown Sanitization**: Same aggressive HTML cleaning as Headless adapter
- **Shared Browser Pool** (`adapters/headless_playwright.py`):
  - One Playwright driver and one Chromium per gateway process; each request gets a fresh, isolated `BrowserContext` (own cookies/storage/renderer), closed when the request ends, including on cancellation.
  - Invariant: open contexts never exceed `HEADLESS_MAX_CONCURRENCY`, so headless memory is bounded (~0.5 GB at the default) regardless of caller load.
  - Overload fails fast: beyond `HEADLESS_MAX_QUEUE` waiters, or after `HEADLESS_QUEUE_TIMEOUT_S` without a slot, the adapter raises `503 headless_busy` and routing falls back to the next provider.
  - Each URL has a hard deadline of `(3 × timeout_ms + wait_for_timeout_ms) / 1000 + 30` seconds, so no page holds a slot indefinitely.
  - The browser is retired after `HEADLESS_BROWSER_MAX_USES` contexts or `HEADLESS_BROWSER_MAX_AGE_S`, relaunched on disconnect, and closed only once its last context closes; a failed launch restarts the driver once.
  - The egress proxy is applied per context, so direct and VPN-routed requests share the one browser.
  - Pool state and counters: `GET /v1/admin/headless-health` (admin).
- **Document status:** `provider_meta.raw.status` and `provider_meta.raw.final_url` carry the navigation response's HTTP status and final URL, so a rendered 404 page is distinguishable from content (v2 reads them).

  | Env var | Default | Meaning |
  |---|---|---|
  | `HEADLESS_MAX_CONCURRENCY` | `3` | Max simultaneously open contexts |
  | `HEADLESS_MAX_QUEUE` | `20` | Max requests waiting for a slot |
  | `HEADLESS_QUEUE_TIMEOUT_S` | `30` | Max wait for a slot |
  | `HEADLESS_BROWSER_MAX_USES` | `100` | Contexts per browser before recycling |
  | `HEADLESS_BROWSER_MAX_AGE_S` | `1800` | Browser lifetime before recycling |

### X (Twitter)

The `x` provider serves an account's newest posts and single posts from two backends, free first.
x.com's logged-out pages are read for free; the official X API stands in when a page cannot be read, inside a daily spending cap shared by every caller of the gateway.

| Backend | Module | Answers with | Limits |
|---|---|---|---|
| Logged-out x.com page | `adapters/x_web.py` | The account's ~5 newest original posts plus the pinned post; a post plus the replies x.com shows with it. Full text of long posts, likes, reposts, replies, quotes, bookmarks, views, media, quoted post. | No replies or reposts on profiles, no paging, no history. |
| X API v2 (pay per use) | `adapters/x_api.py` | `GET /2/users/:id/tweets` (`exclude=replies,retweets`, `max_results=5`), `GET /2/tweets/:id`, `GET /2/users/by/username/:handle`. | $0.005 per post and $0.010 per user returned; capped by `x.db`. |

`adapters/x.py` routes between them, `adapters/x_store.py` keeps the budget ledger and the account-id map in `x.db`, and `adapters/x_common.py` holds the errors and the canonical `Post` both backends produce.

#### Operations

| Operation | `query` | Options | Results |
|---|---|---|---|
| `fetch:profile` | `handle`, `@handle` or a profile URL | `since_id` (only posts newer than this id), `max_results` | Newest first; the pinned post carries `is_pinned: true`. |
| `fetch:tweet` | post id, `handle/id`, or a post URL | none | The post first, then replies with `provider_meta.parent_tweet_id` set. |

`since_id` must be digits (`^\d{1,19}$`); anything else is a `422`.
A `fetch:tweet` query that names the handle reads `x.com/<handle>/status/<id>` in one request; a bare id reads `x.com/i/status/<id>`, whose `307` to the same post on x.com is followed once (any other redirect is a structural failure).

#### Routing policy

1. Read the logged-out page, unless the page path is suspended.
2. A page that answers about the account ends the request with no spend: `account_not_found`, `account_protected` or `account_unavailable` (suspended or withheld, with x.com's reason).
3. A page that is unreadable (transport failure on every egress, an HTTP error, no embedded data, no user, no timeline, or a timeline with zero posts) goes to the X API.
   A readable account with zero posts on its page is never returned as an empty timeline; only the API answering "no posts", or `since_id` filtering, returns `[]`.
4. The API call is reserved in `x.db` first; when the remaining daily budget cannot cover it, the answer is `429 x_api_daily_budget_exhausted`.

`fetch:tweet` follows the same order.
A page that shows the post is gone (tombstone, withheld) consults the API only when the budget allows, and otherwise answers `post_not_found`; a page with no post data at all is a structural failure.

#### Daily API budget

- **Scope**: one cap for the whole gateway, every client together, per UTC day: `x_api.daily_budget_usd` in the catalog (default `$0.10`), overridden by `X_API_DAILY_BUDGET_USD`.
- **What counts**: only X API calls this gateway makes.
  Spend by anything else on the same developer account neither counts against the cap nor is limited by it.
- **Reservation**: every call reserves its worst case (page size × $0.005, plus $0.010 for a user lookup) inside `BEGIN IMMEDIATE` before it is sent, and settles to the actual charge after.
  The last cents that cannot buy a whole page are refused, so a call never runs on a partial reservation.
- **Billing model**: X bills each post or user once per UTC day, and nothing for a response without data.
  `api_billed` records the ids billed today, so the settled charge counts only new ids; re-polling an unchanged timeline costs nothing.
- **Crash safety**: a reservation left unsettled for 600 s is marked `abandoned` and stays counted at its worst case.
- **Account ids**: every page read stores handle → id in `users`, so the paid user lookup happens only for an account the gateway never read while the page path worked.
- **Attribution**: each settled charge is added to the request's `QuotaContext.costs["x"]`, so per-client usage and `usd` in the response reflect real spend; `x.db` remains the authoritative ledger.
- **Retention**: `api_billed` keeps 3 days, `api_calls` 180 days.

Worst-case day at the default cap: four API timeline pages (4 × $0.025), or one user lookup plus three pages.

#### Gaps

The page holds about five originals, so a poll after a quiet gap may miss posts.
With `since_id`, when the page holds at least 4 non-pinned posts and all of them are newer than `since_id`, the API fills the range `since_id` < id < oldest page post (`reason: "gap"` in `x.db`).
`provider_meta.gap_before: true` on the oldest returned post means posts between `since_id` and it may still be missing: the budget could not fill the gap, the API page came back full, or `max_results` cut the list.
Without `since_id` the page is returned as is and no gap check runs.

#### Errors

| Code | HTTP | Meaning | Counts as provider failure |
|---|---:|---|---|
| `invalid_query` | 400 | Not a handle, post id or post URL. | no |
| `account_not_found` | 404 | The account does not exist. | no |
| `account_protected` | 403 | The account is protected. | no |
| `account_unavailable` | 410 | Suspended or withheld; `reason` carries x.com's or the API's word. | no |
| `post_not_found` | 404 | The post is deleted, withheld or never existed. | no |
| `upstream_unavailable` | 503 | The page failed and the API could not stand in (`web_failure`, `api_error`); `retry: "retry_later"`. | yes |
| `x_api_daily_budget_exhausted` | 429 | The page failed and the budget cannot cover the stand-in call; `Retry-After` is the time to the UTC reset, capped at 900 s because the page may recover sooner. | no |

Errors marked "no" carry `provider_healthy = True`, which `routers/api.py` reads to record a breaker success instead of a failure, so a list of dead handles cannot open the circuit for every caller.
Every x error exposes `public_detail` as `reason` in the routing entry and in `error.providers[]` of the `all_providers_failed` block; the 429 body carries it as `error` itself (`error.code`).

#### Page path health

`WebHealth` in `adapters/x.py` suspends the page path after structural failures on 3 different pages within 10 minutes (`X_WEB_SUSPEND_AFTER_PAGES`, `X_WEB_FAILURE_WINDOW_SEC`), for 5, 15, 30, then 60 minutes while failures continue.
During a suspension every request goes straight to the API budget.
One readable page, or a page that answers about an account, restores the path.
Account-level answers never count as structural failures.

#### Egress and pacing

- Page reads go out directly (`X_WEB_EGRESS`, default `direct`).
  The VPN route is opt-in: list it there (`vpn,direct`, or `vpn` alone) with `GATEWAY_PROXY_URL` set; with several entries, a transport error, 403, 429 or 5xx on one moves to the next.
- Starts are spaced 0.5 s process-wide (`X_WEB_MIN_INTERVAL_SEC`); concurrent reads of one page share one request; a readable or account-answer page is reused for 60 s (`X_WEB_REUSE_SEC`); each read times out at 15 s (`X_WEB_TIMEOUT_SEC`).
- API calls go direct with the app-only bearer token in `X_API_BEARER_TOKEN` (the catalog's `x_api.bearer_env`); a missing token leaves the page path working and turns API stand-ins into `503 upstream_unavailable`.
- Response cache TTLs come from the catalog's `cache_ttl_seconds`: 300 s for `fetch:profile`, 900 s for `fetch:tweet`.

#### Output shape

`provider_meta` keeps every key of the `nitter` provider: `id`, `permalink`, `twitter_url`, `author {handle, fullname, id}`, `date_iso`, `engagement {likes, retweets, replies, quotes, bookmarks, views}`, `media [{type, url, width, height, poster?, duration_ms?}]`, `quote`, `is_retweet` (always `false`), `is_pinned`, `replying_to`.
It adds `backend` (`web` | `api`), `lang`, `links` (expanded URLs), `in_reply_to_id`, `parent_tweet_id` and `gap_before`.
Media types are `image`, `gif` and `video`; videos give the highest-bitrate mp4 as `url` and the still as `poster`.
API timelines include the author's own thread continuations (X returns them despite `exclude=replies`); they carry `in_reply_to_id` and `replying_to: [author]`.
API posts give a quoted post as `{id, permalink}` only, because expanding it would bill the quoted post.

#### Operations and diagnostics

- `GET /v1/admin/x-health` (admin client): page path state (suspension, recent structural failures, egress order, fetch stats), API budget (spent, remaining, reset time, this month, calls today by status, recent calls), accounts known by id, counters, and the breaker.
  `?check_api=true` also checks the bearer token on `GET /2/usage/tweets`, which is not billed.
- Logs (`component` `x`, `x_web`, `x_api`, `x_budget`): every page read with kind, egress, bytes and latency; every served answer with its backend; every reservation, settlement and refusal with amounts; suspensions and recoveries.
- Tests: `tests/test_x.py`, with real logged-out pages from 2026-12-06 in `tests/fixtures/x/`.

#### Governance

x.com's terms prohibit scraping without consent; the page path reads only what x.com serves any logged-out visitor, paced and cached.
The API path runs under X's developer agreement with the shared developer account.
The catalog allows callers to store results (`rights.storage: true`); each result's `rights.tos_version` is `x-logged-out-web` or `x-api-v2`.

### Nitter (disabled)

The `nitter` adapter (`adapters/nitter.py`) is disabled in the catalog and superseded by `x`.
The public instances it used no longer serve timelines, and zedeus/nitter was archived on 2026-10-09.
Re-enabling it needs `enabled: true` and a working `NITTER_UPSTREAMS`; it renders through the `headless_playwright` adapter.

### Reddit

Three sources need no Reddit account, and none is sufficient alone, so the default backend (`REDDIT_BACKEND=auto`) is a composite that routes between them per operation.

| Backend | Module | Strengths | Limits |
|---|---|---|---|
| Live site (headless Chromium) | `adapters/reddit_live.py` | Live scores, comment counts and upvote ratios; Reddit's own hot/top/rising ranking; top ~25 comments with live scores | **225 requests per session per 10-minute window**; ~25 posts or comments per request; no media manifests; needs Chromium |
| Archive (Arctic Shift) | `adapters/reddit_arctic.py` | Real Reddit `t3`/`t1` objects, full comment trees, gallery/video manifests, unmetered | Numbers are **ingest placeholders until ~36h** after posting; **stalls silently**; no server-side hot/top; no Reddit-wide keyword search |
| Feed (Atom/RSS) | `adapters/reddit_rss.py` | Live to the minute, server-ranked hot/new/top, Reddit-wide search, comment bodies | **1 request per 60s per IP**; no scores, no threading, no media manifests; **answering `404` for every feed since 2026-11-29** (see [When a subreddit is gone](#when-a-subreddit-is-gone)) |
| Composite | `adapters/reddit_composite.py` | Routes per operation on observed health, merges live numbers onto archive objects | Inherits every source's limits |

#### Why the archive's numbers cannot be trusted on fresh posts

The archive records each post about 25 seconds after it is created, when its score is 1 and it has no comments, and fetches it exactly once more about 36 hours later, stamping `_meta.retrieved_2nd_on`.
Measured 2026-10-21 against live Reddit: under 36h the archive shows 2-6% of the live score (median score 1, about 95% of posts at 1 or below); after the second fetch it shows 97-100%.
A news feed ranks posts during exactly the window in which the archive's numbers are placeholders.
`archive_metrics_settled()` in `adapters/reddit_arctic.py` encodes the rule: a post's archive numbers are real only after the second fetch, or when the only fetch happened at least 24h after creation.

`REDDIT_BACKEND` selects `auto` (default), `arctic`, `rss`, or `oauth` (`adapters/reddit.py`, which needs a registered Reddit app in `REDDIT_CLIENT_ID` and the other `REDDIT_*` credentials).
All backends implement the same method interface, so `routers/api.py` and the shared `_reddit_endpoint` helper stay backend-agnostic.
The live site is a tier inside `auto` only (`REDDIT_LIVE_ENABLED`, default `true`), not a selectable backend, because it cannot serve media or search on its own.

#### The live session

`RedditLiveSession` keeps one Chromium, one context and one page on logged-out www.reddit.com, and reads the HTML partials the site itself fetches while a reader scrolls, as same-origin `fetch()` calls from inside that page.

| Operation | Partial | Yields |
|---|---|---|
| Listing | `/svc/shreddit/community-more-posts/<sort>/?name=<sub>&feedLength=<n>[&t=<T>][&after=<cursor>]` | ~25 `<shreddit-post>` elements: `score`, `comment-count`, `upvote-ratio`, `created-timestamp`, title, author, permalink, content URL, post type, flags; `more-posts-cursor` for the next page |
| Comments | `/svc/shreddit/comments/r/<sub>/t3_<id>?render-mode=partial` | The top ~25 `<shreddit-comment>` elements: id, parent, depth, score, author, body |

- The site needs a browser with JavaScript, so it is read in Chromium.
- Bootstrap navigates to `/r/<REDDIT_LIVE_BOOTSTRAP_SUBREDDIT>/` (default `popular`) and waits for a `shreddit-post` element to be attached.
  The page does not load reliably without its images and fonts, so the session intercepts no request.
- The session is separate from the shared extract pool (`adapters/headless_playwright.py`), which recycles its browser every 100 contexts or 30 minutes and waits for open contexts to drain.
  The live session launches lazily, closes after `REDDIT_LIVE_IDLE_CLOSE_S` (default 1800) without traffic, and relaunches after `REDDIT_LIVE_SESSION_MAX_AGE_S` (default 6h) or any browser-level failure.
- Egress is direct; the session does not use the VPN route.

#### Live request budget

Every live response carries `x-ratelimit-used`, `x-ratelimit-remaining` and `x-ratelimit-reset`.
Measured 2026-10-21: **225 requests per session per fixed, clock-aligned 10-minute window**; request 226 is a `429` that clears at the window boundary.
A fresh session starts its own window, so the limit is per session rather than per IP.

- `LiveBudget` tracks those headers and refuses a request it cannot afford instead of spending a `429`.
- Listings may draw the window down to `REDDIT_LIVE_LISTING_RESERVE` (default 10).
- Comments, which are per-post and unbounded in volume, stop at `REDDIT_LIVE_COMMENT_RESERVE` (default 60), so they can never starve the listings that ranking depends on.
- A `429` closes the budget until the advertised reset.
- A block page backs off on a 15m, 30m, 60m ladder and resets on the next success.
- Sessions are never rotated to get around the limit.
  The measured load (about 430 listings and 2,800 comment fetches a day, at most 115 in any 10 minutes) fits one session's window with headroom.

Live failures never reach the consumer and never trip the circuit breaker: every outcome is a `(kind, value)` pair (`throttled`, `blocked`, `transient`, `empty`, `markup`) and the composite falls back to the archive path.
`empty` is ambiguous on its own, since a quiet, private or nonexistent subreddit looks the same as a page that did not load fully, so when the archive then returns recent posts for that subreddit the session re-navigates before its next request.
`markup` means posts were found but none carried a score, which is how a Reddit page redesign surfaces; it is counted in health and logged at `ERROR`.

#### The silent-stall failure mode

A stalled archive is indistinguishable from a quiet subreddit by inspection of a single response: both answer `200` with old posts.
On 2026-09-18 the archive froze for over 10 hours and every consumer served stale data without any error surfacing.
The composite resolves the ambiguity by comparison, not by guessing.

- On every freshness-sorted listing it measures the age of the archive's newest post.
- An age under `REDDIT_ARCTIC_STALE_AFTER_SECONDS` (default 3h) is accepted, the archive is marked healthy, and no live-feed request is spent.
- An age over that threshold triggers one live-feed probe of the same subreddit.
- If the feed's newest post is more than `REDDIT_ARCTIC_LAG_TOLERANCE_SECONDS` (default 30m) newer than the archive's, the archive is confirmed stalled: it is marked `degraded` and the feed's page is returned.
- If the two agree, the subreddit is simply quiet: the archive is marked healthy and its page, which carries scores, is returned.

Health is global rather than per-subreddit, because a stall affects the whole archive.
One confirmed observation protects every consumer for `REDDIT_HEALTH_TTL_SECONDS` (default 300s), after which a background probe re-tests the archive while the feed keeps serving.

Live listings skip that probe, so the bulk lookup that fetches each live page's archive objects doubles as the stall detector.
A healthy archive holds every post within seconds, so when at least two live posts older than `REDDIT_ARCTIC_LAG_TOLERANCE_SECONDS` are missing, and they are at least half of such posts, the archive is marked `degraded`.
A subreddit the archive holds nothing for is not judged, because the archive may simply not index it.

#### Routing policy

| Operation | Primary | Fallback |
|---|---|---|
| Listing, any sort | Live site for ranking and numbers, with each post's full object from one archive bulk lookup (a post the archive lacks is built from the live element) | The archive/feed path in the next two rows |
| Listing fallback, `hot`/`new`/`rising` | Archive, unless health says degraded or down | Feed; a throttled feed falls back to the stale archive page |
| Listing fallback, `top`/`controversial` | Archive, since a ranked historical window is what an archive is for | Feed |
| Comments | Archive tree (threaded, complete bodies) with the live top ~25 comments' scores laid over it, missing ones grafted in, and every level re-sorted | Live comments alone when the archive lacks the post; the feed (flat) when neither has it |
| Posts by id | One archive bulk lookup, with live numbers seen within `REDDIT_LIVE_METRICS_TTL_SECONDS` laid over it; spends no live budget | None: an archive outage is `transient` |
| Media | Archive, since galleries and native video need manifests the feed lacks | Feed, degraded, when the archive has no posts to give; when neither has posts the archive's own answer stands |
| Search, Reddit-wide | Feed, since the archive cannot do unscoped search at all | None |
| Search, subreddit- or author-scoped | Whichever backend is healthy | The other |

Live comments are requested only for posts younger than `REDDIT_LIVE_COMMENTS_MAX_AGE_HOURS` (default 48), since the archive's own comment scores settle with its second fetch, and only while the budget is above the comment reserve.
Grafted comments respect the request's `limit` and `depth`; a reply whose parent is in neither source is attached at the top level rather than pointing at a comment the consumer will never receive.
Comment ids are identical in both sources (verified 2026-10-21), which is what makes the overlay exact.

An archive `terminal` verdict on a listing is also checked against the feed, and a feed page with posts overrides it.

#### When a subreddit is gone

Consumers act on `subreddit_unavailable` by disabling the source (one client's terminal test is `/\b404\b|not found|banned|private|redirect to subreddit search/i` on the reason).
So the gateway says a subreddit is gone only when a source that can tell says so, and that source is the archive.

- **The feed cannot tell.** Measured 2026-11-29, every feed answers `404` with the same Atom `<title>Not Found</title>` body: live subreddits (r/worldnews, r/MachineLearning), banned, private (r/lounge) and nonexistent ones, the front page and `search.rss`.
  A feed `404` is therefore the `retry_later` outcome, never `terminal`.
- **The live session cannot tell.** Its `empty` looks the same for a quiet, private or nonexistent subreddit and for a page that did not load fully.
- **The archive can.** `ArcticShiftAdapter.subreddit_verdict()` (`adapters/reddit_arctic.py`) returns a reason only when the subreddit is absent from `/api/subreddits/search` (banned, deleted, private and nonexistent subreddits all are) or listed there as `private`, `gold_restricted`, `gold_only` or `employees_only`, AND the archive holds no post newer than `ARCTIC_SHIFT_GONE_QUIET_DAYS` (default 30).
  The second condition is there because the index's entries are refreshed about weekly, so a brand-new or re-opened subreddit can be absent from it while its posts are already archived.
  `restricted` (anyone reads, approved users post) and `archived` subreddits are alive.
  Reasons start with `not found` or `private`, so consumers keep treating them as terminal.
  The verdict is `alive`, `gone` or `unknown`: a lookup that fails is `unknown` and is not cached, while a conclusive one is cached for `ARCTIC_SHIFT_SUB_STATUS_TTL` (default 3600s).
  A media listing with no media posts answers an empty page only on `alive`; on `unknown` it is `retry_later`, because an empty page claims the subreddit exists and would be cached for hours.
  The archive often answers its index lookup with the `422` slow-down several times running while a consumer backfills, which is when this happens.
- The verdict is asked only when the archive answered and found nothing: an empty window, or a query the archive rejected with a `4xx`.
  A rejected query without a verdict is `transient`, not terminal.
  Posts the caller already saw newer than the quiet period settle the verdict without a request.

Running out of time is never evidence about the subreddit.
The 2026-11-29 incident: a live subreddit, with 300 posts synced minutes earlier, was answered `subreddit_unavailable` / `HTTP 404` because the archive slept a 56 s rate-limit hint past the 45 s media budget, the empty result fell through to the feed, and the feed's 404 was then read as "no such subreddit".

Outcome kinds the Reddit adapters return and how `_reddit_endpoint` (`routers/api.py`) answers them:

| Kind | Meaning | Answer | Breaker |
|---|---|---|---|
| `ok` | A page, possibly empty | `200` + payload; cached, briefly if `stale`, `degraded` or `truncated` | success |
| `terminal` | `subreddit_verdict` (or a post the archive does not hold, for comments) | `200 {error: "subreddit_unavailable", reason}` | success |
| `throttled` | The gateway's own 1/min feed budget | Stale cache entry, else `429` + `Retry-After` | success |
| `retry_later` | Sources reachable but none could answer now: an archive rate limit or the media budget ran out before any post resolved, or only an ambiguous feed `404` | Stale cache entry (`X-Reddit-Retry-Later: 1`), else `503 {detail: {error: "upstream_unavailable"}}` + `Retry-After` when known | untouched (frees a half-open probe) |
| `transient` | An upstream failed: transport errors, `5xx`, retries exhausted | `503 {detail: {error: "upstream_unavailable"}}` | failure |

Media pages carry these as flags: `error: "subreddit_unavailable"`, `_throttled`, `_retry_later` (with `retry_after`), `_transient`.
When neither the archive nor the feed has media posts, the composite returns the archive's answer: its verdict, its alive-but-no-media empty page, or its failure with the feed's reason appended.
A listing whose feed fallback answers `retry_later` returns the archive's failure instead, and an archive answer already in hand is reused rather than requested again.

Every `terminal`, `retry_later` and `transient` answer is logged by `gateway.reddit` with `request_id`, `client_id`, the request and the reason, so a source a consumer disabled can be traced to the answer that disabled it.

#### Archive rate limits and the media budget

Measured 2026-11-29, the archive answers `422 {"error": "Timeout. Maybe slow down a bit"}` in about 0.5 s on random queries under load, and the next request a few seconds later in the same window succeeds.
Its `X-RateLimit-Reset` header (seconds until the next window, on every response) applies only to a real `429`, as the API's README documents.

- A `422` timeout gets a short exponential backoff (1 s, 2 s, 4 s) within `ARCTIC_SHIFT_MAX_ATTEMPTS` (default 4).
- A `429` waits for the window reset.
- A media listing gives every archive request the media deadline (`ARCTIC_SHIFT_MEDIA_BUDGET_SECONDS`, default 45): no request timeout or backoff runs past it, and a wait that would ends the call as `retry_later` with that wait as `retry_after`.
- A budget spent before any post resolved is `retry_later`; a page it cut short is served with `truncated: true`, which the router caches for `REDDIT_STALE_CACHE_TTL_SECONDS` only.
- `/v1/admin/reddit-health` → `archive.stats` counts `slow_down_422`, `rate_limited_429`, `deadline_reached`, `media_budget_empty`, `media_verdict_unknown` and `verdict_gone`.

#### Feed request budget

Measured 2026-09-18: exactly one request per 60-second window per IP, with the window boundary published in `x-ratelimit-reset` on both `200` and `429`.
A second request inside the window is a hard 429 that returns no data.
`RedditRssRateLimiter` therefore serializes all feed traffic process-wide, holding its lock across the HTTP call, and pins the next slot to the header rather than to a guessed interval.

- Identical concurrent URLs are coalesced into one fetch.
- Fetched feeds are cached in-process for `REDDIT_RSS_CACHE_TTL` (default 600s) and kept usable as stale for `REDDIT_RSS_STALE_TTL` (default 3600s).
- A caller that cannot get a slot inside `REDDIT_RSS_MAX_WAIT` (default 90s) receives the stale in-process copy, or the `throttled` outcome if there is none.
- `throttled` is a distinct outcome from `transient`: it is the gateway's own budget, not an upstream failure, so it never trips the circuit breaker.
  `_reddit_endpoint` answers it with the SQLite cache entry when one exists and is younger than `REDDIT_STALE_SERVE_MAX_SECONDS` (default 6h), using headers `X-Cache: STALE` and `X-Cache-Age`, and otherwise with `429` + `Retry-After`.

Listings and search may wait up to `REDDIT_RSS_PROBE_MAX_WAIT` (default 75s) for a slot, but the comments fallback may wait only `REDDIT_RSS_COMMENT_MAX_WAIT` (default 5s).
Comments are one call per post and therefore unbounded in volume, so letting them queue for the feed would starve listings, which is the thing a stalled archive actually breaks.
A post the archive lacks and the feed has no spare slot for is reported unavailable now, not permanently gone.

The limiter is per-process, and the gateway runs a single uvicorn process with no `--workers`.
Adding workers would require moving it to a shared store, or each worker would burn the others' budget on 429s.

With an explicit `Accept: application/atom+xml` request header Reddit answers 403 with an HTML page.
The adapter sends `User-Agent` only.

After `REDDIT_RSS_DARK_AFTER` (default 5) `404`s from distinct subreddits' feeds with no `200` between them, the feed is treated as not serving for `REDDIT_RSS_DARK_SECONDS` (default 1800).
Calls then answer `retry_later` at once (or with a cached copy) instead of queueing for a slot, callers already queued give their slot back, and the first call after the period probes the feed again; any `200` ends the state.
`/v1/admin/reddit-health` → `rss` shows `not_found`, `not_found_streak`, `not_serving_for_seconds` and `last_ok_seconds_ago`.

#### Fidelity and honesty markers

Every post carries `_metrics_known`, and it is `True` only when `score`/`ups`/`num_comments` are measurements:

| Origin of the numbers | `_metrics_known` | `_metrics_source` |
|---|---|---|
| Live site, this request | `True` | `live` |
| Live site, seen within `REDDIT_LIVE_METRICS_TTL_SECONDS` (default 3600) and reapplied to an archive or feed answer | `True` | `live_cache` (plus `_metrics_age_seconds`) |
| Archive after its second fetch (`archive_metrics_settled`) | `True` | `archive` |
| Archive before its second fetch | `False` | absent |
| Feed (zeros) | `False` | absent |

Zeros or the archive's placeholder are kept rather than nulls so arithmetic consumers stay alive; `_metrics_known` is the field to branch on.
`_metrics_measured_at` (epoch seconds) dates the numbers: the live read, the live-cache entry, or the archive's latest retrieval (`archive_metrics_measured_at`: the second fetch when it has happened, else the first).
It lets a consumer holding two readings of one post keep the later one, which is what makes a deferred re-read of the settled number safe against a fresher live reading.
`_source` names where the post object came from: `live+archive` (archive object, live numbers), `live` (built from the live element because the archive lacks the post), `archive`, or `rss`.

The feed carries no `score`, `num_comments`, `upvote_ratio`, `over_18`/spoiler/stickied flags, comment parent ids, media manifests, or pagination cursor.
When the archive is usable, a feed-sourced listing gets one bulk `/api/posts/ids` lookup and the archive's numbers are copied in, flagged by the table's rules, so a stalled archive can never publish a confident number.

Live comment scores set `_score_live: True` on each comment they reach; every other comment keeps the archive's value, which is a placeholder for posts under ~36h old.

Every response carries a `_gateway` block beside `kind`/`data`, on the post listing for comments, and as top-level keys on a media page:

```json
{"source": "live", "lag_seconds": 987.0, "stale": false, "metrics_known": true, "archive_state": "healthy", "archive_coverage": "24/24"}
```

- `source` is `live`, `archive` or `rss`; `stale` is never `true` for `live`, whose newest post's age only reflects how busy the subreddit is.
- `metrics_known` is `true` only when every post's numbers are measurements (for comments: the head post's).
- `archive_coverage` (live listings) is how many of the page's posts the archive returned objects for.
- `live_comments` (comments) is `{status, overlaid, grafted}`, where `status` is `ok`, `skipped_old_post`, `skipped_budget`, `disabled` or `unavailable_<kind>`.
- `requested`, `found`, `missing` and `metrics_known_count` (posts by id) report which ids the archive held and how many carry real numbers.

Consumers that ignore it are unaffected, since `data.children` keeps its shape.

#### Operations and endpoints

Reddit is exposed through dedicated endpoints, not `/v1/search`, because raw passthrough JSON and media-resolved posts do not fit the `SearchResult` envelope.

- `fetch:subreddit` maps to `POST /v1/reddit/listing`, a Reddit-native listing envelope.
- `fetch:post` maps to `POST /v1/reddit/comments`, a `[post, comments]` array.
- `POST /v1/reddit/posts` returns a listing of up to 100 known posts by id (`posts_by_ids` on the composite and the archive adapter; other backends answer `501`). A client can re-read each stored post's settled score once it is ~36h old. Cached for `CACHE_TTL_REDDIT_POSTS_SECONDS` (default 900).
- `fetch:media` maps to `POST /v1/reddit/media`, normalized media-resolved posts.
- `search:social` routes through `/v1/search`. Scoping uses `filters.subreddit` and `filters.author`, which are declared on `SearchFilters`.
- `GET /v1/admin/reddit-health` reports the live session (running, age, budget remaining and reset, block back-off, last error, outcome counters), archive state and lag, the feed budget, and route counts (`listing:live`, `comments_live:<status>`, …). It is the only place a stall, a spent live budget or a Reddit markup change is visible while requests keep succeeding.

#### Media pipeline (`util/reddit_media.py`)

Media resolution is shared by the backends and works from the post object's own manifests.

- Archive path: galleries resolve from `media_metadata`/`gallery_data`, native video from `secure_media.reddit_video.fallback_url`, images from `preview` or the direct `i.redd.it` URL.
- Live-feed path: only the outbound URL is available, so direct images, imgur and other external hosts resolve normally, while reddit galleries and `v.redd.it` video are dropped. A feed-sourced media page is stamped `degraded: true`.
- External hosts resolve direct and uncached because their URLs can be signed and expire: imgur `.gifv`/`.mp4` links are rewritten, and albums and other linked pages go to a bounded `gallery-dl -g` call (`REDDIT_ENABLE_GALLERYDL`).
- Invariants: standalone GIF posts are dropped, so `type` is `image` or `video` only; media `external_id`s are deterministic for upsert dedup; every emitted URL is a public CDN URL fetchable without auth; consumers send a per-host `Referer` to avoid CDN 403s.

#### Governance

- Dedicated `EscalatingCircuitBreaker`, not the shared one: 3 failures, then 5m, 15m, 30m held, half-open single probe, reset on any success, where a per-subreddit 404/private/banned counts as a success. See [04_GOVERNANCE.md](./04_GOVERNANCE.md#escalating-circuit-breaker-reddit).
- `throttled`, `retry_later` and per-subreddit terminal outcomes never count as breaker failures.
  Live-session failures never reach the breaker at all, because the composite answers from the archive path instead.
- The live session, the archive and the feed all go out directly, never through the VPN route. See [06_EGRESS.md](./06_EGRESS.md).
- Catalog: `features: [posts, subreddits, comments, media, live, archive, rss]`, `ops` include `fetch:media`, limits `rps:2 / rpm:90` per client, independent of the upstream feed budget.
- Env (live): `REDDIT_LIVE_ENABLED`, `REDDIT_LIVE_LISTING_RESERVE`, `REDDIT_LIVE_COMMENT_RESERVE`, `REDDIT_LIVE_COMMENTS_MAX_AGE_HOURS`, `REDDIT_LIVE_METRICS_TTL_SECONDS`, `REDDIT_LIVE_METRICS_CACHE_MAX`, `REDDIT_LIVE_MAX_PAGES`, `REDDIT_LIVE_CONCURRENCY`, `REDDIT_LIVE_TIMEOUT_S`, `REDDIT_LIVE_BOOTSTRAP_TIMEOUT_S`, `REDDIT_LIVE_BOOTSTRAP_SUBREDDIT`, `REDDIT_LIVE_SESSION_MAX_AGE_S`, `REDDIT_LIVE_IDLE_CLOSE_S`, `REDDIT_LIVE_USER_AGENT`.
- Env: `REDDIT_BACKEND`, `REDDIT_ARCTIC_STALE_AFTER_SECONDS`, `REDDIT_ARCTIC_LAG_TOLERANCE_SECONDS`, `REDDIT_HEALTH_TTL_SECONDS`, `REDDIT_METRICS_BACKFILL`, `REDDIT_METRICS_BACKFILL_MAX`, `REDDIT_RSS_MIN_INTERVAL`, `REDDIT_RSS_MAX_WAIT`, `REDDIT_RSS_PROBE_MAX_WAIT`, `REDDIT_RSS_COMMENT_MAX_WAIT`, `REDDIT_RSS_CACHE_TTL`, `REDDIT_RSS_STALE_TTL`, `REDDIT_RSS_TIMEOUT`, `REDDIT_RSS_USER_AGENT`, `REDDIT_RSS_DARK_AFTER`, `REDDIT_RSS_DARK_SECONDS`, `REDDIT_STALE_SERVE_MAX_SECONDS`, `REDDIT_STALE_CACHE_TTL_SECONDS`, and the `ARCTIC_SHIFT_*` knobs (including `ARCTIC_SHIFT_GONE_QUIET_DAYS`, `ARCTIC_SHIFT_SUB_STATUS_TTL`, `ARCTIC_SHIFT_VERDICT_MIN_SECONDS`, `ARCTIC_SHIFT_MEDIA_BUDGET_SECONDS`).

---

## Cost Estimation

**File**: `backend/src/gateway/util/pricing.py`

```python
def estimate_cost(catalog, provider, operation, request_obj):
    prov = catalog.effective_provider(provider)
    pricing = prov.get("pricing_usd", {})
    
    # Get base price
    price = pricing.get(operation, 0.0)
    
    # Units (typically 1 per request)
    units = 1
    
    # Some providers charge per result
    if "max_results" in request_obj:
        units = request_obj["max_results"]
    
    return price, units, price * units
```

---

## Next Steps

- See [03_CACHING.md](./03_CACHING.md) for cache integration with providers
- See [04_GOVERNANCE.md](./04_GOVERNANCE.md) for rate limiting and budgets
- See [05_API_DESIGN.md](./05_API_DESIGN.md) for API contracts
