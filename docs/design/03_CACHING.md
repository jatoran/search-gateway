# Caching

This document describes the caching strategy, implementation, and configuration.

---

## Overview

The Search Gateway uses **SQLite-backed caching** to:
- Reduce external API costs
- Improve response latency (< 10ms for cache hits)
- Avoid consuming provider quotas on repeated queries

This document covers the v1 response cache (`web_cache`).
The v2 endpoints use a separate URL-level page cache (`v2_page_cache`) with per-client reuse windows, described in [07_V2_API.md](./07_V2_API.md#page-cache).

---

## Cache Storage

### SQLite Schema

**Table**: `web_cache`

```sql
CREATE TABLE web_cache(
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    content_type TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    ttl_sec INTEGER NOT NULL,
    last_accessed_at INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    is_stale INTEGER NOT NULL DEFAULT 0
);
```

| Column | Purpose |
|--------|---------|
| `cache_key` | Hash of request (provider + operation + params) |
| `payload_json` | Serialized response |
| `content_type` | MIME type |
| `created_at` | Unix timestamp of cache write |
| `ttl_sec` | Time-to-live in seconds |
| `last_accessed_at` | Updated on every read (for LRU eviction) |
| `size_bytes` | Payload size for quota enforcement |
| `is_stale` | 1 if past TTL, 0 otherwise |

---

## Cache Key Generation

**Files**: `backend/src/gateway/util/cache_policy.py` (`search_cache_key`, `extract_cache_key`), hashed by `cache_key_for` in `backend/src/gateway/util/common.py` (SHA-256 of a prefix plus the sorted-key JSON identity).

A key identifies what was asked for, never how the caller wants the cache used.

| Identity field | Search | Extract | Why |
|---|---|---|---|
| `v` (`CACHE_KEY_VERSION`) | yes | yes | Bumped when the identity changes, so older entries can never match |
| `operation` (default `search:web` / `extract:web`) | yes | yes | `search:news` and `search:web` return different results |
| `provider` (lowercased, `auto` stays `auto`) | yes | yes | An `auto` answer may come from any provider, so it must not be served to an explicit-provider request |
| `providers`, `fallback` | yes | yes | They change who answers |
| `query`, `filters` | yes | - | Missing filters normalise to the defaults |
| `urls` (request order kept) | - | yes | Items are returned in request order |
| `options` minus `cache_mode` | yes | yes | Missing options normalise to the defaults; `cache_mode` only steers cache reads and writes |

Because `cache_mode` is excluded, a `bypass` request writes the same entry that `prefer-cache` and `stale-while-revalidate` readers look up.

Reddit endpoints build their own keys with `cache_key_for` and are outside these rules.

---

## Cache Modes

Clients can control cache behavior via `options.cache_mode`:

| Mode | Behavior |
|------|----------|
| `prefer-cache` (default) | Use cache if available and fresh |
| `bypass` | Skip cache read, always fetch fresh (still writes to cache) |
| `only-cache` | Return cached only, fail with 409 if miss |
| `stale-while-revalidate` | Return stale cache + refresh in background |

### Example Request

```json
{
  "query": "AI news",
  "provider": "brave",
  "options": {
    "cache_mode": "stale-while-revalidate",
    "max_results": 10
  }
}
```

---

## Cache Operations

### Read (cache_get)

```python
def cache_get(cache_key: str) -> Optional[Dict[str, Any]]:
    cur = db_conn.cursor()
    cur.execute(
        "SELECT payload_json, created_at, ttl_sec, is_stale FROM web_cache WHERE cache_key=?",
        (cache_key,)
    )
    row = cur.fetchone()
    if not row:
        return None
    
    payload_json, created_at, ttl_sec, is_stale = row
    now = int(time.time())
    
    # Mark as stale if TTL expired
    if created_at + ttl_sec < now:
        is_stale = 1
        cur.execute("UPDATE web_cache SET is_stale=1 WHERE cache_key=?", (cache_key,))
        db_conn.commit()
    
    # Update last_accessed_at for LRU
    cur.execute("UPDATE web_cache SET last_accessed_at=? WHERE cache_key=?", (now, cache_key))
    db_conn.commit()
    
    return {
        "payload": json.loads(payload_json),
        "stale": bool(is_stale)
    }
```

### Write (cache_put)

```python
def cache_put(cache_key: str, payload: Dict[str, Any], content_type: str, ttl_sec: int):
    now = int(time.time())
    data = json.dumps(payload)
    size = len(data.encode("utf-8"))
    
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO web_cache(cache_key, payload_json, content_type, created_at, ttl_sec, last_accessed_at, size_bytes, is_stale)
        VALUES(?,?,?,?,?,?,?,0)
        ON CONFLICT(cache_key) DO UPDATE SET
            payload_json=excluded.payload_json,
            created_at=excluded.created_at,
            ttl_sec=excluded.ttl_sec,
            last_accessed_at=excluded.last_accessed_at,
            size_bytes=excluded.size_bytes,
            is_stale=0
        """,
        (cache_key, data, content_type, now, ttl_sec, now, size)
    )
    db_conn.commit()
    
    # Enforce size cap
    _enforce_cache_size_cap()
```

---

## TTL Configuration

**Default TTLs** (in seconds), defined in `backend/src/gateway/util/cache_policy.py`:

| Endpoint | TTL | Environment override |
|-----------|-----|-----|
| `/v1/search` | 43200 (12 hours) | `CACHE_TTL_SEARCH_SECONDS` |
| `/v1/extract` | 172800 (48 hours) | `CACHE_TTL_EXTRACT_SECONDS` |
| `/v1/map`, `/v1/crawl` | Not cached | - |

A provider can set its own search TTL per operation with `cache_ttl_seconds` in `provider-catalog.yaml`; `search_cache_ttl(provider_cfg, operation)` uses it for the provider that answered.
`x` sets 300 s for `fetch:profile` and 900 s for `fetch:tweet`, because a timeline cached for 12 hours would hide new posts.

---

## What May Be Cached

Invariant: the cache only holds payloads that can be replayed, unchanged, as a complete and successful answer to every request with the same key.

- **Search**: a response is written unless every routed provider failed (`_all_providers_failed`); a real empty result set is cached.
- **Extract write gate** (`extract_cache_skip_reason`): the response is written only when every item has non-empty `content`, no `provider_meta.error`, a `content_type` other than `error`, and storage rights.
  Storage is refused by the serving provider's catalog `rights.storage: false` or an item's `rights.cache_ok: false`.
  One unreplayable item makes the whole response uncacheable; nothing partial or content-stripped is ever stored.
  The local fetchers (`headless`, `headless_playwright`) mark their items `cache_ok: false`, so their results are never cached.
- **Extract read gate** (`cached_extract_replay_problem`): an entry that violates the write gate, including records written before it existed, is treated as a miss, deleted, and logged as `extract_cache_entry_rejected`; `only-cache` then answers `409`.
- Every search and extract summary log line carries `cache_write`: `stored` or `skipped:<reason>`.

---

## Stale-While-Revalidate

**Flow**:
1. Client requests with `cache_mode: stale-while-revalidate`.
2. A stale (past TTL) entry exists and, for extract, passes the read gate.
3. The gateway returns the stale entry immediately with `stale: true` and `X-Cache: HIT`.
4. A background task re-runs the same request with `cache_mode: bypass`.
   Because `cache_mode` is not part of the key, that call's normal gated write refreshes the shared entry; there is no second write path.
   A failed refresh is logged (`search cache refresh failed` / `extract cache refresh failed`) and the stale entry stays in place.

---

## Cache Size Management

**Environment variable**:
```bash
CACHE_MAX_BYTES=1073741824  # 1 GB
```

**LRU Eviction**:
```python
def _enforce_cache_size_cap():
    max_bytes = int(os.getenv("CACHE_MAX_BYTES", "0"))
    if max_bytes <= 0:
        return  # No limit
    
    # Calculate total cache size
    cur = db_conn.cursor()
    cur.execute("SELECT COALESCE(SUM(size_bytes),0) FROM web_cache")
    total = int(cur.fetchone()[0])
    
    # Evict least-recently-used entries
    while total > max_bytes:
        cur.execute("SELECT cache_key, size_bytes FROM web_cache ORDER BY last_accessed_at ASC LIMIT 1")
        row = cur.fetchone()
        if not row:
            break
        
        key, size = row
        cur.execute("DELETE FROM web_cache WHERE cache_key=?", (key,))
        db_conn.commit()
        total -= size
```

---

## Cache Headers

**Response headers**:

| Header | Value | Meaning |
|--------|-------|---------|
| `X-Cache` | `HIT` | Response served from cache |
| `X-Cache` | `MISS` | Fresh provider call |

**Example**:
```bash
curl -H "X-Client-Id: test" http://localhost:7083/v1/search -d '{"query":"AI"}'

HTTP/1.1 200 OK
X-Cache: MISS
X-Request-Id: 123e4567-e89b-12d3-a456-426614174000
```

Second request:
```bash
HTTP/1.1 200 OK
X-Cache: HIT
```

---

## Usage Logging for Cache Hits

**Cache hits are logged** with zero cost:

```python
record_usage({
    "request_id": request_id,
    "client_id": client_id,
    "provider": "brave",
    "action": "search",
    "response_meta": {"items_count": 10, "cache_hit": True, "stale": False},
    "units_used": 0,        # No quota consumed
    "usd_estimate": 0.0,    # No cost
    "latency_ms": 0,        # Instant
    "http_status": 200
})
```

**Frontend display**:
- Providers tab shows: "10 actual / 2 cached"
- Usage table shows: "Cached" badge next to status

---

## Cache Invalidation

### Manual Eviction (Admin)

```bash
# Evict all stale entries
POST /v1/admin/cache/evict/stale
X-Admin: <secret>

# Evict all entries
POST /v1/admin/cache/evict/all
X-Admin: <secret>

# Evict by substring
POST /v1/admin/cache/evict/by-substring
Content-Type: application/json
{"substring": "brave:search:python"}

# Evict by regex
POST /v1/admin/cache/evict/by-regex
Content-Type: application/json
{"pattern": "search.*python"}
```

### Automatic Eviction

- **LRU eviction** when `CACHE_MAX_BYTES` exceeded
- **Stale entries** marked on access (can be bulk-deleted)

---

## Provider-Specific Caching

Two rights inputs control extract caching:

| Input | Set by | Effect |
|---|---|---|
| `rights.storage` on the provider entry in `provider-catalog.yaml` | Catalog | `false` makes every extract response from that provider uncacheable |
| `rights.cache_ok` on each `ExtractResult` | Adapter | `false` on any item makes the whole response uncacheable |

```yaml
providers:
  jina:
    rights: { ai_inference: true, storage: true }   # extract responses may be cached
```

Search responses are cached regardless of these rights fields today.

---

## Cache Metrics

**Prometheus metrics** (`/v1/metrics`):

```
# Cache hit rate
gateway_cache_hits_total{provider="brave", action="search"} 450
gateway_cache_misses_total{provider="brave", action="search"} 50
# Hit rate = 450 / (450 + 50) = 90%

# Stale serves
gateway_cache_stale_served_total{provider="brave", action="search"} 20
```

**Dashboard endpoint** (`/v1/metrics/cache`):

```json
{
  "total_entries": 1234,
  "total_size_bytes": 52428800,
  "size_cap_bytes": 1073741824,
  "hit_miss_by_provider": {
    "brave": {"hits": 450, "misses": 50, "hit_rate": 0.9}
  }
}
```

---

## Cache Bypass for Testing

**Debugging pattern**:
```python
# Force fresh request
response = requests.post("/v1/search", json={
    "query": "test",
    "options": {"cache_mode": "bypass"}
})
```

**Environment variable**:
```bash
# Disable caching globally (for development)
CACHE_ENABLED=false
```

---

## Performance Characteristics

| Scenario | Latency |
|----------|---------|
| Cache hit (warm) | < 10ms |
| Cache hit (cold disk) | 20-50ms |
| Cache miss (fast provider) | 200-500ms |
| Cache miss (slow provider) | 1-5s |
| Stale-while-revalidate | < 10ms (stale) + background refresh |

---

## Best Practices

1. **Use stale-while-revalidate** for dashboards (balance freshness & speed)
2. **Use bypass for debugging** to ensure fresh data
3. **Monitor cache hit rate** (target > 70% for cost savings)
4. **Set CACHE_MAX_BYTES** based on disk availability
5. **Evict stale entries periodically** (cron job or admin endpoint)

---

## Next Steps

- See [04_GOVERNANCE.md](./04_GOVERNANCE.md) for rate limiting integration
- See [05_API_DESIGN.md](./05_API_DESIGN.md) for cache_mode API details
