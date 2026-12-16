# Search Gateway — API Reference

Complete API documentation for Search Gateway with all endpoints, parameters, and examples.

## Base URL

- **Gateway**: `http://localhost:7083`, or the address of the host it runs on
- **Via the dashboard's proxy**: `http://localhost:4000/gateway`

## Authentication

All core endpoints require `X-Client-Id` header.

```bash
curl -H "X-Client-Id: my-client" http://127.0.0.1:7083/v1/search ...
```

Optional headers:
- `X-Api-Key` — Required for a client listed in `API_KEYS` or `API_KEYS_SHA256`
- `X-Signature` — HMAC-SHA256 signature of the body, required for a client listed in `HMAC_SECRETS`
- `Idempotency-Key` — UUID for deduplicating retries

A client id that none of these variables lists is accepted without a key, so keep the gateway on a network you trust.

---

## Routing requests through a VPN

Any request can egress through an outbound proxy — typically a VPN tunnel
(Mullvad, via the bundled `gluetun` container) — instead of the gateway's normal
connection. This is **selective and on-demand**: most traffic goes out directly,
and you choose which requests (or which providers) tunnel.

Routing is active only when the server has `GATEWAY_PROXY_URL` set (it points at
the proxy, e.g. `http://gluetun:8888`). When it is unset, the proxy is disabled
everywhere and the controls below are no-ops — so this is safe to leave off in
environments without a tunnel.

**Three levels of control** — precedence: per-request > provider default > off.

1. **Per request, any provider** — set `use_proxy` in `options`:
   ```json
   {
     "provider": "brave",
     "query": "site:example.com pricing",
     "options": { "use_proxy": true }
   }
   ```
   `true` forces the VPN, `false` forces a direct connection, omitted falls back
   to the provider default. Available on both `/v1/search` and `/v1/extract`.

2. **Per provider, by default** — set `GATEWAY_PROXY_PROVIDERS` on the server
   (comma-separated) so those providers tunnel without a per-request flag:
   ```
   GATEWAY_PROXY_PROVIDERS=duckduckgo,headless_playwright
   ```
   A per-request `use_proxy: false` still overrides this for a single call.

3. **Globally off** — leave `GATEWAY_PROXY_URL` unset.

> **Fail-closed:** if the VPN tunnel drops, proxied requests fail instead of
> leaving over the gateway's own address. Providers not routed through the proxy
> are unaffected.

> **X note:** the `x` provider ignores `use_proxy`. It goes out directly unless
> the server sets `X_WEB_EGRESS` to use the VPN (for example `vpn,direct`).

---

## v2 endpoints

