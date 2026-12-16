# Search Gateway Design Overview

## Table of Contents

1. [00_OVERVIEW.md](./00_OVERVIEW.md) — High-level architecture and design principles *(this document)*
2. [01_ARCHITECTURE.md](./01_ARCHITECTURE.md) — Component layout, data flow, and system organization
3. [02_PROVIDERS.md](./02_PROVIDERS.md) — Adapter pattern, provider catalog, and routing logic
4. [03_CACHING.md](./03_CACHING.md) — Cache strategy, storage, and invalidation
5. [04_GOVERNANCE.md](./04_GOVERNANCE.md) — Rate limiting, budgets, circuit breakers, usage tracking
6. [05_API_DESIGN.md](./05_API_DESIGN.md) — REST endpoints, request/response models, error handling
7. [06_EGRESS.md](./06_EGRESS.md) - Egress: the optional VPN route, its status and usage
8. [07_V2_API.md](./07_V2_API.md) - v2 endpoints: Keenable-first search with intent routing, self-hosted extraction pipeline with a URL-level cache, page monitoring
9. [08_V2_CLIENT_LIBRARY.md](./08_V2_CLIENT_LIBRARY.md) - Python client library for v2: app-owned settings, retries, signing, idempotency, served by the gateway
10. [09_V2_DISCOVERY.md](./09_V2_DISCOVERY.md) - v2 discovery (feeds, sitemaps, listing-page items, site maps), seen streams, Google News link resolution
11. [10_V2_FIELDS.md](./10_V2_FIELDS.md) - v2 structured fields: a caller's JSON Schema answered from each page, every value backed by a verified quote
12. [11_V2_JOBS.md](./11_V2_JOBS.md) - v2 background jobs: large extract, monitor, search and discover batches run by fair-shared workers, results kept a day
13. [12_V2_SNAPSHOTS.md](./12_V2_SNAPSHOTS.md) - v2 snapshots: per-client page history kept on change, citable by id, rendered or diffed later

Usage documentation for callers, outside `design/`:
- [API_USAGE.md](../API_USAGE.md) - the full guide: every v1 and v2 endpoint, with examples.

---

## High-Level Architecture

The Search Gateway is a **unified API layer** that aggregates multiple search and content extraction providers (Brave, Tavily, Firecrawl, Google CSE, DuckDuckGo, Jina, etc.) behind a single interface.

### System Diagram

```mermaid
graph TB
    Client[Client Application]
    
    subgraph "Search Gateway"
        API[FastAPI Router<br/>api.py]
        Selector[ProviderSelector<br/>routing logic]
        Cache[(SQLite Cache<br/>web_cache)]
        RateLimiter[RateLimiter<br/>TokenBucket]
        CircuitBreaker[CircuitBreaker]
        UsageDB[(SQLite DB<br/>usage_events)]
        
        subgraph "Provider Adapters"
            Brave[Brave]
            Tavily[Tavily]
            Firecrawl[Firecrawl]
            Jina[Jina]
            Headless[Headless]
            Others[... 20+ more]
        end
    end
    
    ExternalAPIs[External Provider APIs]
    
    Client -->|HTTP Request| API
    API --> Selector
    Selector --> Cache
    Cache -->|miss| RateLimiter
    RateLimiter --> CircuitBreaker
    CircuitBreaker --> Brave
    CircuitBreaker --> Tavily
    CircuitBreaker --> Firecrawl
    CircuitBreaker --> Jina
    CircuitBreaker --> Headless
    CircuitBreaker --> Others
    Brave --> ExternalAPIs
    Tavily --> ExternalAPIs
    Firecrawl --> ExternalAPIs
    Others --> ExternalAPIs
    API --> UsageDB
    Cache -->|hit| API
```

---

## Core Design Principles

### 1. **Provider Agnosticism**
- Clients use a unified interface regardless of backend provider
- Automatic fallback to alternative providers on failure
- Provider selection based on operation type, availability, and cost

### 2. **Transparent Caching**
- SQLite-backed response cache with configurable TTL
- Stale-while-revalidate support for background refresh
- Cache modes: `prefer-cache`, `bypass`, `only-cache`, `stale-while-revalidate`
- Cache hits return `X-Cache: HIT` header and don't consume provider quota

