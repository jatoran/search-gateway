# v2 background jobs

An app hands the gateway a batch too large to wait on (thousands of URLs to extract or monitor, or hundreds of searches or discoveries) and collects the results when they are ready.
It replaces what the 2026-10-24 survey found in consumer apps: client-side semaphores, chunking loops and long HTTP timeouts around big batches, which tie up the app for the whole run, fail as a whole when one connection drops, and compete with other apps without any fairness.
Endpoints, authentication, budgets and usage are those of [`07_V2_API.md`](07_V2_API.md).

## What a job is, and is not

- A job is **one request from an app, run later**: the app submits it, the gateway works through it, keeps the results for a day after it finishes, and then forgets it.
- **Nothing recurs.** There are no schedules or watches in the gateway; an app that wants the same work tomorrow submits it again from its own scheduler.
  If an app is retired, its work stops with it.
- A job runs the same code as the endpoints (`backend/src/gateway/v2/ops.py`), so its results are exactly what the endpoint would have returned, and it is billed, logged and limited the same way.

## Submitting: `POST /v2/jobs`

```json
{
  "kind": "extract",
  "urls": ["https://news.example.com/articles/...", "..."],
  "params": {"mode": "article", "max_age_s": 3600, "schema": {"type": "object", "properties": {"title": {"type": "string"}}}},
  "label": "nightly articles"
}
```

```json
{"kind": "search", "requests": [{"query": "Keller ISD bond election"}, {"query": "Plain Local Schools bond"}],
 "params": {"kind": "news", "max_results": 10}}
```

- **`kind`:** `extract` or `monitor` take `urls` (with `params`, the endpoint's options for every URL); `search` or `discover` take `requests`, one endpoint request body each, with `params` as defaults under every request.
- **Validation at submission:** the options are checked against the endpoint's own request model, so a bad schema or an invalid request is a `422` (with the failing request's `index`) instead of a job that fails item by item.
- **Limits:**
  - `V2_JOBS_MAX_ITEMS` (5,000) URLs or requests per job (`422 too_many_items`).
  - `V2_JOBS_MAX_ACTIVE` (10) unfinished jobs per client (`429 too_many_jobs`).
  - Submissions are refused while stored results exceed `V2_JOBS_MAX_BYTES` (512 MB; `503 jobs_storage_full`, `Retry-After: 600`).
  - A client whose budget is spent gets `429 budget_exceeded`, as on every endpoint.
- **Idempotent:** an `Idempotency-Key` makes a retried submission return the same job.
- The answer is `202` with the job.

## Reading: status, results, cancel, delete

| Endpoint | Returns |
|---|---|
| `GET /v2/jobs/{id}?wait_s=30` | The job; `wait_s` (up to 60) holds the request until the job finishes or the time is up |
| `GET /v2/jobs/{id}/results?offset=0&limit=100` | Items in input order, finished or not, up to 500 per page, with `next_offset` (`null` at the end) |
| `POST /v2/jobs/{id}/cancel` | Stops starting new work; pending items are `skipped`, finished items keep their results |
| `DELETE /v2/jobs/{id}` | Cancels the job if it is running and deletes it with its results |
| `GET /v2/jobs?status=running` | The caller's jobs, newest first |

A job belongs to the client that submitted it; any other client gets `404`.

### Job

```json
{
  "id": "job_8f3c...", "kind": "extract", "label": "nightly articles", "status": "running",
  "total": 30, "done": 15, "failed": 0, "skipped": 0, "pending": 15, "running": 5,
  "summary": {"ok": 15, "cache_hits": 0, "revalidated": 0},
  "cost": {"usd": 0.00006}, "batches": 3, "params": {"mode": "article"},
  "created_at": 1792863001, "started_at": 1792863001, "finished_at": null, "deadline_at": 1792949401, "expires_at": null,
  "model_billing": "caller:3f9a0c41d2"
}
```

