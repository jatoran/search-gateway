# search-gateway-client

Python client for the search gateway's v2 API.
It holds an app's own settings, retries what is worth retrying, signs requests, and makes retries safe to bill.
The contract it implements is [`docs/design/08_V2_CLIENT_LIBRARY.md`](../../docs/design/08_V2_CLIENT_LIBRARY.md); the API itself is [`docs/design/07_V2_API.md`](../../docs/design/07_V2_API.md).

## Install

From the running gateway (replace `localhost:7083` with its address), one version per URL, always the same bytes, so a lock holds:

```bash
pip install http://localhost:7083/v2/client/python/search_gateway_client-0.6.3.tar.gz
```

In a `pyproject.toml`: `"search-gateway-client @ http://localhost:7083/v2/client/python/search_gateway_client-0.6.3.tar.gz"`.
`/v2/client/python/search_gateway_client.tar.gz` is the current version, which moves with deploys; `GET /v2/health` names it under `client_library`.

From a checkout of the gateway repository:

```bash
pip install ./clients/python
```

The only dependency is `httpx`.

## Configure

```python
from search_gateway_client import SearchGateway

gw = SearchGateway(
    "my-app",                                 # or SEARCH_GATEWAY_CLIENT_ID
    base_url="http://localhost:7083",         # or SEARCH_GATEWAY_URL; this is the default
    purpose="Follows battery storage news: launches, partnerships, prices and research.",
    max_age_s=6 * 3600,                       # this app accepts pages fetched up to 6 hours ago
    defaults={"extract": {"paid_fallback": False}},
)
```

- `api_key` and `hmac_secret` (or `SEARCH_GATEWAY_API_KEY`, `SEARCH_GATEWAY_HMAC_SECRET`) are needed only for clients the gateway has credentials for.
- `purpose`, `max_age_s` and `defaults` are this app's settings; a parameter passed on a call overrides them.

## Use

```python
found = gw.search("grid battery projects announced this month", freshness_days=30)
for r in found["results"]:
    print(r["rank"], r["url"], r["title"])

pages = gw.extract([r["url"] for r in found["results"]])   # any number of URLs
for item in pages["items"]:
    if item["status"] == "ok":
        print(item["url"], item["words"], item["cache"])

changes = gw.monitor(["https://www.example.com/product/123"])
for item in changes["items"]:
    print(item["change"], item.get("changed_fields"))
```

New items on a site since the last run, without keeping a table of seen URLs:

```python
cursor = load_cursor()                      # None on the first run
found = gw.discover("https://news.example.com/", stream="example-news", since=cursor, only_new=True)
for item in found["items"]:
    handle(item["url"], item.get("title"), item.get("published_at"))
save_cursor(found["stream"]["cursor"])      # only after the items are handled
```

`stream`, `since` and `only_new` work the same on `search`.
`resolve(urls)` turns Google News links into publisher URLs.

The async client has the same methods:

```python
from search_gateway_client import AsyncSearchGateway

async with AsyncSearchGateway("my-app", purpose="...") as gw:
    body = await gw.search("query")
```

## Errors

| Exception | When |
|---|---|
| `UnanswerableQuery` | The router judged the query not self-contained; add the missing subject or pass `force=True` |
| `InvalidRequest`, `NotFound` | A 4xx about this request; retrying unchanged fails the same way |
| `AuthError` | 401 or 403 |
| `RateLimited` | A 429 that outlasted the retry policy; `retry_after` says when to try again |
| `BudgetExceeded` | The client's daily budget is spent; `reset_at` says when it resets |
| `ServerError`, `TransportError` | The gateway failed or could not be reached on every attempt |

Every exception carries `status`, `code`, `message` and the gateway's `request_id`.

## Logging

The logger is `search_gateway_client`.
Each call logs one `INFO` line with method, path, status, latency, attempts and the gateway's request id; retries and failures log at `WARNING`.
The same fields are attached to each record as `record.search_gateway` for structured handlers.
