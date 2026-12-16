# Architecture

This document describes the component layout, data flow, and system organization of the Search Gateway.

---

## Directory Structure

```
search-gateway/
├── backend/
│   ├── src/gateway/
│   │   ├── routers/           # FastAPI endpoints
│   │   │   └── api.py         # Main application with ~60 endpoints
│   │   ├── adapters/          # Provider integrations
│   │   │   ├── base.py        # BaseAdapter, NoAuthAdapter, egress-proxy resolution
│   │   │   ├── brave.py       # Brave Search API
│   │   │   ├── tavily.py      # Tavily AI Search
│   │   │   ├── firecrawl.py   # Firecrawl web scraping
│   │   │   ├── reddit_composite.py # Reddit PRIMARY: live+archive+RSS router (REDDIT_BACKEND=auto)
│   │   │   ├── reddit_live.py      # Reddit live tier: headless Chromium on logged-out reddit.com
│   │   │   ├── reddit_arctic.py    # Reddit archive backend (Arctic Shift)
│   │   │   ├── reddit_rss.py       # Reddit live backend (public Atom feeds)
│   │   │   ├── reddit.py           # Reddit OAuth backend (REDDIT_BACKEND=oauth, needs a registered app)
│   │   │   └── ...            # one module per provider
│   │   ├── config/            # Configuration management
│   │   │   ├── config.py      # ProviderCatalog, ClientOverrides
│   │   │   ├── registry.py    # ProviderRegistry (adapter factory)
│   │   │   └── operations.py  # ProviderSelector (routing logic)
│   │   ├── rate_limit/        # Governance
│   │   │   ├── rate_limit.py  # RateLimiter (token bucket)
│   │   │   └── breaker.py     # CircuitBreaker
│   │   ├── storage/           # SQLite persistence
│   │   │   ├── storage.py     # Cache, usage tracking
│   │   │   └── budgets.py     # Budget queries
│   │   ├── models/            # Pydantic schemas
│   │   │   ├── requests.py    # Request models
│   │   │   └── responses.py   # Response models
│   │   ├── security/          # Authentication
│   │   │   └── auth.py        # Client/admin auth
│   │   └── util/              # Shared utilities
│   │       ├── reddit_media.py # Reddit media resolution (galleries, video, imgur, gallery-dl)
│   │       ├── local_modules.py # Loads a deployment's own optional modules (gateway.local)
│   │       └── egress.py      # VPN route request counts
│   └── config/schemas/        # JSON Schema of the provider catalog
├── provider-catalog.yaml      # Providers: operations, limits, pricing (+ optional .local.yaml overlay)
├── client-overrides.yaml      # Per-client settings (+ optional .local.yaml overlay)
├── frontend/
│   └── src/app/
│       └── page.tsx           # Dashboard UI (6 tabs incl. Egress)
├── gluetun/
│   └── auth/config.toml       # gluetun control-server auth (public read-only publicip route)
├── docs/
│   └── design/               # Design documentation
├── gateway.db                # SQLite database
└── docker-compose.yml        # Orchestration (gateway, frontend, gluetun VPN sidecar)
```

---

## Core Components

### 1. FastAPI Application (`app.py`, `routers/api.py`)

The application is created by `create_app()` in `routers/api.py`:

```python
def create_app() -> FastAPI:
    app = FastAPI(
        title="Search Gateway",
        description="Unified API for multiple search providers",
        version="1.0.0"
    )
    
    # Dependency injection
    catalog = ProviderCatalog(path="config/provider-catalog.yaml")
    overrides = ClientOverrides(path="config/client-overrides.yaml")
    registry = ProviderRegistry(catalog)
    limiter = RateLimiter(catalog, overrides)
    breaker = CircuitBreaker()
    selector = ProviderSelector(catalog, registry, limiter, breaker)
    
    # Register endpoints
    @app.post("/v1/search")
    async def search_endpoint(...): ...
    
    @app.post("/v1/extract")
    async def extract_endpoint(...): ...
    
    return app
```

**Key responsibilities:**
- Instantiate shared dependencies (catalog, registry, limiter)
- Define API endpoints
- Handle request validation (Pydantic)
- Coordinate between cache, rate limiter, provider selection, and adapters

