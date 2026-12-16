# API Design

This document describes the REST API endpoints, request/response models, error handling, and HTTP conventions.

---

## Endpoint Inventory

### Core Operations

| Endpoint | Method | Operation | Description |
|----------|--------|-----------|-------------|
| `/v1/search` | POST | `search:web` | Search web, news, etc. |
| `/v1/extract` | POST | `extract:web` | Extract content from URLs |
| `/v1/map` | POST | `map:site` | Discover site URLs |
| `/v1/crawl` | POST | `crawl:site` | Multi-page async crawl |
| `/v1/suggest` | POST | `suggest` | Autocomplete suggestions |
| `/v1/grounding` | POST | `ai:grounding` | RAG with search results |

### Reddit Operations (dedicated)

Reconstructed-passthrough and media-resolved posts don't fit the `SearchResponse` envelope, so Reddit uses dedicated endpoints. The primary backend (`reddit_composite`) merges a live reddit.com session, the Arctic Shift archive and the Atom feeds ([02_PROVIDERS.md § Reddit](./02_PROVIDERS.md#reddit)); listing/comments return a **Reddit-JSON lookalike** (not byte-for-byte verbatim — deep API-only fields are absent). Full reference: [API_USAGE.md § Reddit](../API_USAGE.md#reddit).

| Endpoint | Method | Operation | Description |
|----------|--------|-----------|-------------|
| `/v1/reddit/listing` | POST | `fetch:subreddit` | Reddit-JSON **lookalike** listing (`{kind:"Listing",data:{children:[…]}}`) |
| `/v1/reddit/comments` | POST | `fetch:post` | Reddit-JSON **lookalike** `[post, comments]` array (nested `replies`) |
| `/v1/reddit/posts` | POST | — | Listing of up to 100 known posts by id, for re-reading settled numbers (no live budget) |
| `/v1/reddit/media` | POST | `fetch:media` | Normalized posts with resolved public-CDN media |

**Error contract**: success `200`; a subreddit the archive's verdict calls gone (absent from its index or listed private, nothing archived for 30 days) → `200` + top-level `{"error":"subreddit_unavailable","reason":…}` (terminal); an upstream failure, a source that could not answer in time (`retry_later`), and breaker-open → `503` + `{"detail":{"error":"upstream_unavailable",…}}` (transient, with `Retry-After` when known). A feed `404` is never terminal. Outcome kinds: [02_PROVIDERS.md § When a subreddit is gone](./02_PROVIDERS.md#when-a-subreddit-is-gone). `/v1/reddit/posts` answers `422` for a malformed id list and `501` on a backend that cannot look posts up by id.

### Batch Operations

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/search/batch` | POST | Batch search requests |
| `/v1/extract/batch` | POST | Batch extract requests |

### Provider Management

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/providers` | GET | List all providers |
| `/v1/providers/{name}/health` | GET | Health check provider |
| `/v1/providers/stats` | GET | Provider usage stats (actual vs cached) |
| `/v1/providers/operations` | GET | Operation → provider mapping |

### Metrics & Monitoring

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/metrics` | GET | Prometheus metrics |
| `/v1/metrics/usage` | GET | Usage statistics (time series); supports `group_by=client_id\|provider\|action` and `client_id=` filter |
| `/v1/metrics/requests` | GET | Recent requests table; supports `client_id=` filter |
| `/v1/metrics/apps` | GET | Per-`client_id` aggregates within a time range |
| `/v1/metrics/cache` | GET | Cache hit/miss stats |
| `/v1/egress/vpn` | GET | Mullvad/gluetun VPN status (tunnel up/idle, exit IP) + opt-in request counts |
| `/v1/limits/effective` | GET | Per-client rate limits |

### Admin Operations

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/admin/reload-providers` | POST | Reload catalog/adapters |
| `/v1/admin/pricing/refresh` | POST | Refresh provider pricing |
| `/v1/admin/cache/evict/*` | POST | Evict cache entries |
| `/v1/admin/usage/fix-costs` | POST | Fix historical costs |

---

## Request Models

### SearchRequest

```typescript
{
  query: string;                    // Search query (required)
  provider?: string;                // Specific provider (optional)
  providers?: string[];             // Ordered provider list (optional)
  fallback?: boolean | string[];    // Enable fallback (default: true)
  options?: {
    max_results?: number;           // Default: 10
    cache_mode?: "prefer-cache" | "bypass" | "only-cache" | "stale-while-revalidate";
    use_proxy?: boolean;            // route egress through the VPN/proxy (overrides provider default)
    freshness?: string;             // e.g., "pd" (past day), "pw" (past week)
    region?: string;                // e.g., "us", "uk"
    language?: string;              // e.g., "en", "es"
    include_images?: boolean;
    include_videos?: boolean;
  };
  filters?: {
    date?: string;                  // ISO date or relative (e.g., "2024-01-01")
    domain?: string;                // Filter by domain
    exclude_domains?: string[];
  };
}
```

