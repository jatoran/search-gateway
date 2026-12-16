# Governance & Usage Tracking

This document describes rate limiting, budget enforcement, circuit breakers, and usage tracking.

---

## Rate Limiting

### Token Bucket Algorithm

**Implementation**: `backend/src/gateway/rate_limit/rate_limit.py`

The gateway uses the **token bucket algorithm** for smooth traffic shaping:

```python
class Token Bucket:
    def __init__(self, rate_per_sec: float, burst: float):
        self.rate = rate_per_sec        # Tokens per second
        self.burst = burst               # Max bucket size
        self.tokens = burst              # Current tokens
        self.last_refill = time.monotonic()
    
    def allow(self) -> bool:
        # Refill tokens
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.last_refill = now
        
        # Consume 1 token
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False
```

**Benefits**:
- **Smoothing**: Allows bursts up to `burst` size
- **Fairness**: Refills at steady rate
- **Low latency**: No DB queries per request

---

## Rate Limiter

**RateLimiter** manages per-client, per-provider limits:

```python
class RateLimiter:
    def __init__(self, catalog: ProviderCatalog, overrides: ClientOverrides):
        self.catalog = catalog
        self.overrides = overrides
        self.buckets: Dict[Tuple[str, str], TokenBucket] = {}
        self.rpm_counters: Dict[Tuple[str, str], Tuple[int, float]] = {}
    
    def check(self, client_id: str, provider: str) -> Tuple[bool, Optional[float], Optional[int]]:
        """
        Check if request is allowed.
        
        Returns:
            (allowed, retry_after_sec, reset_epoch)
        """
        rps, rpm, burst = self._effective_limits(client_id, provider)
        
        # Check RPM (fixed window)
        if rpm:
            key = (client_id, provider)
            count, window_start = self.rpm_counters.get(key, (0, time.time()))
            
            # Reset if new minute
            if time.time() - window_start >= 60:
                count, window_start = 0, time.time()
            
            if count >= rpm:
                reset_epoch = int(window_start + 60)
                retry_after = reset_epoch - time.time()
                return False, retry_after, reset_epoch
            
            # Increment counter
            self.rpm_counters[key] = (count + 1, window_start)
        
        # Check RPS (token bucket)
        if rps:
            key = (client_id, provider)
            bucket = self.buckets.get(key)
            if not bucket:
                bucket = TokenBucket(rate_per_sec=rps, burst=burst)
                self.buckets[key] = bucket
            
            if not bucket.allow():
                retry_after = bucket.time_to_next_token()
                return False, retry_after, None
        
        return True, None, None
```

---

## Limit Configuration

### Provider Catalog

`backend/config/provider-catalog.yaml`:

```yaml
providers:
  brave:
    active_plan: "free"
    plans:
      free:
        limits:
          rps: 1                 # 1 request per second
          rpm: 15                # 15 requests per minute
          burst: 5               # Allow 5-request burst
          monthly_cap: 15000     # 15k requests per month
```

### Client Overrides

`backend/config/client-overrides.yaml`:

```yaml
clients:
  premium-client:
    brave:
      limits:
        rps: 10
        rpm: 600
        monthly_cap: 1000000
```

**Priority**: Non-null client provider overrides > active plan limits > catalog defaults

---

## Budget Enforcement

### Daily USD Budget

**SQLite table**: `budgets`

```sql
CREATE TABLE budgets(
    client_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    daily_usd_limit REAL,
    monthly_units_limit REAL,
    PRIMARY KEY (client_id, provider)
);
```

**Check before request**:
```python
def check_daily_budget(client_id: str, provider: str) -> Tuple[bool, Optional[str]]:
    # Get budget limit
    budget_limit = get_budget_limit(client_id, provider)
    if not budget_limit:
        return True, None  # No budget set
    
    # Calculate today's spend
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0)
    spent = sum_usd_since(client_id, provider, today_start)
    
    if spent >= budget_limit:
        reset_at = (today_start + timedelta(days=1)).isoformat()
        return False, reset_at
    
    return True, None
```

**429 Response**:
```json
{
  "detail": "budget_exceeded",
  "reset_at": "2025-12-16T00:00:00Z"
}
```

### Provider request caps and client unit budgets