v2 runs beside v1 with the same authentication, provider limits, budgets and usage log; v1 is unchanged.
Use v2 for web, news and academic search, page and document extraction, change monitoring, listing discovery and Google News links.
Stay on v1 for Reddit, Twitter/X (`x`), and the specialized providers in the [Operations Reference](#operations-reference) (YouTube, TMDB, OMDB, IGDB, Google Books, MusicBrainz, PodcastIndex, GitHub, Wikipedia and the rest): v2 has no equivalent for them.
Full contract, routing rules, tiers and configuration: [`docs/design/07_V2_API.md`](design/07_V2_API.md).

| Endpoint | Use it for |
|---|---|
| `POST /v2/search` | Web, news and academic search: Keenable first, intent routing, capped Brave fallback, no Google CSE; `merge: true` fuses several engines |
| `POST /v2/extract` | Page and document content for 1 to 20 URLs, with a URL-level cache; `schema` for structured fields with verified quotes |
| `POST /v2/monitor` | Change detection per URL: `new`, `changed`, `unchanged`; `state` `gone` for removed pages; `schema` to watch chosen fields |
| `POST /v2/discover` | The items a listing page, feed or sitemap lists, or a site's URLs |
| `POST /v2/resolve` | Google News links to publisher URLs; other links to where their redirects lead |
| `GET /v2/streams`, `DELETE /v2/streams/{name}` | The caller's seen streams |
| `POST /v2/jobs` | Background jobs for large batches: status, paged results, cancel, delete |
| `GET /v2/snapshots` | Page history kept with `archive: true`: read, list and diff versions |
| `GET /v2/health` | Component status, provider chains and merge sets, cache size, Google News budget, fields version, client library version, and this client's v2 settings |

### Client library

From Python, use the client library rather than raw HTTP; it carries the app's settings, retries, signing, idempotency and the splitting of long URL lists ([`docs/design/08_V2_CLIENT_LIBRARY.md`](design/08_V2_CLIENT_LIBRARY.md)):

```bash
pip install http://localhost:7083/v2/client/python/search_gateway_client-0.6.3.tar.gz
```

Depend on a versioned URL like this one: a version is always the same bytes, so locks hold.
`/v2/client/python/search_gateway_client.tar.gz` is the current version and moves with deploys; `GET /v2/health` names the current version under `client_library`.

```python
from search_gateway_client import SearchGateway
gw = SearchGateway("my-app", base_url="http://localhost:7083", purpose="What this app searches for.", max_age_s=3600)
results = gw.search("grid battery projects announced in 2026")["results"]
pages = gw.extract([r["url"] for r in results])["items"]
```

- `purpose`, `max_age_s` and `defaults` (per-endpoint parameters) are the app's settings, sent on every request; a parameter passed on a call overrides them.
- `extract` and `monitor` take any number of URLs: lists over 20 are split into concurrent requests, and lists over 100 run as one background job, returned in the same shape.
- 429, 502, 503, 504 and connection failures are retried with backoff under one `Idempotency-Key`; nothing else is.
- Failures raise `UnanswerableQuery`, `RateLimited`, `BudgetExceeded`, `InvalidRequest`, `NotFound`, `AuthError`, `ServerError` or `TransportError`, each carrying `status`, `code`, `message` and the gateway's `request_id`.
- `provider_api_key` (or `SEARCH_GATEWAY_PROVIDER_API_KEY`) bills every model call the gateway makes for the app to the app's own OpenRouter key.
- `AsyncSearchGateway` has the same methods.

### Shared behavior

- **Errors:** a failed request is `{"success": false, "request_id": ..., "api_version": "v2", "error": {"code": ..., "message": ...}}`; `X-Request-Id` names the request in the gateway's logs.
- **Budgets:** a client over its daily USD budget gets `429 budget_exceeded`.
- **Idempotency:** `Idempotency-Key` replays the stored response for the same client, key, method, path and body (`idempotent_replay: true`).
- **Model billing:** `X-Provider-Api-Key` (the caller's OpenRouter key) bills every model call the request causes to that key; `cost.llm_billed_to` and `client.model_billing` in `GET /v2/health` show its label, never the key ([model billing](design/07_V2_API.md#model-billing)).
- **Cost:** every response carries `cost` (`usd`, `provider_usd`, `llm_usd`, `llm_calls`).

### POST /v2/search

```json
{
  "query": "site:halifaxhealth.org nurses OR Vocera",
  "kind": "auto",
  "max_results": 10,
  "freshness_days": 30,
  "include_domains": null,
  "merge": false,
  "force": false
}
```

- `kind`: `auto` routes by intent using the request's `purpose` (or the client's configured fallback purpose); `web`, `news` or `academic` force a source family.
- **Chains** (the first engine with results answers): web `keenable`, `brave`, `tavily`, `duckduckgo`, `jina`; news `keenable`, `gnews`, `newsapi`, `brave`, `duckduckgo`; academic `openalex`, `semantic_scholar`, `arxiv`, `keenable`.
  `providers` sets the chain explicitly; Google CSE is never used.
- **`merge: true`** asks several engines at once (Keenable and DuckDuckGo for web and news; OpenAlex, Semantic Scholar and arXiv for academic; or exactly `providers`) and fuses their rankings.
  `max_results` applies per engine, so the answer is the union of each engine's top results.
  Use it for recall-first searches such as saved searches and monitoring; each result carries `found_by`, and the response `provider: "merge"` and `merged`.
- **Filters** (`include_domains`, `exclude_domains`, `freshness_days`) are enforced on every engine's results; Keenable searches several domains one site at a time (at most 8).
- **Lexical misses:** a site-scoped search whose Keenable results never mention the query's distinctive terms (a solicitation number, a quoted phrase) asks Brave, then DuckDuckGo (`fallback: "lexical_miss"`).
  When neither repairs it, the warning `lexical_miss_unrepaired:...` says so, and each result's `term_match` says whether it mentions the terms.
- **Addresses:** a result only Keenable returned drops `www.` and the trailing slash; compare addresses without scheme, `www.` and trailing slash when matching results to stored pages.
- `page_dates: true` dates undated results from their pages (static fetch only) and applies `freshness_days` to those dates.
- `stream`, `since` and `only_new` mark each result new or seen in a named stream, as on [`/v2/discover`](#post-v2discover).
- A query that depends on missing context ("What is the scope of the Phase 1 expansion?") returns `422` with `error.code: "unanswerable_query"`; add the subject or send `force: true`.
- The response has `results[]` (`url`, `title`, `snippet`, `published_at`, `source`, `site`, `rank`), `route`, `provider`, `fallback`, `routing[]`, `warnings` and `cost`.
- **Errors:** `400 invalid_providers`, `429 providers_rate_limited` (every engine refused on quota or rate; `Retry-After` when known), `502 all_providers_failed`.
  An empty `results` with `200` is a real empty answer.

### POST /v2/extract

```json
{
  "urls": ["https://example.org/article"],
  "mode": "auto",
  "format": "markdown",
  "max_age_s": null,
  "render": "auto",
  "paid_fallback": null
}
```

- `mode`: `auto` (main content, or the full page when main-content extraction kept too little), `article`, `full`, or `compact` (model-cleaned, opt-in, slower).
  - `article` keeps the story's own text: prose the main-content extractor dropped from the article's container is put back, and a story held only in the page's schema.org `articleBody` is used.
  - In `article` mode a Keenable or paid reader's Markdown copy is cut to its article (`content_mode: "article"`), without the page's other stories, related links and boilerplate.
    A copy with no article about its title comes back whole with the warning `mode_not_applicable_to_provider_markdown`, as provider copies do in the other modes (`content_mode: "provider"`).
- **Tiers,** each tried only when the earlier ones failed: the page cache, a static fetch (`curl_cffi`), Keenable's copy within `max_age_s` (its indexed copy when younger, else a live read), Keenable's live fetch, the browser, then the paid readers Tavily and Jina.
  - A Keenable copy within `max_age_s` (rounded up to whole hours) carries `cache.age_max_s`; one without it is Keenable's indexed copy of any age, served when the bounded read failed.
    `cache.age_s` is `0` for a copy Keenable read live and `null` when its age is unknown.
  - `paid_fallback: false` (default: the client's `allow_paid_fallback`, true) keeps the paid readers out.
  - `render`: `auto` uses the browser only for JavaScript-only or blocked pages; `always` renders first and is never answered with a cached copy the browser did not make; `never` skips the browser.
  - Bot checks (Cloudflare, Imperva, Akamai, DataDome, PerimeterX, AWS WAF) are recognized as `blocked`; the gateway does not try to get past them.
- `max_age_s`: the oldest cached page this call accepts (default 300 s); set it to match how often the app runs.
  `0` always asks the origin; when the stored copy has an `ETag` or `Last-Modified` the request is conditional, and a 304 serves the stored copy (`cache.revalidated: true`).
- Each item has `status` (`ok`, `blocked`, `not_found`, `error`), `http_status`, `tier` (which fetcher answered), `cache`, `content`, `content_mode`, `words`, `title`, `published_at`, `modified_at`, `dates` (each date's source and `high`/`medium`/`low` confidence), `structured` (schema.org product, article or event fields and visible SKU/stock labels), `quality`, `attempts` and `warnings`.
  - **`not_found` is final:** HTTP 404 or 410, a page the gate judges not found, or a deep link redirected to its site's home page (warning `redirected_to_home`); a 5xx is never `not_found`.
  - **`error.code`** on a failed item: `blocked`, `fetch_failed`, `host_unresolvable`, `tls_certificate_invalid`, `host_unreachable` (the host takes no connection from the gateway), `empty_page` (no tier read a word or a title), `url_not_allowed`, `ssrf_blocked`, `robots_disallowed`, `unsupported_content`, `document_unreadable`, `deadline_exceeded`, `internal_error`.
  - **Deadline:** each URL has 90 s; when it runs out, the item is the best answer the finished tiers gave, with the warning `deadline_exceeded`.
    Keep a client timeout above 90 s.
  - `javascript_only_page` flags static text from a page no tier could render.
- The response is `200` whenever the request is valid; each item carries its own outcome, and `summary` counts items per status and cache hits.
- Excel (`.xlsx`, `.xls`), CSV and Word (`.docx`) URLs come back as Markdown tables and text (`content_mode: "document"`); PDFs as text with OCR for scanned pages; Google Drive, Docs and Dropbox sharing links as the files they share; feeds and sitemaps as served (`content_mode: "xml"`).
- HTML items list the documents the page links to under `attachments`; `follow_attachments: 3` (with an optional `attachment_match` regex) extracts them in the same call.
- `archive: true` keeps a snapshot of each `ok` page whose content changed ([Snapshots](#snapshots)).
- `schema` (a JSON Schema object of at most 60 fields and three levels, with optional `instructions` up to 2,000 characters) answers those fields from each page under `data.values`; every value has a quote checked against the page in `data.evidence`, and fields the page does not state are `null` ([`docs/design/10_V2_FIELDS.md`](design/10_V2_FIELDS.md)).
  Answers are cached with the page, so repeating the call on an unchanged page costs nothing.
  - **Ask for values as the page writes them** ("Amex", "90 days") and normalize them in the app; a rewritten value is not on the page and is dropped.
    An `enum` is the exception, and an enum that offers a fallback choice (`unknown`, `other`, `none` ...) without allowing null is always answered.
  - **List items:** each value outside the item's quote must sit beside it (same table row, a heading over it, within 120 words, or after the item's own name), or it comes back `null`.
    Each element of a list of text must be on the page on its own.
  - **Check `data.partial`** (with `failed_chunks` or `truncated_chunks`): part of a long page went unanswered, so a missing entry may still be on the page.
    Never treat an entry absent from a partial answer as removed.
  - **`data.rejected`** lists every dropped value with its reason (`quote_not_on_page`, `value_not_on_page`, `value_not_near_quote`, `item_not_supported` ...).
    List-field entries carry the item's `quote` and `values_path`.
  - **Citations:** each verified quote's `passage` and `offsets` are the content's own text it was found in (`content[start:end] == passage`); cite `passage` when the citation must be page text.
    `field_evidence: true` gives each list item field, and each kept element of a list of text, its own evidence (`bonds[0].amount`, `claims[0]`).
  - **`data.fields_version`** (also in `GET /v2/health`) names the gateway's extraction rules; a value that changes when the version changes may be a corrected reading of an unchanged page.
  - `schema_model` picks another model for one request; `openrouter/openai/gpt-6-luna` reads dense list pages more completely than the default and reasons by default, so it is slower.

```python
bids = gw.extract(urls, schema={"type": "object", "properties": {
    "title": {"type": "string"}, "due_date": {"type": "string", "format": "date"},
    "contact_email": {"type": "string"}}}, instructions="The bid or RFP this page announces.")
for item in bids["items"]:
    print(item["url"], item.get("data", {}).get("values"))
```

### POST /v2/monitor

```json
{"urls": ["https://shop.example.com/products/standing-desk"], "mode": "article"}
```

- Each item has `state` (`ok`, `gone`, `unknown`), `change` (`new`, `changed`, `unchanged`, `unknown`), `fields`, `changed_fields` and `previous`.
- Product pages are compared on name, price, currency, availability, SKU and stock; other pages on title and a main-content hash.
- `mode: "full"` hashes the whole page without navigation, header and footer, item by item in any order.
  Use it for listing pages: main-content extraction can leave an item out, and a listing may show the same items in a new order on each load.
- With `schema`, the page is compared on those fields instead (`fields.kind: "schema"`), so only changes the app cares about count; the model runs once per content change.
  A `changed` observation whose previous one came from another fields version carries `fields_version_changed`.
- A blocked or failed fetch is `unknown` and never overwrites the last observation.
- A page read from another rendering than last time (its own HTML one time, Keenable's copy the next) is compared with that rendering's last observation; the first read of a new rendering is `unknown` with error `reading_changed`, once.
- `include_content: true` adds the page's content.

### Snapshots

- `archive: true` on `/v2/extract` or `/v2/monitor` keeps each page in this client's history when its content changed; the item's `snapshot.id` cites that version (`archive_days`, default 90, counts from the last request that saw it).
- `GET /v2/snapshots?url=...` lists a page's versions, `GET /v2/snapshots/{id}?format=text` reads one as it was, `GET /v2/snapshots/{id}/diff` shows what changed since the previous version ([`docs/design/12_V2_SNAPSHOTS.md`](design/12_V2_SNAPSHOTS.md)).

### POST /v2/jobs

```json
{"kind": "extract", "urls": ["https://...", "..."], "params": {"mode": "article", "max_age_s": 86400}, "label": "nightly"}
```

- For batches too large to wait on: up to 5,000 URLs to `extract` or `monitor`, or up to 5,000 `search` or `discover` request bodies under `requests`; `params` are the endpoint's options.
- `202` returns the job; `GET /v2/jobs/{id}?wait_s=30` long-polls its status, `GET /v2/jobs/{id}/results?offset=0&limit=100` pages through the items in input order, `POST /v2/jobs/{id}/cancel` stops it, `DELETE /v2/jobs/{id}` removes it.
- Results are kept 24 hours after the job finishes. The gateway never repeats a job; schedules stay in the app.
- The Python client does this by itself for `extract` and `monitor` lists over 100 URLs ([`docs/design/11_V2_JOBS.md`](design/11_V2_JOBS.md)).

### POST /v2/discover

```json
{"url": "https://news.example.com/", "stream": "example-news", "since": 1792859443382, "only_new": true}
```

- Returns the items a listing page, feed or sitemap lists (`mode: "items"`), or a site's URLs (`mode: "map"`), from its feeds, its own links and its sitemaps; `match` (a URL regex), `freshness_days` and `max_items` filter them.
- With `stream`, every item carries `new` and `first_seen_at`; save `stream.cursor` after handling the items and send it back as `since`.
  `stream` works the same on `/v2/search`; `GET /v2/streams` lists the caller's streams and `DELETE /v2/streams/{name}` forgets one.
- `decode_google_news: true` turns up to 25 new Google News links per call into publisher URLs, from the budget `/v2/resolve` uses.
- **Errors:** `422 not_a_listing` (a PDF, or XML that is neither a feed nor a sitemap); `502` with the page's `error` when the listing could not be fetched.
- Details: [`docs/design/09_V2_DISCOVERY.md`](design/09_V2_DISCOVERY.md).

### POST /v2/resolve

```json
{"urls": ["https://news.google.com/rss/articles/CBMi...", "https://bit.ly/abc"]}
```

- Up to 50 URLs: Google News links become publisher URLs; other URLs (at most 20) are fetched and their redirects followed.
- Each item has `url`, `resolved_url`, `method` (`google_news` or `redirect`) and, on failure, `error`:
  - `decode_failed`: the link's own failure (reason in `failure`), retried a week later;
  - `refused`: Google refused the gateway's address, and decoding is closed until the next UTC day;
  - `budget_spent`: the day's shared budget (600 decodes for all apps) is used up;
  - `deferred`: past this call's 50 new links, or not reached after a network or server error; send it again later;
  - `not_an_article`: a Google News link with no article id.
- Decoded links are kept, so each is paid for once across all apps; `GET /v2/health` reports the day's budget under `google_news_decoding`.
- Google News items from `/v2/discover` keep their publisher in `publisher`; filter on headline and publisher first, and resolve only what you keep.

```bash
curl -s -X POST http://localhost:7083/v2/search -H "X-Client-Id: my-app" -H "Content-Type: application/json" \
  -d '{"query": "grid battery projects announced in 2026"}'
curl -s -X POST http://localhost:7083/v2/extract -H "X-Client-Id: my-app" -H "Content-Type: application/json" \
  -d '{"urls": ["https://en.wikipedia.org/wiki/Heat_pump"]}'
```

---

## Search Endpoints

### POST /v1/search

Unified search across all providers.

**Request Body:**
```json
{
  "query": "machine learning tutorials",
  "provider": "auto",
  "providers": ["brave", "duckduckgo"],
  "operation": "search:web",
  "filters": {
    "include_domains": ["github.com", "stackoverflow.com"],
    "exclude_domains": ["pinterest.com"],
    "freshness_days": 30,
    "country": "US",
    "lang": "en",
    "safesearch": "moderate"
  },
  "options": {
    "max_results": 10,
    "depth": "basic",
    "cache_mode": "prefer-cache",
    "kind": "web"
  },
  "fallback": ["tavily", "duckduckgo"]
}
```

**Parameters:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `query` | string | *required* | Search query |
| `provider` | string | `"auto"` | Single provider or `"auto"` |
| `providers` | string[] | null | Ordered list of providers to try |
| `operation` | string | `"search:web"` | Operation type (see Operations) |
| `fallback` | string[] \| false | null | Custom fallback chain or `false` to disable |

**Filter Options:**

| Field | Type | Description |
|-------|------|-------------|
| `include_domains` | string[] | Only include results from these domains |
| `exclude_domains` | string[] | Exclude results from these domains |
| `freshness_days` | int | Only results from last N days |
| `country` | string | Country code (e.g., `"US"`, `"GB"`) |
| `lang` | string | Language code (e.g., `"en"`, `"es"`) |
| `safesearch` | string | `"off"`, `"moderate"`, `"strict"` |

**Search Options:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_results` | int | 10 | Maximum results to return |
| `depth` | string | `"basic"` | `"basic"` or `"advanced"` |
| `cache_mode` | string | `"prefer-cache"` | `"prefer-cache"`, `"bypass"`, `"only-cache"`, `"stale-while-revalidate"` |
| `kind` | string | `"web"` | `"web"` or `"news"` |
| `use_proxy` | bool | null | Route this request's egress through the VPN/proxy. Overrides the provider default. See [Routing requests through a VPN](#routing-requests-through-a-vpn). |

**Response:**
```json
{
  "success": true,
  "operation": "search:web",
  "provider": "brave",
  "request_id": "abc123",
  "latency_ms": 342,
  "cached": false,
  "result_type": "web_results",
  "results": [
    {
      "url": "https://example.com/article",
      "title": "Article Title",
      "snippet": "Description text...",
      "source": "example.com",
      "score": 0.95
    }
  ],
  "items_count": 10,
  "cost": {
    "unit": "request",
    "value": 1,
    "usd_estimate": 0.0
  },
  "routing": [{"provider": "brave", "status": 200, "ms": 342}],
  "limits_snapshot": {"rps_remaining": 0.8, "rpm_remaining": 59}
}
```

---

### POST /v1/search/batch

Execute multiple search queries concurrently.

**Request Body:**
```json
{
  "queries": [
    {"query": "python tutorials", "provider": "brave"},
    {"query": "javascript frameworks", "provider": "duckduckgo"}
  ],
  "max_concurrent": 5
}
```

**Response:**
```json
{
  "batch_id": "batch-123",
  "results": [
    {"index": 0, "status": "success", "data": {...}},
    {"index": 1, "status": "success", "data": {...}}
  ],
  "stats": {"total": 2, "success": 2, "failed": 0},
  "duration_ms": 523
}
```

---

## Extract Endpoints

### POST /v1/extract

Extract content from URLs.

**Request Body:**
```json
{
  "urls": ["https://example.com/article"],
  "provider": "auto",
  "options": {
    "format": "markdown",
    "extract_depth": "basic",
    "timeout_ms": 15000,
    "render": "auto",
    "respect_robots": true
  }
}
```

**Extract Options:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `format` | string | `"text"` | `"text"` or `"markdown"` |
| `extract_depth` | string | `"basic"` | `"basic"` or `"advanced"` |
| `timeout_ms` | int | 15000 | Request timeout |
| `render` | string | `"auto"` | `"auto"`, `"always"`, `"never"` (JS rendering) |
| `respect_robots` | bool | true | Respect robots.txt |
| `cache_mode` | string | `"prefer-cache"` | Same as search |
| `use_proxy` | bool | null | Route extraction egress through the VPN/proxy. Overrides the provider default. See [Routing requests through a VPN](#routing-requests-through-a-vpn). |

> **Note on `format: "markdown"`**: When converting HTML to markdown, the gateway **aggressively sanitizes** the source by removing:
> - All `<script>`, `<style>`, `<noscript>` tags
> - Navigation, header, and footer elements
> - Inline `style` attributes
> - All `data-*` attributes (serialized state)
> 
> This ensures clean, content-focused markdown output without embedded JavaScript, CSS, or application state.

**Playwright-specific options** (when using `headless_playwright`):

| Field | Type | Description |
|-------|------|-------------|
| `wait_until` | string | `"load"`, `"domcontentloaded"`, `"networkidle"`, `"commit"` |
| `wait_for_selector` | string | Wait for CSS selector |
| `wait_for_text` | string | Wait for text (regex supported) |
| `wait_for_timeout_ms` | int | Explicit wait time |
| `include_html` | bool | Return raw HTML in `provider_meta.html` |
| `ignore_https_errors` | bool | Allow self-signed certs |
| `include_console_logs` | bool | Capture browser console |
| `include_network_errors` | bool | Capture network errors |

**Response:**
```json
{
  "success": true,
  "operation": "extract:web",
  "provider": "headless",
  "items": [
    {
      "url": "https://example.com/article",
      "title": "Article Title",
      "content": "Extracted article text...",
      "content_type": "text/markdown",
      "language": "en",
      "provider_meta": {
        "author": "John Doe",
        "date": "2024-12-14",
        "extractor": "trafilatura"
      }
    }
  ],
  "items_count": 1,
  "cost": {"unit": "request", "value": 1, "usd_estimate": 0.0}
}
```

---

### POST /v1/extract/batch

Batch extraction of multiple URLs.

```json
{
  "requests": [
    {"urls": ["https://example1.com"]},
    {"urls": ["https://example2.com"], "provider": "jina"}
  ],
  "max_concurrent": 5
}
```

---

## Site Discovery Endpoints

### POST /v1/map

Discover URLs on a site (Tavily).

```json
{
  "url": "https://example.com",
  "provider": "tavily"
}
```

### POST /v1/crawl

Crawl a site with instructions (Tavily).

```json
{
  "seed_urls": ["https://example.com"],
  "instructions": "Find all blog posts",
  "limits": {"max_pages": 50},
  "provider": "tavily"
}
```

### POST /v1/retrieve

Discover + extract in one call.

```json
{
  "query": "machine learning",
  "provider_plan": {
    "discover": {"provider": "brave", "max_results": 5},
    "extract": {"provider": "tavily", "format": "text"}
  }
}
```

---

## Provider & Config Endpoints

### GET /v1/providers

List all registered providers with capabilities and limits.

**Response:**
```json
[
  {
    "name": "brave",
    "display_name": "Brave Search",
    "dashboard_url": "https://brave.com/search/api/",
    "ops": ["search:web", "search:news"],
    "limits": {"rps": 1, "monthly_cap": 2000},
    "pricing_usd": {"search:web": 0.0},
    "active_plan": "free"
  }
]
```

### GET /v1/fallbacks

Get fallback configuration matrix.

### GET /v1/operations

List all supported operations with their providers.

**Response:**
```json
{
  "search:web": ["brave", "tavily", "duckduckgo", "google_cse"],
  "search:news": ["newsapi", "gnews", "hackernews"],
  "search:academic": ["arxiv", "semantic_scholar", "openalex"],
  "extract:web": ["tavily", "jina", "headless", "firecrawl"]
}
```

### GET /v1/providers/{name}/health

Health check a specific provider.

---

## Metrics Endpoints

### GET /v1/metrics/usage

Usage statistics over time.

**Query Parameters:**
- `start` — ISO datetime (default: 24h ago)
- `end` — ISO datetime (default: now)
- `group_by` — `"provider"`, `"action"`, `"provider,action"` (default: `"provider"`)
- `interval` — `"1h"`, `"1d"` (for time series)
- `include_latencies` — `true` to include p50/p95/p99

### GET /v1/metrics/cache

Cache statistics.

**Response:**
```json
{
  "hit": 150,
  "miss": 45,
  "stale": 10,
  "by_provider_action": {
    "brave:search": {"hit": 100, "miss": 20}
  }
}
```

### GET /v1/metrics/requests

Recent requests feed (last 50).

**Query Parameters:**
- `limit` — Max requests to return (default: 50)

### GET /metrics

Prometheus-format metrics.

---

## Admin Endpoints

All admin endpoints require `X-Client-Id` to be in `ADMIN_CLIENT_IDS`.

### POST /v1/admin/providers/reload

Reload provider catalog from disk.

### POST /v1/admin/pricing/refresh

Refresh pricing information.

**Query Parameters:**
- `provider` — Specific provider to refresh (optional)

### DELETE /v1/admin/cache

Evict stale cache entries.

### POST /v1/admin/usage/fix-costs

Fix historical cost records for free tier.

**Query Parameters:**
- `brave` — Fix Brave records (default: true)
- `tavily` — Fix Tavily records (default: true)

---

## Operations Reference

Operations determine provider routing. Use `operation` parameter to override.
`/v1/search` picks the provider by operation and runs that provider's search; only `x` also behaves differently per operation.
The catalog lists further `fetch:*`, `resolve:*` and `trending:*` operations that adapters implement as methods, but no endpoint calls them, so `lobsters` and `unpaywall`, which have nothing else, cannot be reached over HTTP yet.

### Search Operations
| Operation | Providers |
|-----------|-----------|
| `search:web` | brave, tavily, duckduckgo, google_cse, jina |
| `search:news` | newsapi, gnews, hackernews, duckduckgo, brave |
| `search:academic` | arxiv, semantic_scholar, openalex |
| `search:social` | reddit, lemmy |
| `search:repo` | github |
| `search:wiki` | wikipedia |
| `search:book` | google_books |
| `search:movie` | tmdb, omdb |
| `search:tv` | tmdb |
| `search:video` | youtube |
| `search:game` | igdb |
| `search:artist` | musicbrainz |
| `search:podcast` | podcastindex |
| `search:character` | comicvine |

### Fetch Operations
| Operation | Providers |
|-----------|-----------|
| `fetch:profile` | x |
| `fetch:tweet` | x |
| `fetch:subreddit`, `fetch:post`, `fetch:media` | reddit, through its own endpoints ([Reddit](#reddit)) |

### Extraction Operations
| Operation | Providers |
|-----------|-----------|
| `extract:web` | tavily, jina, headless, firecrawl |
| `extract:article` | headless (trafilatura) |

---

## Reddit

The `reddit` provider needs no Reddit account.
It is backed by three independent sources, routed automatically (`REDDIT_BACKEND=auto`):

| Source | What it gives | What it lacks |
|---|---|---|
| **Live reddit.com** (headless browser) | Live scores, comment counts and upvote ratios; Reddit's own `hot`/`top`/`rising` ranking; live scores for each post's top ~25 comments. | Media manifests, full comment trees; a gateway-wide budget of 225 requests per 10 minutes. |
| **Arctic Shift archive** | Real Reddit `t3`/`t1` objects: bodies, full comment trees, gallery and video manifests. Unmetered. | Scores and comment counts are **placeholders (score 1) until ~36h after posting**, and it **stalls silently** for hours at a time. |
| **reddit.com Atom feeds** | Live to the minute: `hot`/`new`/`top` listings, Reddit-wide search, comment bodies. | No scores, no comment threading, no media manifests, and **1 request per 60s per IP** shared by all clients. **Answering `404` for every feed since 2026-11-29**, so currently unusable. |

Listings take Reddit's ranking and live numbers from the live site and each post's full object from the archive; comments take the archive's tree with live scores laid over its top comments.
When the live site cannot answer, the gateway falls back to the archive, measuring its freshness and comparing it against the feed when it looks stale.
**Consumers need no changes**: the response shapes are unchanged, and the routing is reported in an additive `_gateway` block.

Because raw passthrough JSON and media-resolved posts don't fit the unified `/v1/search` envelope, Reddit has **four dedicated endpoints**:

| Endpoint | Returns |
|----------|---------|
| `POST /v1/reddit/listing` | A Reddit-native listing envelope |
| `POST /v1/reddit/comments` | A Reddit-native `[post, comments]` array |
| `POST /v1/reddit/posts` | A Reddit-native listing of known posts, looked up by id |
| `POST /v1/reddit/media` | **Normalized** posts with resolved public-CDN media URLs |

All require `X-Client-Id`.

### Knowing which source answered

Every response carries a `_gateway` block alongside the native payload.
On a listing it sits beside `kind`/`data`; on comments it sits on `payload[0]`; on a media page its keys are top-level (`source`, `degraded`, `archive_state`).

```json
{"source": "live", "lag_seconds": 987.0, "stale": false, "metrics_known": true, "archive_state": "healthy", "archive_coverage": "24/24"}
```

- `source` is `live`, `archive` or `rss`.
- `lag_seconds` is the age of the newest post in the page.
- `stale` is `true` when that age exceeds the staleness threshold (default 3h) on an archive or feed answer, which means you are being served the best available answer, not a fresh one; it is never `true` for `live`.
- `metrics_known` is `false` when scores and comment counts could not be established for the whole page.
- `archive_coverage` (live listings) counts the posts the archive returned full objects for.
- `live_comments` (comments) is `{status, overlaid, grafted}`: whether live comment scores were applied, and how many archive comments got live scores or were added from the live page.
- `requested`, `found`, `missing` and `metrics_known_count` (posts by id) say which ids the archive held and how many of them carry real numbers.

Ignoring the block is safe: `data.children` keeps its shape either way.

### Fields that may be unknown

Every post carries `_metrics_known`.
It is `true` only when `score`, `ups` and `num_comments` are measurements: live numbers from this request (`_metrics_source: "live"`), live numbers seen within the last hour (`"live_cache"`), or the archive's numbers after its ~36h refresh (`"archive"`).
**Branch on `_metrics_known`, not on the score's value.**
A `false` post carries the archive's ingest placeholder (usually `score: 1`, `num_comments: 0`) or the feed's zeros; numbers are never `null`, so existing arithmetic and sorting keep working, and never invented.

`_metrics_measured_at` (epoch seconds) dates the numbers: when the live page was read, or when the archive last fetched the post.
It is absent on feed-sourced posts.
A consumer that holds two readings of the same post should keep the one with the later `_metrics_measured_at`.

`_source` says where the post object came from: `live+archive` (archive object with live numbers), `live` (built from the live page because the archive does not have the post yet), `archive`, or `rss`.
A `live` post has no media manifests (`media_metadata`, `secure_media`, `preview`), so null-guard those.
When a post comes from the feed, `over_18`, `spoiler`, `stickied`, `locked` are `false`, because the feed does not publish them.

Comments from the feed are **flat**: every comment reports `parent_id` as the post and `depth: 0`, with `replies: ""`.
Bodies, authors and timestamps are exact.
Archive-sourced comments keep the full nested tree.

Media from the feed is **degraded** (`"degraded": true`): direct images and imgur links resolve, while reddit galleries and `v.redd.it` video are dropped, since the feed carries no manifest for them.
The gateway prefers the archive for media precisely for this reason.

### Rate limiting and staleness

The live feed's 1-request-per-60s budget is enforced gateway-side, shared across all clients, and protected by an in-process feed cache.
When a request cannot get a slot in time:

- if a cached response younger than 6h exists, it is returned with `X-Cache: STALE`, `X-Cache-Age: <seconds>` and `Retry-After`;
- otherwise the gateway answers `429` with `Retry-After` set to the real number of seconds until the next slot.

A `429` here means the gateway's Reddit budget is spent, not that Reddit is down, and it does not trip the circuit breaker.
Retry after the advertised delay, or ask for fewer subreddits per cycle.

The live site's own budget (225 requests per 10 minutes) never surfaces as an error: when it is spent, or Reddit blocks the session, answers come from the archive path with `_metrics_known` set honestly, and recently seen live numbers are reapplied for up to an hour.
Comments draw on that budget only above a reserve kept for listings, and only for posts under 48h old.

Operators can inspect the whole picture at `GET /v1/admin/reddit-health` (admin auth): the live session's state and remaining budget, archive state and measured lag, feed budget and queue, and per-operation route counts.

**Config** (env): `REDDIT_LIVE_ENABLED` (default `true`), `REDDIT_LIVE_LISTING_RESERVE` (default `10`), `REDDIT_LIVE_COMMENT_RESERVE` (default `60`), `REDDIT_LIVE_COMMENTS_MAX_AGE_HOURS` (default `48`), `REDDIT_LIVE_METRICS_TTL_SECONDS` (default `3600`), `REDDIT_BACKEND` (`auto`|`arctic`|`rss`|`oauth`, default `auto`), `REDDIT_ARCTIC_STALE_AFTER_SECONDS` (default `10800`), `REDDIT_ARCTIC_LAG_TOLERANCE_SECONDS` (default `1800`), `REDDIT_HEALTH_TTL_SECONDS` (default `300`), `REDDIT_RSS_MIN_INTERVAL` (default `60`), `REDDIT_RSS_MAX_WAIT` (default `90`), `REDDIT_RSS_CACHE_TTL` (default `600`), `REDDIT_RSS_STALE_TTL` (default `3600`), `REDDIT_STALE_SERVE_MAX_SECONDS` (default `21600`), `REDDIT_STALE_CACHE_TTL_SECONDS` (default `900`), `REDDIT_METRICS_BACKFILL` (default `true`), plus the `ARCTIC_SHIFT_*` knobs.

> **Media bytes stay DIRECT.** The gateway only returns media URLs; it never proxies the bytes.

### POST /v1/reddit/listing  (raw passthrough)

| Field | Type | Default | Description |
|--|--|--|--|
| `subreddit` | string | *required* | Subreddit name, no `r/` |
| `sort` | string | `"hot"` | `hot`/`new`/`top`/`controversial`/`rising` (also accepts `"top:week"`) |
| `time` | string | null | `hour`/`day`/`week`/`month`/`year`/`all` (top/controversial only) |
| `limit` | int | 100 | Clamped to 100 |
| `cache_mode` | string | `"prefer-cache"` | Same modes as `/v1/search` |

```json
{ "subreddit": "python", "sort": "top", "time": "week", "limit": 50 }
```

Success → a Reddit-native listing: `{ "kind": "Listing", "data": { "after": "t3_…", "children": [{"kind":"t3","data":{…}}] }, "_gateway": {…} }`. The client keeps `kind == "t3"` children and parses each `data` object itself.

**Per-post `data` fields guaranteed by every source:** `id`, `name`, `title`, `author`, `subreddit`, `subreddit_name_prefixed`, `permalink`, `url`, `url_overridden_by_dest`, `domain`, `score`, `ups`, `num_comments`, `created_utc`, `created`, `over_18`, `spoiler`, `stickied`, `locked`, `is_self`, `is_gallery`, `is_video`, `link_flair_text`, `thumbnail`, `selftext`, plus `_source` and `_metrics_known`.
Archive-backed posts (`_source` `archive` or `live+archive`) additionally carry whatever Reddit's own `t3` object had (`secure_media`, `media_metadata`, `preview`, …); `live` and feed-sourced posts do not, so null-guard those.
Live-sourced posts carry `upvote_ratio`.
On feed-sourced posts `score`/`ups`/`num_comments` are `0` and the boolean flags are `false` unless `_metrics_known` is `true`.

### POST /v1/reddit/comments  (Reddit-JSON lookalike)

| Field | Type | Default | Description |
|--|--|--|--|
| `subreddit` | string | *required* | |
| `post_id` | string | *required* | base36 id, no `t3_` prefix |
| `limit` | int | 500 | |
| `depth` | int | 5 | |
| `sort` | string | `"top"` | |
| `cache_mode` | string | `"prefer-cache"` | (shorter TTL than listing — see Governance) |

Success → a Reddit-native 2-element `[post, comments]` array. `payload[0].data.children[0].data` is the t3 post (with full `selftext`); `payload[1].data.children[]` is the t1 reply tree, nested via each comment's `replies` (a `{"kind":"Listing",…}` when it has children, else `""`). Per-comment `data` fields: `id`, `name`, `parent_id`, `link_id`, `subreddit`, `author`, `body`, `score`, `ups`, `created_utc`, `depth`, `distinguished`, `stickied`, `replies`. The tree depth reflects the `depth` request param; "load more comments" stubs are skipped (not expanded). Score gating (e.g. `score ≥ 5`) is left to the consumer.

For posts under 48h old, the top ~25 comments carry live scores (`_score_live: true`), comments the archive missed are added from the live page (`_source: "live"`, with `body_html`), and every level is re-sorted.
Other comments keep the archive's score, which is a placeholder until the archive refreshes the thread ~36h after posting.

When the archive has not ingested the post, the live page answers instead (`payload[0]._gateway.source == "live"`): the top ~25 comments, threaded and scored, under a minimal post object.
When neither has it, the feed answers: `source == "rss"`, the reply list is **flat** (`depth: 0`, `parent_id` = the post, `replies: ""`), and every `score` is `0` with `_metrics_known: false`.

### POST /v1/reddit/posts  (current numbers for known posts)

| Field | Type | Default | Description |
|--|--|--|--|
| `ids` | string[] | *required* | 1-100 base36 post ids; a `t3_` prefix, case and duplicates are folded |
| `cache_mode` | string | `"prefer-cache"` | Cached for `CACHE_TTL_REDDIT_POSTS_SECONDS` (default `900`) |

```json
{ "ids": ["1xak9u9", "t3_1xaj4y5"] }
```

Success → a Reddit-native listing of the posts the archive holds, in request order; unknown ids are absent and listed in `_gateway.missing`.
Each post is a full archive object with the listing fields, `_metrics_known` and `_metrics_measured_at`; numbers seen on a live listing within the last hour replace the archive's (`_metrics_source: "live_cache"`).

The endpoint exists to re-read a post's **settled** score after the fact.
It spends none of the live session's budget, so it only knows real numbers for posts the archive has fetched a second time (~36h after posting) or that appeared on a live listing within the hour.
Re-ask later for a post that comes back with `_metrics_known: false`.
Only the default `auto` and the `arctic` backends support it; others answer `501`.

### POST /v1/reddit/media  (normalized + media-resolved)

| Field | Type | Default | Description |
|--|--|--|--|
| `subreddit` | string | *required* | |
| `sort` | string | `"hot"` | `hot`/`new`/`top`/`rising` (also `"top:week"`) |
| `time` | string | null | top only |
| `limit` | int | 100 | **Target count of posts that HAVE usable media** — not raw posts |
| `cache_mode` | string | `"prefer-cache"` | |

The gateway pages back through the archive until it has `limit` media-bearing posts, resolving them in listing order in bounded concurrent batches, stopping as soon as the limit or the wall-clock budget is reached. Galleries and video resolve straight from the archive's `media_metadata`/`secure_media` fields, with no per-post page fetch. Example:

```json
{
  "subreddit": "oddlysatisfying", "sort": "hot", "fetched_at": 1717261078,
  "posts": [
    {
      "external_id": "1tuihxg", "title": "…", "description": "", "score": 12423,
      "author": "someuser", "permalink": "https://reddit.com/r/oddlysatisfying/comments/1tuihxg/…",
      "created_at": 1717250000,
      "media": [
        { "external_id": "1tuihxg_video", "type": "video", "filename": "1tuihxg_0.mp4",
          "ext": ".mp4", "width": null, "height": null, "file_size": null,
          "remote_url": "https://v.redd.it/…/CMAF_720.mp4?source=fallback",
          "thumbnail_url": "https://external-preview.redd.it/…" }
      ]
    }
  ]
}
```

Media rules:
- `type` is `"image"` or `"video"` only — standalone GIF *posts* are dropped; animated content survives only as mp4 (a `.gif` inside a gallery is kept as an `image`).
- Every `remote_url`/`thumbnail_url` is a **public CDN URL** — fetch anonymously, but send a per-host `Referer` or some CDNs 403: `imgur` → `https://imgur.com/`, `*.redd.it` → `https://www.reddit.com/`.
- **Reddit galleries** resolve from the archive's `media_metadata`/`gallery_data` to `preview.redd.it` / `i.redd.it` URLs, which are sized signed previews rather than always the full-res originals.
- **Reddit video** resolves from `secure_media.reddit_video.fallback_url`. It is **video-only / silent** by design, since the audio track is a separate DASH stream.
- `external_id`s are **deterministic** (`{post}_video`, `{post}_direct`, gallery = the `media_metadata` image id) so re-syncs dedupe rather than duplicate.
- Resolution is **hybrid**: reddit-native gallery and video come from the post object's own manifests, imgur `.gifv`/`.mp4` links are rewritten, and `gallery-dl` runs only for imgur albums and other linked pages. Nothing is cached per link, because such URLs can be signed and expire.
- **Degraded pages**: if the archive has no posts to give, the live Atom feed serves instead and the response carries `"degraded": true, "source": "rss"` (rare since the feed began answering `404` for everything on 2026-11-29). That page contains only direct images and imgur items; reddit galleries and `v.redd.it` video are absent, because the feed publishes no manifest for them. Prefer retrying later over treating a degraded page as the subreddit's true media inventory.

See [02_PROVIDERS.md](./design/02_PROVIDERS.md#reddit) for the full pipeline.

### Error contract (all four endpoints)

| Outcome | HTTP | Shape | Consumer action |
|--|--|--|--|
| **Success** | `200` | Reddit-native envelope (listing/comments/posts) or `{ "posts": [...] }` (media), plus `_gateway` | use it |
| **Stale (budget spent)** | `200` | the cached body, headers `X-Cache: STALE`, `X-Cache-Age`, `Retry-After` | use it, refresh after `Retry-After` |
| **Terminal** (dead sub) | `200` | top-level `"error": "subreddit_unavailable"` + a `reason` starting `not found` or `private` (comments: `not_found (404)` for a post the archive does not hold) | quarantine the source, stop retrying |
| **Throttled** (no cache) | `429` | `{ "detail": { "error": "rate_limited", "reason": "..." } }` + `Retry-After` | wait `Retry-After`, do not treat as an outage |
| **Retry later** (sources reachable, no answer in time) | `503` | `{ "detail": { "error": "upstream_unavailable", "reason": "..." } }`, + `Retry-After` when known | reschedule / retry |
| **Transient** (upstream down/5xx) | `503` | `{ "detail": { "error": "upstream_unavailable", "reason": "..." } }` | reschedule / retry |
| **Backing off** (breaker open) | `503` | `{ "detail": { "error": "upstream_unavailable", "reason": "circuit_open: ..." } }` + `Retry-After` | wait `Retry-After` |

> Terminal is reserved strictly for a subreddit that is genuinely gone, and only the archive can say so: the subreddit is absent from its subreddit index (or listed there as private) and nothing has been archived from it for 30 days.
> Reddit's public feed answers `404` for every subreddit, live ones included (measured 2026-11-29), and `403` for more than private subreddits, so neither is ever terminal.
> A blocked, throttled or timed-out fetch is never terminal, and a media page the 45 s budget cut short carries `"truncated": true`.

### Governance (Reddit-specific)

A **dedicated escalating circuit breaker** protects the upstream: 3 consecutive failures trip it, then each failed probe widens the cooldown **5 min, 15 min, 30 min** (held), and any success fully resets it.
While open, calls return `503` + `Retry-After` and never reach Reddit, though fresh cache is still served.
A real per-sub `404`/`private`/`banned` counts as a *success* (Reddit was reachable), so a dead subreddit does not trip the breaker.
A `429` from the live-feed budget also counts as a success, because the gateway's own rate budget is not an upstream failure.

Resilience comes from having two independent sources rather than from retrying one: when the archive stalls or fails, the live feed answers, and when the feed's budget is spent, the archive (or the cache) answers.
State is visible at `GET /v1/admin/circuit-breaker` (`reddit` block) and `GET /v1/admin/reddit-health`, and clearable via `POST /v1/admin/circuit-breaker/reset?provider=reddit`.
See [04_GOVERNANCE.md](./design/04_GOVERNANCE.md#escalating-circuit-breaker-reddit).

### cURL

```bash
# Raw listing
curl -X POST http://127.0.0.1:7083/v1/reddit/listing \
  -H "Content-Type: application/json" -H "X-Client-Id: my-app" \
  -d '{"subreddit": "python", "sort": "top", "time": "week", "limit": 50}'

# Raw post + comments
curl -X POST http://127.0.0.1:7083/v1/reddit/comments \
  -H "Content-Type: application/json" -H "X-Client-Id: my-app" \
  -d '{"subreddit": "python", "post_id": "1t8r5sf"}'

# Current numbers for posts already seen
curl -X POST http://127.0.0.1:7083/v1/reddit/posts \
  -H "Content-Type: application/json" -H "X-Client-Id: my-app" \
  -d '{"ids": ["1xak9u9", "1xaj4y5"]}'

# Normalized media-resolved posts
curl -X POST http://127.0.0.1:7083/v1/reddit/media \
  -H "Content-Type: application/json" -H "X-Client-Id: my-app" \
  -d '{"subreddit": "oddlysatisfying", "sort": "hot", "limit": 100}'
```

> `search:social` for Reddit works through `/v1/search` and returns `SearchResult[]` like other social providers. An unscoped (Reddit-wide) query is answered by the live Atom feed, since the archive cannot search Reddit-wide at all; `filters.subreddit` or `filters.author` scopes it, and a scoped query prefers whichever backend is healthy. Feed-sourced results report `provider_meta.score: null` with `metrics_known: false`. If Reddit search fails, `/v1/search` falls back to the other social providers.

---

## Egress tracking (VPN)

`GET /v1/egress/vpn?range=month|week|all` reports the optional VPN route, and the dashboard shows it in the **Egress** tab and a header badge: the tunnel's status (up or unknown), its exit IP and country, the providers routed through it by default, and how many requests used it.

- **Status** comes from the gluetun control server (`GLUETUN_CONTROL_URL`, default `http://gluetun:8000`); when it is unreachable the endpoint still answers, with `control_reachable: false`.
  Recent gluetun builds deny all control routes by default, so `gluetun/auth/config.toml` (mounted at `/gluetun/auth/config.toml`) grants the gateway read access to `GET /v1/publicip/ip` only (`auth = "none"`, which is safe because port 8000 isn't published to the host).
  To require a key instead, set that role's `auth = "apikey"` and an `apikey`, and `GLUETUN_CONTROL_APIKEY` on the gateway (sent as `X-API-Key`).
- **Requests** are counted when a `/v1/search` or `/v1/extract` call sets `use_proxy: true`, and for each page the `x` provider reads through the VPN, when `X_WEB_EGRESS` includes it.

```bash
curl -s http://127.0.0.1:7083/v1/egress/vpn | jq .vpn.status
```

---

## Twitter / X

The `x` provider reads x.com's logged-out pages for free and falls back to the official X API, inside a gateway-wide daily budget, only when a page cannot be read.
Design, budget rules and failure modes: [`docs/design/02_PROVIDERS.md` § X](design/02_PROVIDERS.md#x-twitter).

### Account timeline: `fetch:profile`

```bash
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" -H "X-Client-Id: <client>" \
  -d '{"query": "example", "operation": "fetch:profile", "provider": "x", "options": {"since_id": "2125779541952246039"}}'
```

- `query`: a handle, `@handle`, or `https://x.com/<handle>`.
- Results: the account's newest original posts (about five), newest first, plus the pinned post (`is_pinned: true`). Replies and reposts are not included.
- `options.since_id` (digits): only posts newer than this id. Send the newest id you already have on every poll; it is how the gateway knows to check for posts the page may have pushed out.
- `options.max_results`: caps the count.
- Results are cached 5 minutes; polling more often returns the cached answer.

### Single post: `fetch:tweet`

```bash
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" -H "X-Client-Id: <client>" \
  -d '{"query": "https://x.com/example/status/2125779541952246039", "operation": "fetch:tweet", "provider": "x"}'
```

`query` is a post id, `handle/id`, or a post URL.
The post comes first; replies x.com shows with it follow, each with `provider_meta.parent_tweet_id` set.

### Result shape

Each post is a `SearchResult` (`url` = permalink, `title` = "Name: first 80 characters", `snippet` = full text, `published_at`, `result_type: "tweet"`) with `provider_meta`:

```json
{
  "id": "2129570244771393983",
  "permalink": "https://x.com/example/status/2129570244771393983",
  "twitter_url": "https://x.com/example/status/2129570244771393983",
  "author": {"handle": "example", "fullname": "Example Account", "id": "1234567890"},
  "date_iso": "2026-12-06T13:34:46Z",
  "lang": "en",
  "engagement": {"likes": 256, "retweets": 11, "replies": 64, "quotes": 8, "bookmarks": 47, "views": 21101},
  "media": [{"type": "image", "url": "https://pbs.twimg.com/media/HY3A2ccW8AAJwj3.jpg", "width": 1398, "height": 2034}],
  "quote": null,
  "links": [],
  "is_retweet": false,
  "is_pinned": false,
  "replying_to": [],
  "in_reply_to_id": null,
  "parent_tweet_id": null,
  "gap_before": false,
  "backend": "web"
}
```

- `media[].type` is `image`, `gif` or `video`; a video's `url` is an mp4 and `poster` its still.
- `quote` is `{id, permalink, author, text}`; on `backend: "api"` posts only `id` and `permalink` are set.
- `backend: "api"` timelines can include the author's own thread continuations, marked by `in_reply_to_id` and `replying_to: [author]`.
- `gap_before: true` on the oldest post: posts between your `since_id` and it may be missing.

### Errors

A failed request is `success: false` with the reason in `error.providers[0].reason`:

| `reason.code` | `status` | What to do |
|---|---:|---|
| `account_not_found` | 404 | The handle does not exist; fix or drop it. |
| `account_protected` | 403 | Protected account; its posts are not public. |
| `account_unavailable` | 410 | Suspended or withheld (`reason.reason`). |
| `post_not_found` | 404 | Deleted or withheld post. |
| `invalid_query` | 400 | Not a handle, post id or post URL. |
| `upstream_unavailable` | 503 | Both paths failed; retry on your next cycle (`reason.retry: "retry_later"`). |

When the page fails and the day's API budget is spent, the response is HTTP `429` with `Retry-After` and `error.code: "x_api_daily_budget_exhausted"` (`budget_resets_at`, `spent_usd`, `budget_usd`).
Keep the last good posts and retry after the delay.

---

## Provider usage limits

Provider `daily_cap` and `monthly_cap` values limit actual upstream attempts across all clients sharing the gateway.
The active plan overrides catalog defaults; non-null per-client `provider_overrides` change the threshold against the same shared usage count.
Cache hits and idempotent replays are free of request-quota usage.
Retries and failed upstream attempts count, and counters survive restarts.
Google CSE, YouTube and Google Books reset at midnight `America/Los_Angeles`; other configured caps use UTC midnight or UTC midnight on the first of the month.
See the [provider quota inventory and reset rules](design/02_PROVIDERS.md#provider-request-quotas) for caps and configuration details.

`GET /v1/providers` returns current usage in `quotas`, without spending upstream quota:

```json
{"quotas":{"google_cse":[{"period":"daily","cap":100,"used":7,"timezone":"America/Los_Angeles","reset_at":"2026-10-17T07:00:00+00:00","reset_epoch":1792220400}]}}
```

`GET /v1/limits/effective?client_id=my-app` shows shared usage with that client's effective caps.
An explicit exhausted provider fails immediately after the cache check.
Automatic routing and ordered `providers` lists skip exhausted providers; if every eligible provider is exhausted, the gateway returns HTTP 429.
`fallback: false` still disables fallback.
Google CSE calls past the first 100 daily attempts record $0.005 per attempt even if an override permits exceeding the free allowance.

## Error Handling

**HTTP Status Codes:**
- `200` — Success
- `400` — Bad request (invalid parameters)
- `401` — Authentication required
- `403` — Forbidden (admin only)
- `429` — Rate limited (check `Retry-After` header)
- `500` — Server error
- `503` — Circuit open (provider failing)

**Rate Limit Headers:**
```
Retry-After: 5
X-RateLimit-Reset: 1702598400
X-Budget-Reset-At: 2024-12-15T00:00:00Z
```

---


### Provider quota exhaustion

HTTP 429 includes `Retry-After` in whole seconds until reset and the standard `success`/`error` envelope:

```json
{
  "success": false,
  "error": {
    "code": "provider_quota_exhausted",
    "message": "provider request quota exhausted",
    "provider": "google_cse",
    "period": "daily",
    "cap": 100,
    "used": 100,
    "timezone": "America/Los_Angeles",
    "reset_at": "2026-10-17T07:00:00+00:00"
  },
  "request_id": "<request UUID>"
}
```

`X-Request-Id` matches the body and structured quota logs.
Wait for `Retry-After`, choose another provider, or use a cached response.
If multiple caps are exhausted, the response describes the window that resets last for that provider.
Batch calls retain HTTP 200 for the aggregate response and expose each failed item's `data.http_status: 429` and `data.retry_after` with the serialized error in `error`.

## Examples

### Python
```python
import httpx

client = httpx.Client(base_url="http://127.0.0.1:7083")
headers = {"X-Client-Id": "my-app"}

# Search
resp = client.post("/v1/search", headers=headers, json={
    "query": "python async programming",
    "options": {"max_results": 5}
})
results = resp.json()["results"]

# Extract with markdown output
resp = client.post("/v1/extract", headers=headers, json={
    "urls": ["https://example.com/article"],
    "options": {"format": "markdown"}
})
content = resp.json()["items"][0]["content"]
```

### cURL
```bash
# Web search
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" \
  -H "X-Client-Id: test" \
  -d '{"query": "rust programming", "provider": "brave"}'

# Extract to markdown
curl -X POST http://127.0.0.1:7083/v1/extract \
  -H "Content-Type: application/json" \
  -H "X-Client-Id: test" \
  -d '{"urls": ["https://example.com"], "options": {"format": "markdown"}}'

# Academic search
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" \
  -H "X-Client-Id: test" \
  -d '{"query": "transformer architecture", "operation": "search:academic", "provider": "arxiv"}'

# Twitter/X: an account's newest posts, only those newer than since_id
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" \
  -H "X-Client-Id: test" \
  -d '{"query": "example", "operation": "fetch:profile", "provider": "x", "options": {"since_id": "2057218997503086888"}}'

# Twitter/X: one post and the replies x.com shows with it
curl -X POST http://127.0.0.1:7083/v1/search \
  -H "Content-Type: application/json" \
  -H "X-Client-Id: test" \
  -d '{"query": "example/2057218997503086888", "operation": "fetch:tweet", "provider": "x"}'
```

---

## OpenAPI

Full OpenAPI spec available at:
- `GET /openapi.json`
- Swagger UI: `GET /docs`
- ReDoc: `GET /redoc`