---

### 2. Provider Catalog (`config/config.py`)

**`ProviderCatalog`** loads and manages `provider-catalog.yaml`:

```yaml
providers:
  brave:
    display_name: "Brave Search"
    active_plan: "free"
    plans:
      free:
        limits:
          monthly_cap: 15000
        pricing_usd:
          search: 0.003
    ops:
      - search:web
      - search:news
```

**Capabilities:**
- Loads provider metadata (pricing, limits, operations)
- Supports multiple plans per provider (free, paid, enterprise)
- Validates against JSON schema
- Persists changes back to YAML

**`ClientOverrides`** loads `client-overrides.yaml`:

```yaml
clients:
  premium-client:
    brave:
      limits:
        rps: 20
        monthly_cap: 100000
```

---

### 3. Provider Registry (`config/registry.py`)

**`ProviderRegistry`** is the adapter factory:

```python
class ProviderRegistry:
    def __init__(self, catalog: ProviderCatalog):
        self.catalog = catalog
        self.adapters: Dict[str, Any] = {}
        self.reload()
    
    def reload(self):
        self.adapters = {
            'brave': BraveAdapter(api_key=os.getenv('BRAVE_API_KEY')),
            'tavily': TavilyAdapter(api_key=os.getenv('TAVILY_API_KEY')),
            'firecrawl': FirecrawlAdapter(api_key=os.getenv('FIRECRAWL_API_KEY')),
            # ... one per provider
        }
    
    def get(self, name: str) -> BaseAdapter:
        return self.adapters.get(name)
```

**Responsibilities:**
- Instantiate all provider adapters with API keys
- Expose `get(name)` for adapter lookup
- `list_capabilities()` for provider metadata

---

### 4. Provider Selector (`config/operations.py`)

**`ProviderSelector`** implements the routing algorithm:

```python
class ProviderSelector:
    def select(
        self,
        operation: str,              # e.g., "search:web"
        client_id: str,
        provider: Optional[str] = None,
        providers: Optional[List[str]] = None,
        fallback: Optional[bool | List[str]] = None,
    ) -> SelectionResult:
        # 1. Explicit provider override
        if provider:
            return SelectionResult(providers=[provider])
        
        # 2. Explicit provider list
        if providers:
            return SelectionResult(providers=providers)
        
        # 3. Auto-select from operation→provider map
        candidates = self.get_providers_for_operation(operation)
        
        # 4. Filter by availability (circuit open, rate limited)
        available = [
            p for p in candidates
            if self.check_availability(p, client_id).available
        ]
        
        return SelectionResult(providers=available)
```

**Capabilities:**
- Maps operations to providers (from catalog)
- Checks availability (circuit state, rate limits)
- Returns ordered list with fallback support

---

### 5. Adapters (`adapters/`)

All adapters inherit from `BaseAdapter`:

```python
class BaseAdapter:
    name: str
    
    def capabilities(self) -> Dict[str, Any]:
        """Return supported operations and filters."""
        return {"ops": ["search:web"], "filters_supported": []}
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """Execute search operation."""
        raise NotImplementedError
    
    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        """Execute extract operation."""
        raise NotImplementedError
```