### 3. **Governance & Cost Control**
- **Rate limiting**: Per-client RPS/RPM limits with token bucket algorithm
- **Budget enforcement**: Daily USD caps and monthly unit caps per provider
- **Circuit breakers**: Automatic provider disabling on repeated failures
- **Usage tracking**: All requests logged to `usage_events` table with cost estimation

### 4. **Composable Operations**
Each provider supports one or more typed operations:
- `search:web`, `search:news`, `search:academic`, `search:social`
- `extract:web`, `extract:article`, `extract:structured`
- `map:site`, `crawl:site`
- `ai:grounding`, `ai:segment`, `ai:embed`
- `fetch:*`, `trending:*` (provider-specific retrieval)

### 5. **Observability**
- **Prometheus metrics**: Request counts, latencies, cache hit rates, costs
- **OpenTelemetry traces**: Distributed tracing support
- **Structured logging**: JSON-formatted logs with request context
- **Usage dashboard**: Real-time frontend showing provider stats, cache metrics, recent requests

---

## Technology Stack

| Layer | Technology |
|-------|------------|
| **API Framework** | FastAPI (Python 3.11+) |
| **Storage** | SQLite (cache, usage events, budgets, idempotency) |
| **Frontend** | Next.js (React, TypeScript) |
| **HTTP Client** | httpx (async) |
| **Metrics** | Prometheus client |
| **Tracing** | Open Telemetry |
| **Config** | YAML (providers, client overrides) |

---

## Key Components

### Backend (Python)

| Module | Purpose |
|--------|---------|
| `routers/api.py` | Main FastAPI endpoints (`/v1/search`, `/v1/extract`, etc.); registers the v2 routes |
| `v2/` | v2 search, extraction and monitoring endpoints ([07_V2_API.md](./07_V2_API.md)) |
| `adapters/` | Provider adapter implementations (Brave, Tavily, etc.) |
| `config/` | Provider catalog, client overrides, operations mapping |
| `rate_limit/` | Rate limiter and circuit breaker |
| `storage/` | SQLite database operations (cache, usage, budgets) |
| `models/` | Pydantic request/response models |
| `security/` | Client authentication |

### Frontend (TypeScript/React)

| Component | Purpose |
|-----------|---------|
| `app/page.tsx` | Main dashboard with 6 tabs: Overview, Providers, Apps, Egress, Testing, Admin |
| Overview Tab | Cache stats, usage chart, recent requests table (app names clickable → Apps detail) |
| Providers Tab | Per-provider metrics, charts, quota display |
| Apps Tab | Per-`client_id` aggregates (list view) and detail view (summary cards, provider/action breakdowns, filtered requests table) |
| Egress Tab | VPN status (Mullvad/gluetun) and request counts per provider; the header badge shows `VPN active\|idle\|off`. See [06_EGRESS.md](./06_EGRESS.md) |
| Testing Tab | Interactive API testing with operation/provider selectors, dynamic forms, response viewer |
| Admin Tab | Reload catalog, refresh pricing, evict cache |

#### URL-driven navigation
- Selected tab and selected app are driven by URL search params (`?tab=…&app=…`) via `useSearchParams`/`useRouter`. Back/forward and direct links work for any tab or app detail page.
- Other filter state (provider/action/status/time-range) remains local to the component; promoting it to URL params is a future enhancement.

#### Testing Tab Features
- **Operation selector**: Choose from 60+ operations (search:web, extract:web, crawl:site, etc.)
- **Provider selector**: Dynamically filtered to show only providers supporting selected operation
- **Parameter forms**: Context-sensitive inputs based on operation type
- **Advanced options**: Headers, wait conditions, timeouts for extract operations
- **Response viewer**: JSON output with status, latency, cache hit, and cost info
- **Request history**: Session-based history with one-click replay

---

## Request Lifecycle