- `status`: `queued`, `running`, `paused` (`error: budget_exceeded`, with `resume_at` saying when it continues, or `provider_key_unavailable` after a restart), then `done`, `cancelled` or `failed` (`error: deadline_exceeded`).
- `model_billing`: the label of the provider key the job's model calls are billed to, or `gateway`.
- `done` means every item was processed; an item can still have failed, and `failed` counts those.
- `summary` adds up the endpoint summaries of the job's batches (extract and monitor), or counts `ok`, `failed`, `results` and `items` (search and discover).
- Times are unix seconds; `expires_at` is when the finished job is deleted.

### Items

```json
{"index": 0, "input": "https://news.example.com/articles/...", "status": "done", "attempts": 1, "http_status": 200,
 "result": {"url": "...", "status": "ok", "tier": "static", "content": "..."}}
```

- `result` is the endpoint's item (extract and monitor) or its whole response body (search and discover).
- Item `status`: `pending`, `running`, `done`, `failed` (with `error`, for example `unanswerable_query`), `skipped` (cancelled or past the deadline).

## How jobs run

- **Batches:** extract and monitor run `V2_JOBS_BATCH_URLS` (5) URLs per batch through the pipeline (four at a time inside a batch, as on the endpoint); search and discover run one request per batch.
- **Workers:** `V2_JOBS_WORKERS` (4) batches at once across all clients, beside the endpoints' own traffic.
  - The next batch goes to the client with the fewest batches running (ties: the one served longest ago), then to that client's oldest job.
  - One client runs at most `V2_JOBS_PER_CLIENT_WORKERS` batches (default: one fewer than the workers), so another app's new job starts at once instead of waiting for a batch to finish.
- **Accounting:** each batch is a usage row (`v2:extract`, `v2:search` ...) under request id `<job id>:<batch>` with `job_id` in its metadata, and the submission is a `v2:jobs` row.
  Quotas, provider limits, budgets, metrics and logs see a job as the calls it replaces.
- **Budgets:** before each batch the client's budget is checked; a spent budget pauses the client's jobs until it resets, then they continue.
- **Retries:** a search that every provider failed (`502`) or rate-limited (`429`, honouring its `Retry-After`) and a discover whose page could not be fetched (`502`) are retried after 1 and then 2 minutes, up to `V2_JOBS_ITEM_ATTEMPTS` (3) attempts.
  An unanswerable query, invalid providers or a page that is not a listing are final.
  A batch that raises is retried the same way, then its items fail with `internal_error`.
- **Restarts:** jobs live in the database, not in memory.
  At startup, items that were running go back to pending, except those already on their last attempt, which fail as `interrupted`; the page cache makes redoing an interrupted batch cheap.
- **Deadline:** a job not finished `V2_JOBS_MAX_RUNTIME_S` (24 hours) after submission fails with `deadline_exceeded`, its remaining items `skipped`.
- **Retention:** a finished job and its results are deleted `V2_JOBS_RETENTION_S` (24 hours) after it finishes.

### The caller's provider key