**Example**:
```json
{
  "query": "Python machine learning",
  "provider": "brave",
  "options": {
    "max_results": 20,
    "cache_mode": "prefer-cache",
    "freshness": "pw"
  },
  "filters": {
    "exclude_domains": ["pinterest.com"]
  }
}
```

### ExtractRequest

```typescript
{
  urls: string[];                   // URLs to extract (required)
  provider?: string;
  options?: {
    cache_mode?: string;
    use_proxy?: boolean;            // route egress through the VPN/proxy (overrides provider default)
    format?: "text" | "markdown" | "html";
    render?: "auto" | "always" | "never";  // JS rendering
    include_images?: boolean;
    extract_depth?: number;         // Firecrawl: depth for LLM extraction
  };
}
```

**Example**:
```json
{
  "urls": ["https://example.com/article"],
  "provider": "firecrawl",
  "options": {
    "format": "markdown",
    "cache_mode": "bypass"
  }
}
```

---

## Response Models

### SearchResponse

```typescript
{
  query: string;
  provider: string;                 // Actual provider used
  items: SearchResult[];
  items_count: number;
  cache_hit?: boolean;
  stale?: boolean;
  routing?: {                       // Debug info
    attempted: string[];
    selected: string;
    fallback_reason?: string;
  };
}

interface SearchResult {
  url: string;
  title: string;
  snippet: string;
  result_type: "web" | "news" | "academic" | "video";
  source: string;                   // e.g., "Brave"
  published_at?: string;
  thumbnail_url?: string;
  rights?: {
    cache_ok: boolean;
    display_ok: boolean;
    tos_version: string;
  };
  provider_meta?: any;              // Provider-specific metadata
}
```

**Example**:
```json
{
  "query": "Python tutorial",
  "provider": "brave",
  "items": [
    {
      "url": "https://docs.python.org/3/tutorial/",
      "title": "The Python Tutorial",
      "snippet": "Python is an easy to learn, powerful programming language...",
      "result_type": "web",
      "source": "Brave",
      "rights": {
        "cache_ok": true,
        "display_ok": true,
        "tos_version": "brave-2025"
      }
    }
  ],
  "items_count": 10,
  "cache_hit": false
}
```

### ExtractResponse

```typescript
{
  provider: string;
  items: ExtractResult[];
  items_count: number;
  cache_hit?: boolean;
}

interface ExtractResult {
  url: string;
  title?: string;
  content: string;                  // Extracted text/markdown
  content_type: string;             // "text/plain", "text/markdown"
  content_tokens?: number;
  language?: string;
  fetched_at?: string;
  unsafe_html_removed?: boolean;
  rights?: { ... };
  provider_meta?: any;
}
```

### MetricsAppsResponse

`GET /v1/metrics/apps?start=<ISO>&end=<ISO>`

Defaults to last 30 days when range is omitted. Excludes events with empty `client_id`. Sorted by `last_ts` desc. RBAC mirrors `/v1/metrics/usage` (public unless `ALLOW_PUBLIC_USAGE=false`).

```ts
type MetricsAppsResponse = {
  apps: Array<{
    client_id: string;
    last_ts: number;        // unix seconds
    first_ts: number;
    request_count: number;
    total_cost: number;     // sum(usd_estimate)
    total_units: number;
    avg_latency_ms: number;
    cache_hits: number;     // count where response_meta.cache_hit == 1
    providers: string[];    // distinct, sorted
  }>;
};
```

---

## HTTP Headers

### Request Headers

| Header | Required | Description |
|--------|----------|-------------|
| `X-Client-Id` | Yes | Client identifier |
| `X-Project-Id` | No | Project identifier for tracking |
| `Idempotency-Key` | No | Prevent duplicate operations |
| `X-Admin` | Admin only | Admin authentication |

**Example**:
```bash
curl -X POST http://localhost:7083/v1/search \
  -H "X-Client-Id: my-app" \
  -H "X-Project-Id: prod" \
  -H "Content-Type: application/json" \
  -d '{"query": "AI news"}'
```

### Response Headers

| Header | Description |
|--------|-------------|
| `X-Request-Id` | Unique request ID (UUID) |
| `X-Cache` | `HIT` or `MISS` |
| `X-Budget-Reset-At` | When daily budget resets (ISO 8601) |

**Example**:
```
HTTP/1.1 200 OK
X-Request-Id: 123e4567-e89b-12d3-a456-426614174000
X-Cache: HIT
Content-Type: application/json
```

---

## Error Responses

### Standard Error Format

```typescript
{
  detail: string | {              // Error message or object
    code: string;
    message: string;
    ...
  };
}
```

### HTTP Status Codes

