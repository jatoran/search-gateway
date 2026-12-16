# v2 snapshots

An app asks the gateway to keep the pages it reads, and gets back an id for each version it can cite, read again, or compare with an earlier one.
It replaces the raw page archives six consumer apps kept for themselves in the 2026-10-24 survey: HTML dumps in their own databases or folders, kept forever or never cleaned, each app storing the same pages again.
Endpoints, authentication and budgets are those of [`07_V2_API.md`](07_V2_API.md).

## What a snapshot is

- **One version of one page, as the gateway fetched it,** kept for one client: the HTML, a PDF's text, a document's Markdown, or a feed, exactly what the page cache holds, so it can be rendered again later in any mode.
- **Taken only on change.** A page whose visible text matches the client's current snapshot of that URL reuses it (`new: false`) and extends its life; a change makes a new snapshot linked to the one before it (`previous_id`).
  Markup churn (script nonces, ad slots) is not a change, by the same content hash as the page cache.
- **Memory of calls, not a crawler.** Snapshots are taken only when the app asks for a page with `archive: true`; nothing is fetched to keep them current.
  Each lives `archive_days` past the last request that found its content, then expires.

## Taking snapshots

`archive: true` (and optionally `archive_days`, 1 to 3,650, default `V2_SNAPSHOT_DEFAULT_DAYS`, 90) on `/v2/extract` or `/v2/monitor`, or in a background job's `params`.
Each `ok` item then carries `snapshot`:

```json
{"id": "snap_2e583ec7b77a459296672bfc", "taken_at": 1792865341, "new": true, "previous_id": "snap_...", "expires_at": 1800641341}
```

- A cache hit or a 304 revalidation archives too: the copy is the one the item was built from, and `fetched_at` on the snapshot says when it came from the origin.
- A longer `archive_days` extends a snapshot's life; a shorter one never shortens it.
- **Not archived** (`snapshot: {"skipped": ...}` and the warning `not_archived:<reason>`; the extraction itself is unaffected):

| Reason | When |
|---|---|
| `provider_copy` | The page came from Keenable's index or live fetch, whose storage terms are unpublished (the page cache does not keep them either) |
| `empty` | Nothing to keep |
| `too_large` | The stored body is over `V2_SNAPSHOT_MAX_BODY_BYTES` (10 MB) |
| `archive_full` | Stored bodies would exceed `V2_SNAPSHOTS_MAX_BYTES` (1 GiB) |
| `disk_low` | The disk holding the archive has less than `V2_SNAPSHOTS_MIN_FREE_BYTES` (2 GiB) free |
| `archive_error` | Writing failed (logged) |

- A full archive refuses new versions rather than evicting old ones, because an app may be citing any of them; unchanged pages keep being extended.

## Reading snapshots

