# v2 client library

`search-gateway-client` (`clients/python/`) is how consumer apps call the v2 API ([`07_V2_API.md`](07_V2_API.md)).
It exists so that each app stops re-implementing the same HTTP code: in the 2026-10-24 survey, eight apps carried their own retry, backoff, rate-limit or circuit-breaker code (100 to 750 lines each), and six carried their own provider fallback chains, which v2 now runs server-side.

## Responsibilities

- **App settings live in the app.**
  - `purpose` (intent routing and compact mode), `max_age_s` (how old a cached page the app accepts) and per-endpoint `defaults` are constructor arguments in the app's own code.
  - They are sent on every request; the gateway keeps no per-app freshness setting, and its `client-overrides.yaml` purposes are only fallbacks for requests that omit one.
  - A parameter passed on a call overrides the app's settings.
- **Authentication:** `X-Client-Id`, plus `X-Api-Key` and an HMAC-SHA256 `X-Signature` over the exact body bytes when configured.
  - The body is serialized once per call, so the signature stays valid on every retry.
- **Model billing:** `provider_api_key` (or `SEARCH_GATEWAY_PROVIDER_API_KEY`) is the app's own OpenRouter key, sent as `X-Provider-Api-Key` with every request, so every model call the gateway makes for the app, its jobs included, is billed to the app's account ([model billing](07_V2_API.md#model-billing)).
  - Each response's `cost.llm_billed_to` and `health()["client"]["model_billing"]` show the key's label; the key itself is left out of the client's `repr` and logs.
  - A job's status polls carry the key too, so a job paused by a gateway restart (`provider_key_unavailable`) resumes on the next poll.
- **Retries:** 429, 502, 503, 504 and connection failures are retried; nothing else is.
  - Backoff is exponential with equal jitter (1, 2, 4 seconds, capped at 30), up to `max_retries` (3).
  - `Retry-After` is honoured up to `max_retry_wait_s` (60 s); a longer wait, such as a provider quota that resets next month, raises `RateLimited` immediately with `retry_after` set.
  - `budget_exceeded` is never retried.
- **Idempotency:** one `Idempotency-Key` per logical call, reused across its retries, so a request that succeeded but whose response was lost is replayed by the gateway instead of being run and billed twice.
- **Concurrency:** at most `max_concurrency` (4) requests in flight per client instance.
- **URL lists of any length:** `extract` and `monitor` split lists over the gateway's 20-URL limit into concurrent requests and merge the answers in the caller's order; `request_ids` lists every request, and `summary` and `cost` are summed.
  - Lists over `job_threshold` (100; `0` turns it off) run as one gateway background job instead: submitted idempotently, waited on with long polls, read in order, deleted, and returned in the same shape with `job` added ([`11_V2_JOBS.md`](11_V2_JOBS.md#client-library)).
  - The gateway's workers then share fetching fairly between apps, and a dropped connection costs one status poll instead of the whole batch.
  - `job_timeout_s` (default: no limit) bounds the wait; past it, `JobTimeout` carries the job id and the job keeps running.
- **Typed responses:** responses are plain dicts described by `TypedDict`s (`search_gateway_client/types.py`), so a field the gateway adds never breaks a client.
  - `FieldsData` describes `data`, the answer to a request's `schema` ([`10_V2_FIELDS.md`](10_V2_FIELDS.md)); a split request sends the same schema with every part.

## Methods

| Method | Endpoint | App defaults applied |
|---|---|---|
| `search(query, **params)` | `POST /v2/search` | `purpose` |
| `extract(urls, **params)` | `POST /v2/extract` (split by 20), or a job above `job_threshold` URLs | `purpose`, `max_age_s` |
| `monitor(urls, **params)` | `POST /v2/monitor` (split by 20), or a job above `job_threshold` URLs | `max_age_s` |
| `discover(url, **params)` | `POST /v2/discover` | `max_age_s` |
| `resolve(urls)` | `POST /v2/resolve` | none |
| `streams()`, `delete_stream(name)` | `GET /v2/streams`, `DELETE /v2/streams/{name}` | none |
| `health()` | `GET /v2/health` | none |
| `submit_job(endpoint, urls=None, requests=None, label=None, **params)` | `POST /v2/jobs` | the endpoint's, under every item |
| `job(id, wait_s=0)`, `wait_job(id, timeout_s=None)` | `GET /v2/jobs/{id}` (long polls of up to 30 s) | none |
| `job_results(id)` | `GET /v2/jobs/{id}/results`, every page, as an iterator | none |
| `cancel_job(id)`, `delete_job(id)`, `jobs(status=None)` | `POST /v2/jobs/{id}/cancel`, `DELETE /v2/jobs/{id}`, `GET /v2/jobs` | none |
| `snapshots(url=None)`, `snapshot(id, format=, mode=)`, `snapshot_diff(id, against=None)`, `delete_snapshot(id)` | `/v2/snapshots` ([`12_V2_SNAPSHOTS.md`](12_V2_SNAPSHOTS.md)) | none |
| `request(method, path, payload)` | Any endpoint, with the same retry policy | none |

## Errors

| Exception | Raised for |
|---|---|
| `GatewayError` | Base class; carries `status`, `code`, `message`, `request_id`, `retry_after`, `body` |
| `TransportError` | No response after the last retry |
| `AuthError` | 401, 403 |
| `InvalidRequest` | Any other 4xx except 429 |
| `NotFound` | 404 |
| `UnanswerableQuery` | 422 `unanswerable_query`; `route` holds the router's verdict |
| `RateLimited` | 429 after the retry policy |
| `BudgetExceeded` | 429 `budget_exceeded`; `reset_at` from `X-Budget-Reset-At` |
| `ServerError` | 5xx after the retry policy, or a 2xx that is not JSON |
| `JobTimeout` | A job not finished within `job_timeout_s` or `wait_job`'s `timeout_s`; `job_id` picks it up again |

## Distribution

- The gateway serves each version of the library at `GET /v2/client/python/search_gateway_client-<version>.tar.gz`, an archive `pip` and `uv` install from the URL.
  - A version is always the same bytes, so a lock's SHA-256 holds and an app pinned to a version keeps installing it after the gateway moves on.
  - Apps depend on the versioned URL: `search-gateway-client @ http://<gateway>:7083/v2/client/python/search_gateway_client-0.6.3.tar.gz`.
    Upgrading is changing that version and re-locking.
  - A version the gateway does not have is a `404` (`client_version_not_found`) naming the current version and the released ones.
- `GET /v2/client/python/search_gateway_client.tar.gz` is the current version, for a quick `pip install`; `X-Client-Version` names it.
  It moves with deploys, so do not lock it: a lock taken on it fails its hash check after an upgrade, and a frozen environment stays on the old version without a word.
- **Releases:** each released version is committed as `clients/python/releases/search_gateway_client-<version>.tar.gz` and served from that file.
  - Archives are built deterministically (sorted files, fixed timestamps and owner, LF line endings, a gzip header without a time), so the same source gives the same bytes on Windows and on the server.
  - Releasing a version: bump `clients/python/search_gateway_client/_version.py`, run `python scripts/release_client.py`, and commit the archive with the change.
    The script never rewrites a released version; a test fails when the current version has no release archive or the source changed since it was released.
  - `V2_CLIENT_DIR` overrides the library's location; the Docker image copies `clients/python/`, releases included.
- `GET /v2/health` reports the current version and its versioned install URL under `client_library`.
- A checkout of this repository can be installed directly: `pip install <repo>/clients/python`.

## Observability

- Logger `search_gateway_client`: one `INFO` record per call (method, path, status, ms, attempts, gateway `request_id`), `WARNING` per retry and per final failure.
- Each record carries the same fields as `record.search_gateway`.
- Requests send `User-Agent: search-gateway-client/<version> (python)`.

## Verification

- `tests/test_v2_client.py` runs the sync and async clients against the real app with v2's upstreams faked: app defaults reaching the router, call overrides, 45 URLs split into three requests and merged in order, HMAC acceptance and rejection, `UnanswerableQuery`, the served archives (current and versioned), the release guard, and byte-identical builds from LF and CRLF checkouts.
- Scripted transports cover the retry policy: backoff timing, one idempotency key across retries, `Retry-After`, long waits raising, `BudgetExceeded` not retried, 4xx not retried, retries running out.
- `tests/test_v2_jobs.py` runs a seven-URL `extract` over a job threshold of five through the job path (order, summary, cleanup, the app's `max_age_s` reaching the job) and the direct job methods.
- `tests/test_v2_snapshots.py` archives two versions of a page through `extract` and reads, lists, diffs and deletes them through the snapshot methods.
- `tests/test_v2_billing.py` checks that `provider_api_key` reaches every model call of an `extract` and that the key stays out of the client's `repr`.

## Implementation map

| File | Responsibility |
|---|---|
| `clients/python/search_gateway_client/_core.py` | Configuration, request encoding and signing, retry decisions, error mapping, chunk merging |
| `clients/python/search_gateway_client/client.py` | `SearchGateway` (sync) |
| `clients/python/search_gateway_client/aclient.py` | `AsyncSearchGateway` |
| `clients/python/search_gateway_client/errors.py` | Exceptions |
| `clients/python/search_gateway_client/types.py` | Response `TypedDict`s |
| `backend/src/gateway/v2/routes.py` (`client_archive`) | Serving the library archive |