| Code | Meaning | Example |
|------|---------|---------|
| `200` | Success | Request completed |
| `400` | Bad Request | Invalid query, missing required field |
| `401` | Unauthorized | Missing/invalid `X-Client-Id` |
| `403` | Forbidden | Admin endpoint without `X-Admin` |
| `404` | Not Found | Provider not found |
| `409` | Conflict | Cache miss with `cache_mode: only-cache` |
| `429` | Too Many Requests | Rate limited or budget exceeded |
| `503` | Service Unavailable | All providers failed, circuit open |

### Error Examples

**400 Bad Request**:
```json
{
  "detail": [
    {
      "loc": ["body", "query"],
      "msg": "field required",
      "type": "value_error.missing"
    }
  ]
}
```

**429 Rate Limited**:
```json
{
  "detail": "rate_limited"
}
```

Response headers:
```
HTTP/1.1 429 Too Many Requests
Retry-After: 5
X-Reset-At: 1734220800
```

**429 Budget Exceeded**:
```json
{
  "detail": "budget_exceeded"
}
```

Response headers:
```
HTTP/1.1 429 Too Many Requests
X-Budget-Reset-At: 2025-12-16T00:00:00Z
```

**503 Provider Unavailable**:
```json
{
  "detail": {
    "code": "all_providers_failed",
    "message": "No available providers for search:web",
    "attempted": ["brave", "tavily"],
    "reasons": {
      "brave": "rate_limited",
      "tavily": "circuit_open"
    }
  }
}
```

---

## Idempotency

**Header**: `Idempotency-Key`

```bash
curl -X POST http://localhost:7083/v1/search \
  -H "X-Client-Id: my-app" \
  -H "Idempotency-Key: search-20251215-123" \
  -d '{"query": "AI"}'
```

**Behavior**:
- First request executes normally
- Duplicate requests within 24h return cached response
- Response includes `idempotent_replay: true`

**Example**:
```json
{
  "query": "AI",
  "provider": "brave",
  "items": [...],
  "idempotent_replay": true
}
```

---

## Pagination

**Usage metrics endpoint**:
```bash
GET /v1/metrics/requests?limit=50&offset=100
```

**Response**:
```json
{
  "requests": [...],
  "total_count": 1234,
  "limit": 50,
  "offset": 100
}
```

**Next page**:
```bash
GET /v1/metrics/requests?limit=50&offset=150
```

---

## OpenAPI / Swagger

**Endpoint**: `/docs`

Interactive API documentation:
- All endpoints documented
- Try in browser
- Schema definitions
- Example requests

**Redoc**: `/redoc`

Alternative documentation view.

---

## Rate Limit Headers (Future)

**Proposed headers**:
```
X-RateLimit-Limit: 100
X-RateLimit-Remaining: 87
X-RateLimit-Reset: 1734220800
```

Currently only `Retry-After` is returned on 429.

---

## Versioning

**Current version**: `/v1/*`

**Future versions**:
- `/v2/search` for breaking changes
- `/v1/search` remains supported (deprecated)

---

## Content Negotiation

**Request**:
```
Accept: application/json
```

**Response**:
```
Content-Type: application/json; charset=utf-8
```

Currently only JSON is supported.

---

## CORS

**Allowed origins**: Configurable via env

```bash
CORS_ORIGINS=http://localhost:3000,https://myapp.com
```

**Headers**:
```
Access-Control-Allow-Origin: http://localhost:3000
Access-Control-Allow-Methods: GET, POST, OPTIONS
Access-Control-Allow-Headers: X-Client-Id, Content-Type
```

---

## Best Practices

1. **Always include X-Client-Id** for tracking and rate limiting
2. **Use Idempotency-Key** for critical operations
3. **Handle 429 responses** with exponential backoff
4. **Check X-Cache header** to verify cache behavior
5. **Monitor X-Request-Id** for debugging

---

## Example Workflows

### Search with Fallback

```python
import httpx

response = httpx.post(
    "http://localhost:7083/v1/search",
    headers={"X-Client-Id": "my-app"},
    json={
        "query": "AI news",
        "providers": ["brave", "tavily"],  # Try in order
        "fallback": True
    }
)

if response.status_code == 200:
    data = response.json()
    print(f"Provider: {data['provider']}")
    print(f"Cache: {data.get('cache_hit', False)}")
```

### Extract with Cache Bypass

```python
response = httpx.post(
    "http://localhost:7083/v1/extract",
    headers={"X-Client-Id": "my-app"},
    json={
        "urls": ["https://example.com"],
        "provider": "firecrawl",
        "options": {"cache_mode": "bypass", "format": "markdown"}
    }
)

content = response.json()["items"][0]["content"]
```

---

## Next Steps

- See [00_OVERVIEW.md](./00_OVERVIEW.md) for system overview
- See [01_ARCHITECTURE.md](./01_ARCHITECTURE.md) for component details
- See [02_PROVIDERS.md](./02_PROVIDERS.md) for provider specifics