A job submitted with `X-Provider-Api-Key` bills every model call of its batches to that key ([model billing](07_V2_API.md#model-billing)).
- The key is held in the gateway process's memory until the job ends; the database keeps only its label, shown as the job's `model_billing`.
- After a restart the key is gone, so the job pauses with error `provider_key_unavailable` (until its deadline) rather than bill the gateway's own key.
- Any jobs request from the same client carrying the same key (`GET /v2/jobs`, `GET /v2/jobs/{id}`, its results, or an idempotent resubmission) gives the key back to the client's jobs submitted with it, and a job paused for want of it resumes.
  The client library sends the key with every poll, so its job path resumes on its own.

## Storage

- A SQLite file of its own, `v2_jobs.db` beside the gateway database (`/data/v2_jobs.db` in production, in the `gateway_data` volume), or `V2_JOBS_DB_PATH`.
  Large, short-lived results stay out of the main database, and deleting them returns space through incremental vacuum.
- WAL mode; every state change is one transaction, and claiming a batch is atomic (`BEGIN IMMEDIATE`), so a second process would never run the same item.
- Results are stored compressed (zlib JSON).

| Table | Holds |
|---|---|
| `v2_jobs` | Job, client, project, kind, label, status, options, cost, summed summary, batch count, result bytes, error, resume, creation, start, finish, deadline and expiry times, and the label (never the value) of the caller's provider key |
| `v2_job_items` | Per item: input, status, attempts, earliest next attempt, HTTP status, compressed result, error |

## Client library

- `extract` and `monitor` with more than `job_threshold` URLs (100; `0` turns it off) submit a job, wait for it, read the results in order, delete the job, and return the same response shape as a direct call, plus `job`.
  URLs the job did not process (cancelled, past its deadline) come back as error items rather than disappearing.
- `job_timeout_s` bounds the wait; past it `JobTimeout` carries the job id, and the job keeps running in the gateway.
- Direct use: `submit_job(endpoint, urls=None, requests=None, label=None, **params)`, `job(id, wait_s=)`, `wait_job(id)`, `job_results(id)` (an iterator over all pages), `cancel_job(id)`, `delete_job(id)`, `jobs()`; the same in `AsyncSearchGateway`.

## Observability

- Logs (`component: v2_jobs`): submission, each batch (job, request id, items, outcomes, ms, usd), each finished job (status, counts, batches, usd, seconds), pauses, restarts, maintenance.
- The batches' own `v2_extract`, `v2_search` ... records carry `job_id`.
- Metrics: `gateway_v2_jobs_total{kind,status}` (finished jobs), `gateway_v2_job_items_pending` (items waiting or running, refreshed every minute).
- `GET /v2/health` reports `jobs`: jobs by status, pending items, stored bytes, whether the runner is up, workers, running batches and the limits.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `V2_JOBS_WORKERS` | 4 | Batches running at once across all clients |
| `V2_JOBS_PER_CLIENT_WORKERS` | 0 (workers - 1) | Batches one client may run at once |
| `V2_JOBS_BATCH_URLS` | 5 | URLs per extract or monitor batch |
| `V2_JOBS_MAX_ITEMS` | 5000 | URLs or requests per job |
| `V2_JOBS_MAX_ACTIVE` | 10 | Unfinished jobs per client |
| `V2_JOBS_MAX_RUNTIME_S` | 86400 | Deadline after submission |
| `V2_JOBS_RETENTION_S` | 86400 | How long a finished job is kept |
| `V2_JOBS_MAX_BYTES` | 536870912 | Stored results above which submissions are refused |
| `V2_JOBS_ITEM_ATTEMPTS` | 3 | Attempts per item for retryable failures |
| `V2_JOBS_DB_PATH` | beside the gateway database | The jobs database file |

## Verification (2026-10-24)

- Live through the in-process app: 30 articles of a news site found by `/v2/discover` ran as one job in six batches in 20 seconds; a second app's two-page job submitted a second later finished in 2.9 seconds while the first was still running.
- Before the per-client cap, the same first job held all three workers and the second app's job waited 10 seconds for a batch to finish; the cap and the smaller batches came from that run.

## Implementation map

| File | Responsibility |
|---|---|
| `backend/src/gateway/v2/jobs.py` | The jobs database, claiming, completion, cancel and delete, restart recovery, deadlines and expiry, the worker pool and its fair-share choice |
| `backend/src/gateway/v2/ops.py` | The operations behind the endpoints, and the batch executor that runs them for jobs |
| `backend/src/gateway/v2/routes.py` | `/v2/jobs` endpoints; the runner starts and stops with the app |
| `backend/src/gateway/v2/models.py` | `V2JobRequest` |
| `clients/python/search_gateway_client/` | Job methods and the automatic job path for long URL lists |
| `tests/test_v2_jobs.py` | Batches and paging, monitor jobs, idempotent submission, retries, validation, cancel and delete, limits, restart, deadline and expiry, fair share, budget pauses, batch failures, the library path |