```mermaid
sequenceDiagram
    participant C as Client
    participant API as FastAPI
    participant Cache as SQLite Cache
    participant RL as RateLimiter
    participant Adapter as Provider Adapter
    participant Ext as External API
    participant DB as usage_events
    
    C->>API: POST /v1/search {query, provider}
    API->>Cache: check cache_key
    alt Cache Hit
        Cache-->>API: cached response
        API->>DB: log usage (units=0, cost=$0, cache_hit=true)
        API-->>C: 200 OK + X-Cache: HIT
    else Cache Miss
        Cache-->>API: null
        API->>RL: check rate limit
        RL-->>API: allowed
        API->>Adapter: search(query)
        Adapter->>Ext: HTTP request
        Ext-->>Adapter: response
        Adapter-->>API: SearchResult[]
        API->>Cache: store response
        API->>DB: log usage (units=1, cost=$0.005)
        API-->>C: 200 OK + X-Cache: MISS
    end
```

---

## Configuration Files

| File | Location | Purpose |
|------|----------|---------|
| `provider-catalog.yaml` | Project root | Provider metadata, pricing, limits, operations |
| `client-overrides.yaml` | Project root | Per-client rate limits, budgets and v2 settings |
| `provider-catalog.local.yaml`, `client-overrides.local.yaml` | Project root, optional | One deployment's own providers, limits and clients, merged key by key over the shipped files |
| `.env` | Project root | API keys, database paths |
| `docker-compose.yml` | Project root | Container orchestration |

---

## Security Model

1. **Client Authentication**: All API requests require an `X-Client-Id` header; a client listed in `API_KEYS`, `API_KEYS_SHA256` or `HMAC_SECRETS` must also present its key or signature, and an unlisted client is accepted without one
2. **Admin Endpoints**: `/v1/admin/*` answers only client ids listed in `ADMIN_CLIENT_IDS`
3. **API Key Storage**: Provider API keys stored in environment variables
4. **Budget Enforcement**: Automatic 429 rejection when daily/monthly limits exceeded
5. **Idempotency**: `Idempotency-Key` header support to prevent duplicate operations

---

## Performance Characteristics

| Feature | Specification |
|---------|---------------|
| **Cache Hit Latency** | < 10ms (SQLite lookup) |
| **Cache Miss Latency** | 200ms - 5s (depends on provider) |
| **Max Concurrent Requests** | Configurable per provider (default: 10) |
| **Cache TTL** | 12 hours (search), 48 hours (extract); extract caches only complete successes ([03_CACHING.md](./03_CACHING.md#what-may-be-cached)) |
| **Database** | Single SQLite file, vacuum on startup |
| **Frontend** | Static build, client-side data fetching |

---

## Extensibility

### Adding a New Provider

1. Create adapter in `backend/src/gateway/adapters/<name>.py`
2. Inherit from `BaseAdapter` or `NoAuthAdapter`
3. Implement required operations (e.g., `search()`, `extract()`)
4. Add provider to `provider-catalog.yaml` with pricing and limits
5. Register in `config/registry.py`

### Adding a New Operation

1. Define operation in `config/operations.py` → `ENDPOINT_DEFAULT_OPERATIONS`
2. Update request/response models in `models/`
3. Add endpoint handler in `routers/api.py`
4. Map operation to providers in `provider-catalog.yaml`

---

## Design Trade-offs

| Decision | Rationale | Alternative Considered |
|----------|-----------|------------------------|
| **SQLite for cache/storage** | Simple deployment, no external dependencies | Redis (requires separate service) |
| **Unified `/v1/search` endpoint** | Simplicity for clients | Separate endpoints per provider |
| **YAML configuration** | Human-readable, version-controlled | Database-stored config |
| **Token bucket rate limiting** | Smooth traffic shaping | Fixed window (bursty) |
| **Synchronous cache check** | Guaranteed freshness | Async with eventual consistency |

---

## Next Steps

- See [01_ARCHITECTURE.md](./01_ARCHITECTURE.md) for detailed component architecture
- See [02_PROVIDERS.md](./02_PROVIDERS.md) for provider adapter design
- See [03_CACHING.md](./03_CACHING.md) for cache implementation details
- See [04_GOVERNANCE.md](./04_GOVERNANCE.md) for rate limiting and budgets
- See [05_API_DESIGN.md](./05_API_DESIGN.md) for API specification
- See [06_EGRESS.md](./06_EGRESS.md) for the optional VPN route, its status and usage
- See [07_V2_API.md](./07_V2_API.md) for the v2 search, extraction and monitoring endpoints