| Endpoint | Returns |
|---|---|
| `GET /v2/snapshots?url=...&limit=50` | The caller's snapshots, newest first; with `url`, that page's history |
| `GET /v2/snapshots/{id}?format=markdown&mode=full` | The snapshot's metadata and its content: `markdown` or `text` rendered from the stored copy (`mode` `full` or `article` for HTML), or `raw`, the stored body |
| `GET /v2/snapshots/{id}/diff?against=...&mode=full` | A unified diff of the text of `against` (default: the page's previous snapshot) and this one, with added and removed line counts; `404 no_previous_snapshot` for a page's first snapshot |
| `DELETE /v2/snapshots/{id}` | Deletes it; later snapshots keep it as `previous_id`, recording that the version existed |

A snapshot belongs to the client that took it; any other client gets `404`, as does an expired snapshot.

```json
{"snapshot": {"id": "snap_...", "url": "https://news.example.com/", "final_url": "https://news.example.com/", "kind": "html",
              "content_type": "text/html", "http_status": 200, "tier": "static", "title": "Example News",
              "content_hash": "...", "previous_id": "snap_...", "fetched_at": 1792865341, "fetched_at_iso": "2026-10-24T18:09:01Z",
              "taken_at": 1792865341, "last_seen_at": 1792865342, "expires_at": 1800641341,
              "format": "markdown", "mode": "full", "words": 1731, "content": "..."}}
```

- Rendering uses the same code as extraction, so a snapshot read today reads like the extract response of the day it was taken (in `full` or `article` mode; `auto` and `compact` need the model and are not offered).
- Diffs are line diffs of the `text` rendering, cut at 2,000 lines (`truncated`).
- With structured fields ([`10_V2_FIELDS.md`](10_V2_FIELDS.md)), a value's quote and the snapshot id together say what the page said and when.

## Storage

- A SQLite file of its own, `v2_snapshots.db` beside the gateway database (`/data/v2_snapshots.db` in production, in the `gateway_data` volume), or `V2_SNAPSHOTS_DB_PATH`; WAL mode with incremental vacuum.
- **Bodies are stored once per distinct content** (SHA-256 of the stored text), zlib-compressed, and shared by every snapshot that holds them, across clients.
  Live, five real pages (an HTML home page, an article, a 31-page PDF's text, a product page, a 19,000-word spreadsheet) took 1.37 MB raw and 242 KB stored, 5.6 to 1.
- Hourly, expired snapshots are deleted, then bodies no snapshot holds, then the freed pages are returned to the file system.
- `GET /v2/health` reports `snapshots`: counts, raw and stored bytes, and the limits.

| Table | Holds |
|---|---|
| `v2_snapshots` | Id, client, URL and its cache key, final URL, content hash, body hash, previous snapshot, kind, content type, HTTP status, tier, title, published date, fetch, first and last seen, and expiry times |
| `v2_snapshot_bodies` | Body hash, compressed body, raw and stored sizes |

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `V2_SNAPSHOT_DEFAULT_DAYS` | 90 | Life of a snapshot after the last request that saw it, when the request gives no `archive_days` |
| `V2_SNAPSHOTS_MAX_BYTES` | 1073741824 | Stored bodies above which new versions are refused |
| `V2_SNAPSHOTS_MIN_FREE_BYTES` | 2147483648 | Free disk below which new versions are refused |
| `V2_SNAPSHOT_MAX_BODY_BYTES` | 10485760 | Largest body archived |
| `V2_SNAPSHOTS_DB_PATH` | beside the gateway database | The snapshots database file |

## Observability

- Logs (`component: v2_snapshots`): each new snapshot (client, id, URL, kind, raw and stored bytes, previous id), refusals with their reason, hourly maintenance.
- The maintenance runs on the background-job runner's loop ([`11_V2_JOBS.md`](11_V2_JOBS.md)).

## Client library

`extract(urls, archive=True, archive_days=...)` and `monitor(...)` pass the options through; `snapshots(url=None)`, `snapshot(id, format=, mode=)`, `snapshot_diff(id, against=None)`, `delete_snapshot(id)`; types `SnapshotRef`, `SnapshotMeta`, `Snapshot`.

## Implementation map

| File | Responsibility |
|---|---|
| `backend/src/gateway/v2/snapshots.py` | The snapshots database, taking or extending a snapshot, shared bodies, reads, history, diffs, deletion, expiry and limits |
| `backend/src/gateway/v2/extract.py` | `_archive`: per item, after shaping |
| `backend/src/gateway/v2/ops.py` | `snapshot_content`: rendering a stored copy |
| `backend/src/gateway/v2/routes.py` | `/v2/snapshots` endpoints; maintenance on the job runner's loop |
| `backend/src/gateway/v2/sidedb.py` | The side databases' connection, transactions and vacuum (shared with jobs) |
| `tests/test_v2_snapshots.py` | Versions on change, extension, rendering, history and diffs, isolation and shared bodies, expiry, provider copies, size and disk limits, monitoring, documents, the client library |