Provider request caps are gateway-wide, atomic SQLite reservations applied before each upstream attempt.
See [provider request quotas](02_PROVIDERS.md#provider-request-quotas) for resolution order, reset rules, persistence and the 429 contract.
`storage/budgets.py:monthly_units_remaining` retains the separate, optional `budgets.monthly_units_limit` per-client preflight.
Search and extract pass `catalog_cap=False` to that preflight so a provider request cap is never mistaken for a per-client credit allowance.
Legacy remaining-credit displays are estimates; use `/v1/providers.quotas` or `/v1/limits/effective` for authoritative request-quota usage.

---

## Circuit Breaker

**Implementation**: `backend/src/gateway/rate_limit/breaker.py`

Prevents cascading failures by disabling providers with high error rates:

```python
class CircuitBreaker:
    def __init__(self):
        self.failures: Dict[str, int] = {}
        self.opened_at: Dict[str, float] = {}
        
        self.failure_threshold = 5      # Open after 5 failures
        self.timeout = 60.0             # Try again after 60s
    
    def record_failure(self, provider: str):
        self.failures[provider] = self.failures.get(provider, 0) + 1
        
        if self.failures[provider] >= self.failure_threshold:
            self.opened_at[provider] = time.time()
            logger.warning(f"Circuit opened for {provider}")
    
    def record_success(self, provider: str):
        self.failures[provider] = 0
        if provider in self.opened_at:
            del self.opened_at[provider]
            logger.info(f"Circuit closed for {provider}")
    
    def is_open(self, provider: str) -> bool:
        if provider not in self.opened_at:
            return False
        
        # Check if timeout elapsed (half-open)
        if time.time() - self.opened_at[provider] >= self.timeout:
            del self.opened_at[provider]
            self.failures[provider] = 0
            return False
        
        return True
```

**States**:
- **Closed**: Normal operation
- **Open**: All requests rejected (provider disabled)
- **Half-Open**: Test request allowed after timeout

The shared `CircuitBreaker` defaults: open after 5 failures, 30s cooldown.

---

## Escalating Circuit Breaker (Reddit)

**Implementation**: `EscalatingCircuitBreaker` in `backend/src/gateway/rate_limit/breaker.py`

Reddit's outages last minutes to hours rather than being brief 5xx blips, and a 30s cooldown would keep calling it through an upstream-wide failure. So the Reddit endpoints use a **dedicated** breaker with an escalating cooldown ladder; the shared breaker is untouched, so Brave, Tavily and the others keep its behavior. The breaker backs off *upstream-wide* Reddit failures regardless of backend.

```
trip after 3 consecutive failures, then each failed half-open probe climbs one rung:
  5 min → 15 min → 30 min   (held at 30 min)
```

The ladder is deliberately short: a long top rung turns a transient failure streak into a consumer-visible outage that lasts far longer than the condition that caused it.

- **Half-open = single probe**: only one request is allowed through per cooldown window, so concurrent client traffic can neither stampede the upstream nor over-escalate the ladder.
- **Any success fully resets** it (ladder rewound to closed) — a real `200`, or even a legitimate per-sub `404`/`private`, snaps it shut so normal service resumes immediately.
- **`retry_later` is neither** (an archive rate limit, a media budget spent before anything resolved, or an ambiguous feed `404`): it frees a half-open probe slot but never counts as a failure, so a burst of slow media requests cannot open the breaker for every Reddit consumer. See [02_PROVIDERS.md § When a subreddit is gone](./02_PROVIDERS.md#when-a-subreddit-is-gone).
- While open, Reddit endpoints return `503` with `{"detail":{"error":"upstream_unavailable","reason":"circuit_open: …"}}` and a `Retry-After` header equal to the remaining cooldown. **Fresh cache is still served** during an outage (the breaker gate sits after the cache read).
- **Aggregate-rate control** is per backend: the live session keeps to Reddit's published request budget, the feed to one request per minute, the archive client spaces its requests, and the OAuth backend uses a global `~0.7s/request` throttle (`RedditAdapter._throttle`, `REDDIT_MIN_REQUEST_INTERVAL`). See [02_PROVIDERS.md § Reddit](./02_PROVIDERS.md#reddit).

**Observability / override**:
- `GET /v1/admin/circuit-breaker` → `reddit` block: `{ state: closed|half_open|open, level, cooldown_sec, cooldown_remaining_sec }`.
- `POST /v1/admin/circuit-breaker/reset?provider=reddit` clears it instantly (e.g. once Reddit is confirmed back, to skip a long rung).

**Failure classification feeding the breaker**: only transient outcomes count as failures: transport errors, `5xx`, exhausted retries, and for OAuth a bare `403`/`401`/`429`. Per-sub terminal outcomes (`404`/`private`/`banned`/`quarantined`) count as **successes** (Reddit itself is reachable), so a run of dead subs doesn't trip the breaker.

---

## Usage Tracking

### SQLite Schema

**Table**: `usage_events`

```sql
CREATE TABLE usage_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    project_id TEXT,
    provider TEXT NOT NULL,
    action TEXT NOT NULL,
    request_json TEXT,
    response_meta TEXT,
    units_used REAL,
    usd_estimate REAL,
    latency_ms REAL,
    http_status INTEGER,
    error_code TEXT
);
```

### Retention

- Rows older than `USAGE_RETENTION_DAYS` (env, default `90`; `0` keeps everything) are deleted by a background task started at app startup in `backend/src/gateway/routers/api.py`.
- Each hourly pass calls `storage.usage_purge_step()` repeatedly, 2000 rows per call with a short yield between calls, so request-path inserts never wait behind one large `DELETE`.
- The pass relies on `id` being insert-ordered: when the oldest row is inside the window it returns immediately without scanning.
- Budgets read at most the current month, so they are unaffected; all-time aggregates (`get_provider_stats`, `get_usage_cost_summary`) cover only the retention window.
- Deleted pages are reused by new rows, so the SQLite file stops growing but does not shrink without a `VACUUM`.

### Recording Usage

```python
def record_usage(event: Dict[str, Any]):
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO usage_events(ts, request_id, client_id, project_id, provider, action, request_json, response_meta, units_used, usd_estimate, latency_ms, http_status, error_code)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            int(time.time()),
            event["request_id"],
            event["client_id"],
            event.get("project_id"),
            event["provider"],
            event["action"],
            json.dumps(event.get("request_json")),
            json.dumps(event.get("response_meta")),
            event.get("units_used"),
            event.get("usd_estimate"),
            event.get("latency_ms"),
            event.get("http_status"),
            event.get("error_code"),
        )
    )
    db_conn.commit()
```

**Example**:
```python
record_usage({
    "request_id": "123e4567-...",
    "client_id": "test",
    "provider": "brave",
    "action": "search",
    "request_json": {"query": "Python"},
    "response_meta": {"items_count": 10, "cache_hit": False},
    "units_used": 1,
    "usd_estimate": 0.003,
    "latency_ms": 234,
    "http_status": 200,
    "error_code": None
})
```

### Cache Hit Logging

**Cache hits logged with zero cost**:
```python
record_usage({
    # ...
    "response_meta": {"items_count": 10, "cache_hit": True, "stale": False},
    "units_used": 0,        # No quota consumed
    "usd_estimate": 0.0,    # No cost
    "latency_ms": 0,        # Instant
    "http_status": 200
})
```

---

## Cost Estimation

**File**: `backend/src/gateway/util/pricing.py`

```python
def estimate_cost(catalog, provider, operation, request_obj):
    prov = catalog.effective_provider(provider)
    pricing = prov.get("pricing_usd", {})
    
    # Base price per operation
    price_per_unit = pricing.get(operation, 0.0)
    
    # Units (typically 1, but can vary)
    units = 1
    if "max_results" in request_obj:
        units = max(1, request_obj["max_results"] // 10)
    
    total_usd = price_per_unit * units
    
    return price_per_unit, units, total_usd
```

---

## Metrics & Dashboards

### Prometheus Metrics

**File**: `backend/src/gateway/metrics/metrics.py`

```python
REQS = Counter(
    "gateway_requests_total",
    "Total requests",
    ["provider", "action", "client_id", "status"]
)

CACHE_HITS = Counter(
    "gateway_cache_hits_total",
    "Cache hits",
    ["provider", "action"]
)

DUR = Histogram(
    "gateway_request_duration_seconds",
    "Duration seconds",
    ["provider", "action"]
)

CIRCUIT_STATE = Gauge(
    "gateway_circuit_state",
    "Circuit state per provider (0=closed,1=open)",
    ["provider"]
)
```

**Endpoint**: `/v1/metrics`

```
# HELP gateway_requests_total Total requests
# TYPE gateway_requests_total counter
gateway_requests_total{provider="brave",action="search",status="200"} 450

# HELP gateway_cache_hits_total Cache hits
# TYPE gateway_cache_hits_total counter
gateway_cache_hits_total{provider="brave",action="search"} 350
```

### Usage API

**Endpoint**: `/v1/metrics/usage`

```json
{
  "groups": [
    {
      "group": {"provider": "brave"},
      "buckets": [
        {
          "ts": "2025-12-15T00:00:00Z",
          "requests": 100,
          "usd_estimate": 0.30,
          "avg_ms": 234
        }
      ]
    }
  ]
}
```

### Provider Stats

**Endpoint**: `/v1/providers/stats`

```json
{
  "brave": {
    "total_requests": 500,
    "actual_requests": 450,
    "cached_requests": 50,
    "cost": 1.35
  }
}
```

---

## Admin Operations

### Reload Configuration

```bash
POST /v1/admin/reload-providers
X-Admin: <secret>
```

Reloads:
- `provider-catalog.yaml`
- `client-overrides.yaml`
- Provider adapters

### Fix Historical Costs

```bash
POST /v1/admin/usage/fix-costs?brave=true&tavily=true
X-Admin: <secret>
```

Sets `usd_estimate=0` for historical free-tier usage.

---

## Best Practices

1. **Set monthly caps** for production providers to avoid surprise bills
2. **Monitor circuit breaker state** to detect provider outages
3. **Use client overrides** for premium clients (higher limits)
4. **Track cache hit rate** to maximize cost savings
5. **Review usage logs** regularly for anomalies

---

## Next Steps

- See [05_API_DESIGN.md](./05_API_DESIGN.md) for API details