**Adapters:**
- **Search**: `brave`, `tavily`, `google_cse`, `duckduckgo`
- **Extract**: `firecrawl`, `jina`, `headless`, `headless_playwright`
- **Academic**: `arxiv`, `semantic_scholar`, `openalex`
- **Social**: `reddit` (PRIMARY: `reddit_composite` takes ranking and live numbers from a headless session on logged-out reddit.com (`reddit_live`), full objects from the Arctic Shift archive, and falls back to the archive and reddit.com's public Atom feeds on observed health, `REDDIT_BACKEND=auto`; dedicated `/v1/reddit/*` endpoints — see [02_PROVIDERS.md § Reddit](./02_PROVIDERS.md#reddit)), `github`, `hackernews`, `lemmy`, `x` (Twitter/X: x.com's logged-out pages, with the X API as a backstop capped by a gateway-wide daily budget in `x.db`; see [02_PROVIDERS.md § X](./02_PROVIDERS.md#x-twitter)); `nitter` is disabled
- **Media**: `youtube`, `tmdb`, `omdb`, `igdb`, `musicbrainz`
- **News**: `newsapi`, `gnews`

**Egress routing:** requests go out directly unless they opt into the **VPN route** (`GATEWAY_PROXY_URL`, Mullvad through gluetun) - `BaseAdapter.client` returns a direct or proxy-bound `httpx.AsyncClient`; adapters with their own client (`brave`, `tavily`, `headless`), the `ddgs`-based `duckduckgo`, and the Playwright browser apply the same decision (see [§9 Egress Proxy](#9-egress-proxy-optional-vpn)). Status and usage: [06_EGRESS.md](./06_EGRESS.md).

**Optional local modules:** a deployment can add providers, Reddit backends, link resolvers and endpoints of its own in the package `gateway.local`, without changing the shipped files. `util/local_modules.py` names the hooks and loads the modules that exist; without the package the gateway runs as shipped.

---

### 6. Rate Limiter (`rate_limit/rate_limit.py`)

**`RateLimiter`** uses token bucket algorithm:

```python
class RateLimiter:
    def check(self, client_id: str, provider: str) -> Tuple[bool, Optional[float], Optional[int]]:
        """
        Returns: (allowed, retry_after_sec, reset_epoch)
        """
        rps, rpm, burst = self._effective_limits(client_id, provider)
        
        # Check RPM (fixed window)
        if rpm:
            count = self.rpm_counters.get((client_id, provider), (0, time.time()))
            if count[0] >= rpm:
                return False, retry_after, reset_epoch
        
        # Check RPS (token bucket)
        if rps:
            bucket = self.buckets.get((client_id, provider))
            if not bucket or not bucket.allow():
                return False, bucket.time_to_next_token(), None
        
        return True, None, None
```

**Features:**
- Per-client, per-provider limits
- Supports RPS, RPM, burst
- Returns retry-after for 429 responses

---

### 7. Circuit Breaker (`rate_limit/breaker.py`)

**`CircuitBreaker`** prevents cascading failures:

```python
class CircuitBreaker:
    def record_success(self, provider: str): ...
    def record_failure(self, provider: str): ...
    def is_open(self, provider: str) -> bool: ...
```

**States:**
- **Closed**: Normal operation
- **Open**: Too many failures, reject all requests
- **Half-Open**: Allow test request to check recovery

Reddit uses a **dedicated `EscalatingCircuitBreaker`** (3 fails → 5m → 15m → 30m, reset on any success) because Reddit's outages last minutes to hours — see [04_GOVERNANCE.md](./04_GOVERNANCE.md#escalating-circuit-breaker-reddit).

---

### 8. Storage (`storage/storage.py`)

SQLite database with 6 tables:

| Table | Purpose |
|-------|---------|
| `web_cache` | Cached responses (payload, TTL, staleness) |
| `usage_events` | Request logs (provider, cost, latency, cache_hit); rows older than `USAGE_RETENTION_DAYS` (default 90) are purged hourly in batches - see [04_GOVERNANCE.md](./04_GOVERNANCE.md) § Retention |
| `budgets` | Per-client budget overrides |
| `idempotency` | Idempotency key storage; rows past `created_at + ttl_sec` are purged at most hourly from `idem_put` |
| `pricing_refresh_log` | Pricing update history |
| `egress_usage` | Daily request counts of the VPN route, keyed `(day, egress, provider, target)` - see [06_EGRESS.md](./06_EGRESS.md) |

**Key functions:**
- `cache_get(key)`, `cache_put(key, payload, ttl)`
- `record_usage(event)`
- `get_provider_stats()` — cached vs actual breakdown
- `list_apps(start_ts, end_ts)` — per-`client_id` aggregates within a time range (used by `/v1/metrics/apps`); returns `{client_id, last_ts, first_ts, request_count, total_cost, total_units, avg_latency_ms, cache_hits, providers[]}` sorted by `last_ts` desc

---

### 9. Egress Proxy (optional VPN)

Outbound provider traffic can be **selectively** routed through an HTTP proxy — typically a VPN tunnel — instead of the gateway's normal connection. The design goal is on-demand, per-provider/per-request routing rather than all-or-nothing container-level tunneling.

**Topology.** A `gluetun` sidecar container (in `docker-compose.yml`) holds the Mullvad WireGuard tunnel and exposes a built-in HTTP proxy on `:8888`. The gateway reaches it over the Compose network as `http://gluetun:8888` and forwards selected requests through it; gluetun egresses them via the tunnel. The gateway container itself stays unprivileged — only `gluetun` needs `NET_ADMIN` / `/dev/net/tun`. gluetun fails closed: if the tunnel drops, proxied requests fail instead of leaving over the gateway's own address.

```
client → gateway ──direct───────────────→ provider     (default)
                 └─proxied─→ gluetun ─VPN─→ provider     (use_proxy / default-routed)
```

**Resolution.** `GATEWAY_PROXY_URL` (e.g. `http://gluetun:8888`) enables the feature; when unset, routing is disabled everywhere. `ProviderRegistry._apply_proxy_config()` stamps the proxy URL and a per-provider default onto every adapter at load (defaults come from the `GATEWAY_PROXY_PROVIDERS` env list or a catalog `use_proxy` flag). At request time, `resolve_proxy()` in `adapters/base.py` combines a per-request override — carried in a `ContextVar` set at the API boundary from the request's `use_proxy` option — with the provider default:

```
effective = request.use_proxy  if set  else  provider_default
route via proxy ⇔ GATEWAY_PROXY_URL is set AND effective is true
```

Precedence: **per-request `use_proxy` > provider default > off**.

**Per-adapter wiring** (all converge on the same `resolve_proxy` decision):

| Adapter kind | How it routes |
|---|---|
| `BaseAdapter` / `NoAuthAdapter` subclasses | `client` property returns a direct or proxied `httpx.AsyncClient`; `AdapterConfig` carries `proxy` + `use_proxy_default` |
| `brave`, `tavily`, `headless` (own client) | same lazy direct/proxied `client` property, fed by registry-set attributes |
| `duckduckgo` (`ddgs` library) | builds a `DDGS(proxy=…)` instance when selected |
| `headless_playwright` (browser) | passes `proxy={"server": …}` to the request's `BrowserContext` (the shared Chromium itself is launched unproxied) |

`x` does not use `resolve_proxy`: its page reads follow `X_WEB_EGRESS` (default `direct`; the VPN route is opt-in there), and its X API calls always go direct, so `use_proxy` has no effect on it.

Status, request counts and the `/v1/egress/vpn` endpoint: [06_EGRESS.md](./06_EGRESS.md).

See [API_USAGE.md § Routing requests through a VPN](../API_USAGE.md#routing-requests-through-a-vpn) for the client-facing controls.

---

## Data Flow: Search Request

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Selector as ProviderSelector
    participant Cache
    participant RateLimiter
    participant CircuitBreaker
    participant Adapter
    participant External as External API
    participant DB as SQLite
    
    Client->>API: POST /v1/search {query}
    API->>API: Validate request (Pydantic)
    API->>Selector: select(operation="search:web")
    Selector->>CircuitBreaker: is_open(provider)?
    CircuitBreaker-->>Selector: closed
    Selector-->>API: SelectionResult([brave, tavily])
    
    API->>Cache: cache_get(key)
    Cache-->>API: null (miss)
    
    API->>RateLimiter: check(client_id, brave)
    RateLimiter-->>API: allowed=True
    
    API->>Adapter: brave.search(query)
    Adapter->>External: HTTP GET
    External-->>Adapter: JSON response
    Adapter-->>API: SearchResult[]
    
    API->>Cache: cache_put(key, results, ttl=48h)
    API->>DB: record_usage({"provider": "brave", "units_used": 1, "cost": 0.003})
    API-->>Client: 200 OK + results
```

---

## Data Flow: Cache Hit

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Cache
    participant DB
    
    Client->>API: POST /v1/search {query}
    API->>Cache: cache_get(key)
    Cache-->>API: {payload, stale=false}
    
    API->>DB: record_usage({"cache_hit": true, "units_used": 0, "cost": 0})
    API-->>Client: 200 OK + X-Cache: HIT + results
```

---

## Dependency Injection

All components are instantiated once in `create_app()`:

```python
# Singleton instances
catalog = ProviderCatalog(...)         # Loads YAML config
overrides = ClientOverrides(...)       # Per-client limits
registry = ProviderRegistry(catalog)   # Adapter factory
limiter = RateLimiter(catalog, overrides)
breaker = CircuitBreaker()
selector = ProviderSelector(catalog, registry, limiter, breaker)
```

**Benefits:**
- Single source of truth (catalog)
- Shared state (limiter counters, circuit breaker)
- Easy testing (inject mocks)

---

## Configuration Hot-Reload

Admin can trigger reload without restarting:

```bash
POST /v1/admin/reload-providers
X-Admin: <secret>
```

This calls:
```python
catalog.reload()
registry.reload()
selector.rebuild_index()
```

---

## Extension Points

### Adding a New Adapter

1. Create `backend/src/gateway/adapters/newprovider.py`:
   ```python
   from gateway.adapters.base import BaseAdapter
   
   class NewProviderAdapter(BaseAdapter):
       name = "newprovider"
       
       def capabilities(self):
           return {"ops": ["search:web"]}
       
       async def search(self, req):
           # Implementation
           pass
   ```

2. Register in `config/registry.py`:
   ```python
   self.adapters['newprovider'] = NewProviderAdapter(api_key=...)
   ```

3. Add to `config/provider-catalog.yaml`:
   ```yaml
   providers:
     newprovider:
       ops: [search:web]
       pricing_usd: {search: 0.001}
       limits: {monthly_cap: 10000}
   ```

### Adding a New Endpoint

1. Define in `routers/api.py`:
   ```python
   @app.post("/v1/custom")
   async def custom_endpoint(req: CustomRequest, x_client_id: str = Depends(require_client)):
       # Implementation
       pass
   ```

2. Add request/response models to `models/`

---

## Performance Optimization

| Technique | Implementation |
|-----------|----------------|
| **Async I/O** | httpx async client for all provider calls |
| **Connection pooling** | httpx.AsyncClient with keep-alive |
| **Caching** | SQLite with in-memory index for common keys |
| **Rate limit batching** | Token bucket updated per-request, not per-adapter |
| **Lazy loading** | Adapters initialized on first access |

---

## Container Process Model

The `gateway` service sets `init: true` (`docker-compose.yml`), so PID 1 is tini (`/sbin/docker-init`) and `uvicorn` runs as its child.

**Invariant: PID 1 must reap orphaned children.** Any subprocess-spawning provider - `headless_playwright` (Playwright -> node driver -> chromium), `reddit_live` (its own Playwright driver and chromium), `gallery-dl`, `reddit_media` - can leave grandchildren whose immediate parent exits first. Those orphans reparent to PID 1. `uvicorn` never calls `wait()`, so with uvicorn as PID 1 every orphan becomes a permanent zombie holding a PID slot until the cgroup `pids.max` is exhausted, at which point the container cannot fork and **all** endpoints fail, not only the provider that leaked.

Removing `init: true` reintroduces the leak silently: it is invisible in application logs and in `docker compose ps` (the container stays `healthy`), surfacing only as a rising `pids.current`.

| Check | Command |
|---|---|
| PID 1 is tini | `docker exec search-gateway cat /proc/1/cmdline` |
| Live PID count | `cat /sys/fs/cgroup/system.slice/docker-$(docker inspect -f '{{.Id}}' search-gateway).scope/pids.current` |
| Zombie count | `ps -eo stat= \| grep -c '^Z'` |

A steady-state PID count in the single digits is normal; a count that climbs monotonically with extraction volume indicates reaping is broken.

### Memory allocator

The gateway process runs on **jemalloc**, preloaded into uvicorn alone by the Dockerfile `CMD` (`env LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2 MALLOC_CONF=background_thread:true uvicorn ...`).

- **Why:** page analysis, gunzip, document conversion and snapshot packing run in `asyncio.to_thread` workers, and lxml, trafilatura, readability and PyMuPDF allocate large, short-lived blocks with `malloc`.
  - Under glibc malloc each worker thread gets its own arena, and after the first large free the dynamic mmap and trim thresholds ratchet to 32 MB and 64 MB, so a thread arena is never trimmed and keeps the largest job its thread ever ran.
  - Measured in production on 2026-11-07 after 2.7 days: 3.7 GB resident plus swapped, about 300 MB of it live; 52 thread arenas held 2.6 GB for 41 MB of live allocations.
    It read as a leak and would have reached the container's 5 GB memory cap.
  - jemalloc returns freed pages to the kernel after `dirty_decay_ms` (10 s), purged by a background thread even when an arena is idle.
    In a threaded lxml test, glibc held 554 MB 15 s after the work ended and jemalloc 57 MB (6 MB live).
- **Invariant: only the gateway process is preloaded.** `gateway/app.py` calls `confine_preload()` (`backend/src/gateway/util/allocator.py`) before anything can spawn a subprocess, so Playwright's node driver, Chromium, gallery-dl and curl keep their own allocators.
  Chromium ships its own `malloc` (PartitionAlloc); a second interposed allocator can split a `malloc`/`free` pair between the two.
- **Invariant: single uvicorn worker.** A `--workers N` child starts without the preload and runs on glibc.
- **Failure mode:** a lost preload (a changed `CMD`, a compose `command:` override, a different image architecture) is silent apart from memory growth.
  The startup line `memory allocator: ...` (logger `gateway.memory`) is a `WARNING` on Linux when the allocator is not jemalloc.
- jemalloc's transient peak during a burst is higher than glibc's (dirty pages wait up to 10 s), so size a memory cap for bursts, not for the idle level.

| Check | Command |
|---|---|
| Allocator, RSS, swap, threads, jemalloc counters | `GET /v1/admin/memory` (admin client) |
| Memory over time | `docker logs search-gateway \| grep '"event": "memory"'` (every `MEMORY_LOG_INTERVAL_SEC`, default 900) |
| jemalloc in the gateway, not in Chromium | `docker exec search-gateway grep -c jemalloc /proc/<pid>/maps` for the uvicorn pid (1 or more) and a chromium pid (0) |

`jemalloc.allocated_bytes` is live memory; RSS far above it with jemalloc loaded points at memory outside malloc (Python's own arenas, thread stacks) or at a genuine leak in live objects.

---

## Monitoring & Observability

1. **Prometheus Metrics** (`/v1/metrics`):
   - `gateway_requests_total{provider, action, status}`
   - `gateway_cache_hits_total{provider, action}`
   - `gateway_request_duration_seconds{provider, action}`
   - `gateway_egress_bytes_total{provider, egress}`, `gateway_egress_requests_total{provider, egress, outcome}`, `gateway_egress_rotations_total{provider, egress}` (see [06_EGRESS.md](./06_EGRESS.md))

2. **Structured Logging**:
   ```python
   logging.getLogger("gateway").info("search", extra={
       "extra_fields": {
           "request_id": "...",
           "provider": "brave",
           "ms": 234
       }
   })
   ```

   All log output goes through the root `JsonFormatter` (`util/common.py`, installed in `routers/api.py`; disable with `LOG_FORMAT=text`; level via `LOG_LEVEL`). A logged exception (`logger.exception`, `exc_info=True`) keeps its type and traceback in the line's `exc_type` and `exc` fields; before 2026-10-26 the formatter dropped them, so production errors carried no cause. **Adapters must log via a module logger (`logger = logging.getLogger(__name__)`), never `print()`**: a bare `print` writes to stdout unformatted, so it carries no timestamp, level, or `request_id`, ignores `LOG_LEVEL`, and breaks log parsing. Level convention inside an adapter: `DEBUG` for per-step/per-URL traces, `WARNING` for a single item failing within a batch that still returns results, `ERROR` for a failure that aborts the whole provider call. Request-level summaries are emitted by the router, so adapters should not duplicate them at `INFO`.

3. **OpenTelemetry Traces**:
   ```python
   from opentelemetry import trace
   
   with tracer.start_as_current_span("provider_call"):
       result = await adapter.search(...)
   ```

---

## Next Steps

- See [02_PROVIDERS.md](./02_PROVIDERS.md) for adapter pattern details
- See [03_CACHING.md](./03_CACHING.md) for cache implementation
- See [04_GOVERNANCE.md](./04_GOVERNANCE.md) for rate limiting logic
- See [05_API_DESIGN.md](./05_API_DESIGN.md) for API reference
