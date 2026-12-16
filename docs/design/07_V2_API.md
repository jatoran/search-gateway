# v2 API: search, extraction and monitoring

v2 is a second set of endpoints beside v1.
Its design rests on a set of evaluations run on real queries and pages before it was built, cited as E1 to E11; their results are stated where they decided something, and the reports themselves are not part of this repository.
v1 keeps its behavior so consumer apps can migrate one at a time.
Apps call v2 through the Python client library ([`08_V2_CLIENT_LIBRARY.md`](08_V2_CLIENT_LIBRARY.md)), which holds each app's own settings (purpose, how old a cached page it accepts) and its retry policy.

| Endpoint | Purpose |
|---|---|
| `POST /v2/search` | Web, news and academic search: Keenable first, intent routing, capped Brave fallback, no Google CSE |
| `POST /v2/extract` | Page content: URL-level cache, static fetch, Keenable or browser for hard pages, page-state gate, main-content or full-page output |
| `POST /v2/monitor` | Change detection: stable fields per page, fingerprint against the last observation, `gone` on 404 |
| `POST /v2/discover` | The items a listing page, feed or sitemap lists, or a site's URLs ([`09_V2_DISCOVERY.md`](09_V2_DISCOVERY.md)) |
| `POST /v2/resolve` | Google News links to publisher URLs; other links to where their redirects lead ([`09_V2_DISCOVERY.md`](09_V2_DISCOVERY.md#link-resolution-post-v2resolve)) |
| `GET /v2/streams`, `DELETE /v2/streams/{name}` | The caller's seen streams ([`09_V2_DISCOVERY.md`](09_V2_DISCOVERY.md#seen-streams)) |
| `POST /v2/jobs`, `GET /v2/jobs/{id}`, `GET /v2/jobs/{id}/results`, `POST /v2/jobs/{id}/cancel`, `DELETE /v2/jobs/{id}`, `GET /v2/jobs` | Background jobs: thousands of URLs to extract or monitor, or many searches or discoveries, run by fair-shared workers ([`11_V2_JOBS.md`](11_V2_JOBS.md)) |
| `GET /v2/snapshots`, `GET /v2/snapshots/{id}`, `GET /v2/snapshots/{id}/diff`, `DELETE /v2/snapshots/{id}` | Page history kept with `archive: true`: one version per change, citable, rendered or diffed later ([`12_V2_SNAPSHOTS.md`](12_V2_SNAPSHOTS.md)) |
| `GET /v2/health` | Component status, provider chains, cache size, Google News budget, the fields version ([`10_V2_FIELDS.md`](10_V2_FIELDS.md#fields-version)), and the caller's v2 settings |
| `GET /v2/client/python/search_gateway_client-<version>.tar.gz` | One version of the client library, always the same bytes, for `pip install` and locks ([`08_V2_CLIENT_LIBRARY.md`](08_V2_CLIENT_LIBRARY.md#distribution)) |
| `GET /v2/client/python/search_gateway_client.tar.gz` | The current version of the client library; moves with deploys |

## Shared with v1

- **Authentication:** `X-Client-Id`, plus `X-Api-Key` and `X-Signature` for clients configured with them.
- **Provider governance:** v2 calls providers through the same registry, per-client rate limits, circuit breakers and quota counters as v1.
  - Every provider cap is shared: a Brave request from v2 counts against the same 2,000-a-month cap as one from v1.
  - The circuit breaker opens only on provider-wide failures; a 400, 404, 410 or 422 is about one request and never opens it.
- **Daily USD budgets:** a client over its budget gets `429 budget_exceeded` on v2 as on v1.
- **Idempotency:** `Idempotency-Key` replays a stored response for the same client, key, method, path and body.
- **Egress:** `use_proxy` routes the request's provider calls and static fetches through the gateway's proxy, as on v1.
- **Usage log:** one `usage_events` row per v2 request, and one per background-job batch (request id `<job id>:<batch>`).
  - `action` is `v2:search`, `v2:extract`, `v2:monitor`, `v2:discover`, `v2:resolve`, or `v2:jobs` for a job submission.
  - `usd_estimate` is provider spend plus LLM gateway model spend.
  - `response_meta.quota_summary` is `true`, so the per-attempt quota counters stay authoritative.

## Models

Every model call goes to one LLM gateway over HTTP, at `GENERATIVE_GATEWAY_URL`.
Without that address every model-backed step is off and v2 runs on its deterministic rules ([Failure modes](#failure-modes) lists what that leaves).
The gateway needs three routes, each a JSON `POST` with the header `X-Project-Id`, and reads `usd_estimate` from every answer as the call's cost:

| Route | Request | Answer read |
|---|---|---|
| `/v1/chat` | `model`, `messages` (OpenAI message shape, images as `image_url` data URLs), `temperature`, `max_output_tokens`, `json_mode` or `response_format` with a strict JSON Schema, optional `thinking` | `output.content`, `truncated` |
| `/v1/decisions` | `model`, `state` (text), `questions` (by name) | `answers` (by the same names) |
| `/v1/rerank` | `model`, `query`, `documents`, `top_n` | `results[].index`, best first |

An error is an HTTP status of 400 or more with `{"error": {"code", "message"}}`; the codes `provider_error` and `model_unavailable` mean a model failed behind a working gateway.
`backend/src/gateway/v2/llm.py` is the whole client.

## Model billing

v2 makes model calls on a caller's behalf (page-state checks, routing, listing groups, OCR, rerank, structured fields), all through the LLM gateway at `GENERATIVE_GATEWAY_URL` ([Models](#models)), as project `search-gateway:<client id>`.
- **The caller's key:** a request carrying `X-Provider-Api-Key` (the caller's own OpenRouter key) has every model call it causes billed to that key.
  The gateway forwards it to the LLM gateway on `/v1/chat`, `/v1/decisions` and `/v1/rerank`, which bill it in place of the gateway's own key.
  Without it, the calls are billed to the gateway's key.
- **Where it applies:** `/v2/search`, `/v2/extract`, `/v2/monitor`, `/v2/discover` and `/v2/jobs`; `/v2/resolve` and the snapshot endpoints make no model calls.
- **Never kept:** the key is held for the request only, never logged, stored or returned.
  Logs, responses and job views carry its label instead: `caller:<first 10 hex of its SHA-256>`, or `gateway`.
  - `cost.llm_billed_to` on a response with model calls;
  - `client.model_billing` in `GET /v2/health`, which tells an app whether its key arrives;
  - `billed_to` on each `v2_llm` log record, and `llm_billed_to` on each request's record.
- **Jobs:** a job submitted with the key keeps it in the gateway's memory until the job ends, never in its database ([`11_V2_JOBS.md`](11_V2_JOBS.md#the-callers-provider-key)).
- **Shared answers:** results cached with a page (field answers, page checks) are reused by any later request for the same page and question at no model cost, whoever's key paid for them.
- An invalid header (not one printable token, or over 512 characters) is a `400 invalid_provider_key`.

## Search

### Request

```json
{
  "query": "string, 1-2000 chars",
  "kind": "auto | web | news | academic (default auto)",
  "max_results": 10,
  "include_domains": ["example.org"],
  "exclude_domains": ["spam.example"],
  "freshness_days": 14,
  "lang": "en",
  "country": "us",
  "purpose": "overrides the client's configured purpose for routing",
  "route": true,
  "force": false,
  "providers": ["keenable", "brave"],
  "merge": false,
  "page_dates": false,
  "stream": null,
  "since": null,
  "only_new": false,
  "use_proxy": null
}
```

- `stream`, `since` and `only_new` mark each result `new` or seen in a named stream ([seen streams](09_V2_DISCOVERY.md#seen-streams)); the response then carries `stream` with the cursor for the next call.

- `page_dates: true` dates the results the engine left undated from their pages, then applies `freshness_days` to those dates too (see [Dates in search results](#dates-in-search-results)).

### Routing

1. **Explicit:** a `providers` list or a `kind` other than `auto` is used as given.
2. **Site scope:** a `site:` operator or `include_domains` routes to web search without a model call.
3. **Intent model:** otherwise `typesafe/jev-1.13` classifies the query as `news`, `entity_fact`, `directory`, `gov`, `academic` or `unanswerable`, given the calling app's purpose.
   - With the purpose it agreed with hand labels on 91% of production queries; without it, 66% (E4).
   - `news` routes to the news chain, `academic` to the academic chain, everything else to web.
4. **Unanswerable queries** (questions missing their subject, such as "What is the scope of the Phase 1 expansion?") are rejected with `422 unanswerable_query` when the model's probability is at least `V2_UNANSWERABLE_MIN_P` (0.7).
   - `force: true` searches anyway and adds the warning `router_judged_query_unanswerable`.
5. **Model unavailable:** routing falls back to web search and reports `route.model_error`.

### Provider chains

| Kind | Chain (first provider that returns results wins) |
|---|---|
| web | `keenable`, `brave`, `tavily`, `duckduckgo`, `jina` |
| news | `keenable`, `gnews`, `newsapi`, `brave`, `duckduckgo` |
| academic | `openalex`, `semantic_scholar`, `arxiv`, `keenable` |

- **Google CSE is never used by v2;** it cannot be configured into a chain or requested in `providers`.
- **Keenable** is the primary engine (E1: 118% of Brave's relevance and 174% of Google CSE's).
  - A single `site:` or `include_domains` entry becomes Keenable's `site` parameter; several are searched one site at a time (at most 8) and interleaved by rank.
  - `freshness_days` becomes `published_after`; windows of 180 days or more are back-filled without the filter when fewer than five results return.
- **Brave** is a fallback, held to the shared monthly cap, and receives a valid `freshness` value (`pd`, `pw`, `pm`, `py` or a date range).
  It does not get `include_domains`; the domain filter is applied to its results.
- **DuckDuckGo** (the `ddgs` metasearch package, Yahoo's web results first) gets the filters in the query.
  - `include_domains` becomes one group, `(query) (site:a OR site:b)`, and `exclude_domains` becomes `-site:x`; a query that names its own sites keeps them.
  - `freshness_days` becomes the narrowest of day, week, month or year that covers it, and the exact window is enforced on dated results.
  - Until 2026-10-25 it got none of these, so a domain-scoped search ran across the whole web and the domain filter discarded what came back.
  - News searches use its web engines too: ddgs' news engines answered 403 or nothing parsable from the server, and recovered 27 of the 65 pages below against 34 for the web engines.
  - A dropped connection is retried once on a fresh client.
- **Tavily and Jina** are fallbacks only.
- **Lexical-miss fallback:** for a site-scoped search answered by Keenable, when none of the results mention the query's distinctive terms (quoted phrases, capitalized or alphanumeric tokens), Brave and then DuckDuckGo are consulted, and the first one's matching results are ranked first.
  - This is the one shape where Brave still beat Keenable: rare exact terms on hospital sites.
  - The response reports `fallback: "lexical_miss"`.
  - When neither finds a match (refused, out of quota, or no result naming the terms), Keenable's results are returned with the warning `lexical_miss_unrepaired:<engine>_<status or no_match>,...`.
    A search for one solicitation number had come back as ten neighbouring notices with no warning while Brave was out of quota.
  - Every result of such a search carries `term_match`: whether its title, snippet or URL mentions one of the terms.
- **Filters are enforced on every engine's results:** domain scope, exclusions, and freshness (for engines without native freshness support), plus de-duplication across `www.` and trailing-slash variants.
- **Keenable's addresses are normalized:** its results drop `www.` and a trailing slash (`https://example.com/blog/x` for `https://www.example.com/blog/x/`), and the site usually redirects them.
  When a merged engine returns the same page, the result carries that engine's address, as the site writes it.
  A result only Keenable returned keeps its form, so an app matching results to pages it stores compares addresses without scheme, `www.` and trailing slash, as the gateway's de-duplication does.

### Merged search

`merge: true` asks several engines at once and fuses their rankings, instead of stopping at the first engine with results.
It is for recall-first searches such as saved searches and monitoring, where a page any engine knows should not be missed.
- **Engines:** the kind's merge set, or exactly the `providers` list when one is given.

  | Kind | Merge set (`V2_*_MERGE_ENGINES`) |
  |---|---|
  | web | `keenable`, `duckduckgo` |
  | news | `keenable`, `duckduckgo` |
  | academic | `openalex`, `semantic_scholar`, `arxiv` |

  The sets hold only free or flat-rate engines, because every call is spent.
  NewsAPI is left out: its free plan forbids AI use of its results, and it added 2 of the 65 pages below.
- **Why:** the engines' indexes barely overlap.
  Replaying one app's 16 saved searches on 2026-10-25, the default answer returned 20 of the 65 pages its review had kept from v1, and DuckDuckGo alone returned 24, 15 of them pages the default answer missed.
- **Fusion:** reciprocal rank fusion (a page scores the sum of `1 / (60 + rank)` over the engines returning it), so a page several engines agree on rises and every engine's best results come before any engine's tail; ties keep merge-set order.
  Filters are enforced on each engine's results before fusion, and `max_results` applies per engine: the answer is the union of each engine's top `max_results`, so it never holds less than one engine's own answer.
- **In production** on 2026-10-25, the same 16 searches merged at 20 results returned 35 of the 65 kept pages (the default answer: 20), at no cost and about 0.55 seconds a search.
  After the DuckDuckGo fixes the same replay returned 34; two runs differ by a page or two, because DuckDuckGo's answers vary.
  The app's first merged run over 20 saved searches returned 479 results (114 from DuckDuckGo) and 177 new findings, of which its review kept 51, 18 of them found by DuckDuckGo alone; the unmerged run before it kept 44.
  Merged searches took a median of 0.79 seconds and 1.86 at the 90th percentile, against 0.36 seconds unmerged.
- **Each result** carries `found_by`, the engines that returned it; `source` is the engine whose record is used, with a missing title, snippet or date filled from another.
- **The response** reports `provider: "merge"` and `merged`, the engines whose results were fused.
  A failed engine adds `merge_engine_failed:<engine>_<status>` and the others still answer.
  An engine refused by its per-second limit is asked again after up to 3 seconds, so a burst of saved searches does not quietly drop it.
- **When no merge engine has results,** the rest of the kind's chain answers as usual (`fallback: "chain"`); with `providers` there is no chain behind the list.
- The lexical-miss check applies when Keenable is among the merged engines.

### Response

```json
{
  "success": true,
  "request_id": "uuid",
  "api_version": "v2",
  "query": "...",
  "kind": "web",
  "route": {"kind": "web", "source": "model", "intent": "gov", "confidence": 0.78},
  "provider": "keenable",
  "fallback": null,
  "results": [
    {"url": "...", "title": "...", "snippet": "...", "published_at": "...", "source": "keenable", "site": "example.org", "rank": 1}
  ],
  "count": 5,
  "routing": [{"provider": "keenable", "op": "search:web", "status": "200", "ms": 410, "results": 5}],
  "cost": {"usd": 0.00002, "provider_usd": 0.0, "llm_usd": 0.00002, "llm_calls": 1, "provider_units": {"keenable": 1.0}},
  "latency_ms": 560
}
```

- `route.source` is `providers`, `request`, `site_scope`, `model` or `default`.
- `provider` is the engine that answered, or `merge` for a [merged search](#merged-search), which also carries `merged`.
- `fallback` is `null`, `chain` (an earlier provider failed or returned nothing) or `lexical_miss`.
- `date_source` on a result is `provider` (the engine's date) or `page` (read from the page with `page_dates`); a `page` result also carries `dates`.

### Dates in search results

- With `page_dates: true`, results without an engine date are fetched with the static tier only (through the page cache, accepting copies up to a day old, 15 seconds per page) and dated with the [extraction date rules](#dates).
  - No Keenable credit, browser render, paid reader or model call is spent on it.
- With `freshness_days`, results whose page date is older than the window are dropped (`page_dates_dropped_stale:<n>` warning); results that stay undated are kept (`page_dates_unknown:<n>`).
- Live on 2026-10-24, eight DuckDuckGo results (which carry no dates) were dated or dropped in 3.4 seconds.

### Errors

| Status | `error.code` | Meaning |
|---|---|---|
| 400 | `invalid_providers` | `providers` names a provider outside the v2 chains |
| 422 | `unanswerable_query` | The router judged the query not self-contained; `error.route` carries the verdict |
| 429 | `providers_rate_limited` | Every provider in the chain refused on quota or rate limit; `Retry-After` is set when known |
| 502 | `all_providers_failed` | No provider answered; `error.providers` lists each failure |

An empty result set from a provider that answered is `200` with `count: 0`, never an error.

## Extraction

### Request

```json
{
  "urls": ["https://..."],
  "mode": "auto | article | full | compact (default auto)",
  "format": "markdown | text (default markdown)",
  "render": "auto | never | always (default auto)",
  "max_age_s": null,
  "gate": "auto | always | off (default auto)",
  "paid_fallback": null,
  "max_chars": null,
  "purpose": null,
  "ocr": true,
  "respect_robots": false,
  "use_proxy": null,
  "follow_attachments": 0,
  "attachment_match": null,
  "schema": null,
  "instructions": null,
  "schema_model": null,
  "archive": false,
  "archive_days": null
}
```

- `urls`: 1 to 20 `http(s)` URLs; duplicates (by cache key) are fetched once.
- `follow_attachments` (0 to 10) also extracts the first N documents each HTML page links to, optionally only those whose URL or link text matches `attachment_match` ([Attachments](#attachments)).
- `schema` (a JSON Schema object), with optional `instructions` and `schema_model`, answers those fields from each `ok` page under `data`, every value backed by a quote checked against the page, and each quote by the passage of `content` it was found in, with its offsets ([`10_V2_FIELDS.md`](10_V2_FIELDS.md#passages)).
  `field_evidence: true` also gives each list item field its own evidence, the passage its value is written in ([field evidence](10_V2_FIELDS.md#field-evidence)).
- `archive: true` keeps each `ok` page in the client's history when its content changed, for `archive_days` (default 90) after the last request that saw it; the item's `snapshot` has the id ([`12_V2_SNAPSHOTS.md`](12_V2_SNAPSHOTS.md)).

### Fetch tiers

Each URL is resolved by the first tier that produces a usable page.

1. **Page cache:** a page fetched within the request's `max_age_s` (default `V2_CACHE_TTL_S`, 300 s) is reused.
   - An older copy from the static tier whose origin sent an `ETag` or `Last-Modified` is revalidated with a conditional GET (`If-None-Match`, `If-Modified-Since`); a 304 serves the stored copy again, with `cache.revalidated: true`.
   - `max_age_s: 0` always asks the origin, conditionally when it can.
2. **Static fetch:** `curl_cffi` with its Chrome client profile, redirects followed manually with SSRF validation on every hop, one request at a time per host.
   - It succeeded on 111 of 134 production URLs, more than any browser configuration (E5).
3. **Blocked or failed pages:** Keenable's copy within the request's `max_age_s` (tier `keenable_index`), then Keenable's live fetch (`keenable_live`), then the browser (`headless_playwright`, with the document's HTTP status recorded).
   - **Keenable's copy honours the caller's `max_age_s`** (`POST /v1/fetch` with `retrieval.max_age_hours`, `extract.py` `_keenable_index`).
     The bound is `max_age_s` in whole hours rounded up (3601 s is 2 h), `0` stays `0` (a live read), at most 720 h.
     Keenable serves its indexed copy when it is younger than the bound and otherwise reads the page live.
     A request without `max_age_s` sends no bound and gets any usable indexed copy, whatever its age.
     Until 2026-12-08 no bound was sent (the deprecated `GET /v1/fetch` refuses one), and 4,587 items in 30 days were answered with copies of any age, most of them to callers asking for 0 to 6 hours.
   - **A copy within the bound** carries `cache.age_max_s`, the bound in seconds; `cache.age_s` is `0` when Keenable read the page live for this request and `null` when the indexed copy's age is unknown.
   - **When the bounded read fails, stalls or comes back thin after reading live,** the indexed copy of any age is read (`max_age_hours: -1`, never a second live read) and served without `age_max_s`, the answer an unbounded read gave.
     Of 16 pages Keenable had answered, 4 failed live at their callers' bounds (unreachable, paywalled, no text) and all 4 had an indexed copy (2026-12-08).
     A copy Keenable itself marks `stale` (an older copy, returned because its fresh read failed) is served the same way, without another read.
     A thin indexed copy within the bound is the latest copy Keenable holds, so the live fetch is tried instead.
   - **The page is never read live twice:** the live fetch is skipped when the bounded read already read the page live or tried to.
   - **The tier stays `keenable_index` whichever way Keenable served the bounded read**; the attempt's `read` says (`live` or `index`, from Keenable's billing SKU).
     An app comparing an item's tier with the previous read's (a change of rendering) never sees a change because Keenable refreshed its copy.
   - Each Keenable attempt records `max_age_hours` (the bound sent; `-1` for the any-age read; absent without one), `read`, and `stale: true` when Keenable served an older copy.
   - Live reads take longer than index lookups: 0.5 to 12 s for 12 of the 16 pages, 23 s for a paywalled page (index lookups take about 0.5 s); `fetch` and `fetch.live` cost one Keenable credit each.
   - **A page Keenable cannot read never opens its circuit breaker:** its page-level errors (`target_*`, `page_not_found`, `not_stored`, `content_not_extracted`) are about the site, and five in a row would otherwise close Keenable search to every client for 30 s; transport errors, timeouts, 5xx, 401, 402 and 429 still count.
   - The live fetch gives up after one 30 s timeout: it stalls on bot checks every time (Ballotpedia's AWS WAF challenge), and retries would run past the item deadline.
   - **The browser reads a page once its own data has arrived:** after the load event it waits until the page's XHR and fetch requests have been idle for 0.5 s, at most `V2_BROWSER_DATA_WAIT_MS` (5 s), and the attempt records `data_settled` (`false`: read at the cap, with requests still open).
     One manufacturer's product page asks its API for the product about a second after load; read at the load event, it was site chrome.
   - A rendering is read without its consent dialogs, which the page's scripts put into it: the root elements of the common consent platforms (OneTrust, Fides, Cookiebot, Usercentrics, Didomi, Quantcast, Sourcepoint, Osano and others, `CONSENT_IDS` and `CONSENT_CLASSES` in `content.py`) are removed, matched by id or class, never by a word like "cookie" that a page's own text uses.
     The Orlando Business Journal's article began with Fides' 150-word "Your Privacy Choices" notice.
     A static fetch is read as served.
   - The browser leaves the headers Chromium sets per request (`Accept`, `Accept-Encoding`, `Sec-Fetch-*`, `Upgrade-Insecure-Requests`) to Chromium.
     Until 2026-10-26 it forced a navigation's `Sec-Fetch-Mode: navigate` onto every request, and Chromium refused every script and stylesheet (`net::ERR_INVALID_ARGUMENT`, 26 to 67 per page on react.dev, Spectrum and three more sites): a browser rendering was the page without its JavaScript, the same text as the static fetch.
   - A page the static fetch reads as `ok` is not rendered unless the request asks (`render: "always"`): a page whose static HTML is its site's chrome, its content built by script, looks like a full page to the gate.
4. **JavaScript-only pages** (an empty application shell): the browser first, then Keenable; if all fail, the static text is returned with the warning `javascript_only_page`.
   - A page with neither a visible word nor a title is `error` with code `empty_page` instead, and is not cached: some product pages answer every client, a browser included, with HTTP 200 and an empty body, which an `ok` item would hand an app as the product's text.
   - **Script-encoded text** goes the same way: a page whose paragraphs arrive ROT47-encoded for its own script to decode (TownNews BLOX newspapers: `kAm...k^Am`) is read in the browser, which shows what the site's script reveals (the attempt's outcome is `encoded_text`).
     Given the static copy, a model "decodes" it into sentences the page never shows (one paper's purchase of laptops came back as 105, 205 and 305 laptops on three reads).
     A browser render that still shows encoded text (a metered paywall) is not used; if every tier fails, the static copy is returned with the warnings `javascript_only_page` and `encoded_text`.
     A static copy cached before this rule is fetched again once.
5. **Paid readers:** Tavily, then Jina, only after every local tier failed and when `paid_fallback` (default: the client's `allow_paid_fallback`, default true) allows it.
6. **Unreachable hosts:** a host that does not resolve or presents an invalid TLS certificate gets only Keenable's copy (within the request's `max_age_s`, as in tier 3); no live tier of the gateway's can read it.
   - A host that takes no connection from the gateway (refused, or no answer to the connection within the static tier's 20 s) is `host_unreachable`: Keenable's copy, Keenable's live fetch and the paid readers fetch from elsewhere and are tried; the browser, which connects from the same address, is not.
     One such host had come back only as `deadline_exceeded`, after Keenable's index lookups stalled on it.
7. **File-sharing links** (`gateway/v2/filehosts.py`): a Google Drive file, Google Docs, Sheets or Slides document, or Dropbox link is fetched by the static tier alone, at its file's download address (Drive's `uc?export=download`, a Docs `export`, Dropbox `dl=1`), and read as that PDF or office file.
   - The other tiers are never asked: each can only return the viewer page, whose chrome ("Download Ctrl+D", a thumbnail) had been returned as an `ok` page while the file went unread.
   - Drive's virus-scan confirmation for large files is followed once; a file that is not public ends at Google's sign-in as `blocked` with `sign_in_required`; a download that serves a page instead of the file is `error` with `file_unavailable`.
   - The attempt records `download_url`; the item keeps the sharing link as its `url`.
8. **Final answers without content:** an HTTP 404 or 410, or a page the gate judges `not_found`, ends the chain as `not_found`; Keenable is not asked for a copy of a removed page.
   - **A deep link redirected to its site's home page** (`/`, `/index.html`, `/home`, a locale root such as `/en-us`) is a soft 404: `not_found` with error and warning `redirected_to_home`, whatever the status.
     A curated `citi.com/rewards/thankyou-points/transfer-partners` landed on `citi.com/` and had been returned as an 11-word `ok` page.
     A Keenable copy whose URL is the home page is not used either.

A per-URL deadline (`V2_ITEM_DEADLINE_S`, 90 s) bounds the fetch tiers.
- When it expires, the item is the best answer the finished tiers gave (a `blocked` page, or JavaScript-only static text as `ok`), with the warning `deadline_exceeded`; only with no answer at all is it `error` with code `deadline_exceeded`, and `first_error` names the first tier's failure.
- The attempt cut off by the deadline is recorded with outcome `deadline_exceeded`.

### Page-state gate

- **Structural markers** decide clear blocks: Cloudflare challenge pages and `cf-mitigated`, Imperva, Akamai denials, DataDome, PerimeterX, AWS WAF's challenge and CAPTCHA (`window.gokuProps` with a `token.awswaf.com` script, or `x-amzn-waf-action`), challenge titles, and short 401/403/429/503 responses.
  - Every marker requires a short page, so an article that mentions "access denied" is never flagged.
  - AWS WAF's challenge comes with HTTP 202 and an empty page; before the marker, the model called Ballotpedia's `not_found` (2026-10-26).
- **HTTP 404 and 410** are `not_found`.
- **The decision model** (`typesafe/jev-1.13`, balanced accuracy 0.956 in E8) classifies pages under 400 main-content words or with error-like titles as `content`, `blocked` or `not_found`.
  - `gate: always` runs it on every page; `gate: off` never does.
  - A page with no visible text is judged by its `<noscript>` text; with neither that nor a title, the model is not asked (signal `no_text`) and the page goes the JavaScript-only route.
- **A copy cached as `not_found` whose body is a bot check the markers now recognize** is fetched again rather than served.
- **Any other status of 400 or more** is `blocked` (401, 403, 407, 429, 451) or `error`.
- **A 5xx is never `not_found`,** whatever its body says: a server error may be transient, and calling it `not_found` would report a false `gone` in monitoring.
  - It is `error` (or `blocked` for a challenge page), so the remaining tiers run.
- Substring matching on words such as "captcha" is never used; it flagged about half of real production pages (E5).

### Content modes

| Mode | Output |
|---|---|
| `article` | trafilatura main content with a header of title, date, author, schema.org product or event fields, and visible SKU/stock labels |
| `full` | The whole page as Markdown, without script, style, nav, header and footer (v1's output shape); when that comes out shorter than the page's own article, header, nav and footer are kept (some sites put their content inside them), and if it is still shorter, the article is used |
| `auto` | `article`, unless trafilatura kept under 20% of the full page's words (`low_kept_ratio`), or kept under 60% and the decision model doubts it holds the main content (`model_incomplete`) |
| `compact` | Boilerplate blocks dropped by `qwen3.7-flash`, original text of the kept blocks; falls back to `auto` with the warning `compact_unavailable` |

- **Pages streamed by React** (Suspense in React 18 and 19, so Next.js App Router pages among others) are put back together before any mode reads them.
  Such a page arrives with placeholders and "Loading..." fallbacks where content belongs and the finished pieces in hidden elements at its end, each with a small script (`$RS`, `$RC`) that a browser runs to move it into place.
  The static tier applies those instructions in the browser's order, so tables, sections and summaries come out where the page shows them (ThePointsGuy's transfer-partner table had come out as 53 fragments).
  The attempt records the counts (`"streamed": {"segments": 62, "boundaries": 16, "unresolved": 0}`), and the cache keeps the resolved HTML; a copy cached before this was fetched again in full.
- `auto` kept 98% of v1's fact recall at a third of its noise (E6).
- **The article keeps the story's own text** (`complete_article`, `body_closed_early` and the schema.org body in `content.py`, 2026-10-30).
  A replay put 140 stored articles through `article` mode and found 12 that lost body text; six still had it on the page, each dropped a different way.
  - Markup after an early `</body></html>` is read as body, as a browser reads it: Rocky Mountain Voice's theme closes the document after its menu and prints the story after it, and the article was 60 words of menu.
  - Prose that trafilatura dropped from the article's own container is put back in page order: a paragraph of 15 words or more ending as a sentence ends, not boilerplate ("sign up", "republished", an author's "can be reached at").
    The container is the smallest element holding the article's kept prose, or the `<article>` (or `itemprop="articleBody"`) element a few levels above it.
    Between the article's first and last kept paragraphs every such paragraph is taken; before and after them, up to the first line that is mostly a link and not a sentence (a teaser's headline), passing over headings and short lines.
    Elements whose id or class names the site around the article (related, newsletter, share, comments, author, bio, teaser and the like) are never taken; the page's body, main and article elements are never read as such ("one-sidebar" on EdTech's `<body>`).
    Recovered this way: EdTech's intro before its first subheading, Parry Sound's lead and its paragraphs that are links (a BLOX page), DotMed's lead and story kept as loose text in one div, and Illinois Policy's closing paragraphs inside a `<figure>`.
  - A story only in the page's schema.org data is the article: when a NewsArticle's `articleBody` is at least 80 words and half again as long as the article read from the HTML, plus 40 words, it is the article (Tampa Bay's page held 88 words of comment policy and e-Newspaper promotion).
  - On 300 pages of the cache, 25 articles changed: 1 by the early body close, 1 by `articleBody`, 23 by recovered paragraphs; the recovered paragraphs read as the page's own text but for one news aggregator's feed of other stories, whose article was that feed already.
  - The analysis takes 0.06 s a page at the median.
  - A fields answer is cached for its page and mode, so a page read before this keeps its answer until the page changes or the fields version does.
- `compact` is opt-in: it costs about $0.0007 a page and 10 to 45 seconds on large listing pages.
- Inline `data:` images are removed from every output.
- **PDFs** use PyMuPDF text; pages without a text layer are transcribed by `gemini-2.5-flash-lite` (at most `V2_OCR_MAX_PAGES` pages, about $0.0003 a page) when `ocr` is true.
- **Office documents and CSV** become Markdown (`content_mode: "document"`, [Documents](#documents)).
- **Provider Markdown** (Keenable, Tavily, Jina) is returned as the provider wrote it (`content_mode: "provider"`), converted to plain text for `format: text`, except in `article` mode.
  - **In `article` mode the article is chosen from the copy** (`markdown_article` in `content.py`, 2026-10-30), with the same header as an HTML page's article and `quality` holding `kept_ratio`, `article_words` and `full_words` (`content_mode: "article"`).
    Most of Keenable's copies are the article alone, but some are the whole page: 28/22 News' video page came as one paragraph of story and the summaries of 50 other videos.
    - The copy is read as blocks (paragraphs, headings, list items), and split where the page's other stories begin: at a heading that is a link, at two link list items in a row, at more than three link or boilerplate lines in a row, before the heading that is the page's title, and at another story's headline over its lead image (a heading of 8 to 24 words that is not a sentence, followed by an image; Gulf Business' copy held five whole articles one after another, as its page loads them on scrolling).
    - The article is the part that starts at the title heading, or else the one with the most prose weighted by how much of the title its first paragraphs hold; parts of the story split by a box of related links or by embeds are joined back.
    - It runs from its first prose block, with the sentences and lists just before it, to its last, with what follows up to the next link; images, links to other pages, teasers and boilerplate are left out, and links become their text.
    - A copy with no prose about its title (a video page whose largest prose is a privacy notice) has no article and is returned as Keenable wrote it, with `mode_not_applicable_to_provider_markdown`, as `full`, `auto` and `compact` modes are.
    - Against v2's own reading of the same 97 news pages (68 indexed copies, 29 live), it kept every story paragraph the copy held, left out the publisher notes, boilerplate and related links the HTML reading had kept, and cut a 1,958-word live copy of WPXI's page to its 116-word story.

### Item

```json
{
  "url": "https://...",
  "final_url": "https://...",
  "status": "ok | blocked | not_found | error",
  "http_status": 200,
  "tier": "static | browser | keenable_index | keenable_live | tavily | jina",
  "cache": {"hit": false, "age_s": 0, "age_max_s": 302400, "revalidated": false, "content_since": 1792857971},
  "attempts": [{"tier": "static", "http_status": 403, "outcome": "blocked", "ms": 512, "signals": ["cloudflare_challenge_page"]},
               {"tier": "keenable_index", "max_age_hours": 84, "read": "live", "outcome": "ok", "ms": 793}],
  "title": "...", "published_at": "2026-10-23T22:27:45Z", "modified_at": "2026-10-23T22:27:50Z",
  "dates": {"published": {"value": "2026-10-23T22:27:45Z", "source": "json_ld", "confidence": "high", "precision": "datetime"},
            "modified": {"value": "2026-10-23T22:27:50Z", "source": "meta", "confidence": "high", "precision": "datetime"}},
  "author": "...", "site_name": "...", "language": "en",
  "structured": {"product": {"name": "...", "sku": "...", "price": "1299.00", "currency": "USD", "availability": "InStock"},
                 "labels": {"h1": "...", "sku": "...", "stock": "in stock"}},
  "content_mode": "article | full | compact | pdf | document | xml | provider",
  "document": {"type": "xlsx", "sheets": [{"name": "Bids", "rows": 42}]},
  "attachments": [{"url": "https://.../rfp-26-04.pdf", "text": "RFP 26-04", "type": "pdf", "same_site": true, "item": {"status": "ok"}}],
  "data": {"values": {"due_date": "2026-11-03"},
           "evidence": {"due_date": {"quote": "Bids due Nov. 3", "verified": true, "source": "page",
                                     "passage": "Bids due **Nov. 3**", "offsets": [2210, 2228], "exact": true}},
           "missing": [], "source": "model", "fields_version": "f20", "cached": false},
  "snapshot": {"id": "snap_2e583ec7b77a459296672bfc", "taken_at": 1792865341, "new": true, "expires_at": 1800641341},
  "quality": {"kept_ratio": 0.62, "article_words": 640, "full_words": 1030, "gate": {"state": "content", "source": "default"},
              "complete_p": 0.91, "mode_reason": "kept_ratio"},
  "content_type": "text/markdown",
  "words": 640,
  "content": "...",
  "truncated": true,
  "pdf": {"pages": 12, "ocr_pages": [3]},
  "warnings": ["javascript_only_page"],
  "error": {"code": "blocked", "message": "every tier failed", "http_status": 403},
  "ms": 830
}
```

- `attempts` lists the tiers tried on a fetch; a cache hit has none, and a revalidated hit has the one conditional request (`outcome: "not_modified"`).
- `cache.age_s` is the time since the copy was fetched or last confirmed by a 304; `cache.content_since` is when its current content was first fetched, which stays put across 304s and across refetches that returned the same text.
- **A Keenable copy** (`keenable_index`, `keenable_live`) has `cache.age_s: 0` when Keenable read the page live for this request and `null` when the indexed copy's age is unknown.
  `cache.age_max_s` (seconds) is present only on a Keenable copy within the request's `max_age_s` (in whole hours, rounded up, so it can exceed `max_age_s` by under an hour); without it the copy can be of any age ([Fetch tiers](#fetch-tiers)).
  `/v2/monitor` items carry the same `cache`.
- `error.code` values: `blocked`, `error`, `fetch_failed`, `host_unresolvable` (DNS fails; only Keenable's indexed copy is tried), `tls_certificate_invalid`, `host_unreachable` (the host takes no connection from the gateway), `empty_page` (no tier read a word or a title), `url_not_allowed`, `ssrf_blocked`, `robots_disallowed`, `unsupported_content`, `document_unreadable`, `deadline_exceeded`, `internal_error` (a gateway bug: its log line, by `request_id`, carries the traceback).
- A feed or sitemap URL is returned as served (`content_mode: "xml"`, `content_type: "application/xml"`; gzipped sitemaps are unpacked); `/v2/discover` parses them.
- The response carries `items`, `count`, `summary` (items per status and cache hits), `cost` and `latency_ms`; it is `200` whenever the request is valid, and each item carries its own outcome.
- A request URL that is not http(s), does not parse ("https://[x]/", a port that is no number) or has no host is a `422`; a link, feed entry, sitemap entry, redirect or search result URL that does not parse is dropped, and a redirect to one ends the fetch with `bad_redirect`.

### Documents

| Type | Detected by | Output |
|---|---|---|
| `xlsx` | Content-Type, or a zip holding `xl/workbook.xml` | `## Sheet: <name>` and a Markdown table per sheet (cached values, dates as ISO) |
| `xls` | Content-Type, or OLE bytes and a `.xls` URL | The same, through xlrd |
| `csv`, `tsv` | Content-Type or URL extension (not HTML) | One Markdown table, delimiter sniffed |
| `docx` | Content-Type, or a zip holding `word/document.xml` | Headings, paragraphs, list items and tables in document order |

- The first non-empty row is the table header; empty rows and columns are dropped; pipes in cells are escaped.
- **Limits:** `V2_DOC_MAX_ROWS` (2,000) rows per sheet and 50 columns; a cut sheet is reported in `document.sheets[].truncated` and the warning `sheet_truncated:<name>`.
- `format: text` turns tables into tab-separated rows.
- The item carries `document` (`type`, plus `sheets` or `paragraphs` and `tables`), the document's own `title`, and dates from its metadata (`document_metadata`).
- **Refused, final:** legacy Word (`.doc`), PowerPoint, archives and other binary content are `unsupported_content`; a corrupt or encrypted file is `document_unreadable`. No other tier is tried for either.
- **Live, 2026-10-24:** EIA's state generation `.xls` and the Census county estimates `.csv` (3 MB) converted with the row cap; Finalsite and SchoolMessenger download links served PDFs.

### Attachments

- Every `ok` HTML item lists the documents the page links to, in page order, outside page chrome: `attachments: [{"url", "text", "type", "same_site"}]`, at most 50.
  - `type` is the file extension (`pdf`, `docx`, `xlsx`, `csv`, `pptx`, `rtf`, `odt`, `ods` ...).
  - Links without an extension count when they use a CMS document route: Finalsite `/fs/resource-manager/view/`, CivicPlus `/DocumentCenter/View/` and `/AgendaCenter/ViewFile/`, `UserFile.aspx?fileId=`, `DisplayFile.aspx`, `?download`. Their `type` comes from the link text ("Bid sheet (PDF)") or is `unknown`.
  - So do file-sharing links (Google Drive files, Google Docs, Sheets and Slides, Dropbox); a Docs link's `type` is its export (`docx`, `xlsx`, `pdf`), and following one reads the file, not its viewer.
- `follow_attachments: N` extracts the first N (those matching `attachment_match`, when given) with the same options and no browser, and nests each result under its attachment as `item`.
- **Live, 2026-10-24** on school-district bid pages: Moline (50 Finalsite links), Oceanside, ISD and Providence listed their bid documents, and the followed PDFs extracted; Oceanside's documents sit on a host that no longer resolves (`host_unresolvable`).

### Dates

Every `ok` item carries `published_at` and `modified_at` when known, and `dates` with each value's `source`, `confidence` (`high`, `medium`, `low`) and `precision` (`datetime`, `day`, `month`).

| Source | Confidence | Used for |
|---|---|---|
| `json_ld` | high | schema.org `datePublished`, `uploadDate`, `dateCreated`, `dateModified` on any type except events and offers |
| `meta`, `microdata` | high | `article:published_time`, `article:modified_time`, itemprop dates |
| `meta` | medium | Other publisher conventions: `parsely-pub-date`, `dc.date`, `citation_publication_date`, `og:updated_time` and similar |
| `time_element` | medium | `<time datetime>` marked as published or updated; the first unmarked one after the H1 is low |
| `url` | medium | A `/YYYY/MM/DD/` or `YYYY-MM-DD` path segment; month-only paths are low |
| `provider` | medium | The date Keenable or another reader reported, for provider Markdown |
| `pdf_metadata` | medium | A PDF's creation and modification dates |
| `htmldate` | low | trafilatura's whole-page heuristics |
| `text` | low | "Published ..." or "Updated 3 hours ago" near the top of the main text, resolved against when the content was fetched (`anchored: true`); a date without a year takes its most recent past occurrence |
| `http_last_modified` | low | Documents only; on HTML pages the header is usually the generation time, so it is never used |

- **Rules:**
  - Dates before 1995 or more than two days after the fetch are discarded.
  - A modified date earlier than the published date is discarded.
  - A published date confirmed by a second independent source is raised to `high` (`htmldate` never counts as independent, since it reads the same markup).
  - A modified date within ten minutes of the fetch, on a page published more than a day earlier, is a generation timestamp and is `low`.
- **Accuracy:** live on 2026-10-24, the published day matched Keenable's index date on 23 of 24 real articles (bond news, procurement notices, hospital news, card offers); all 18 `high` answers matched, and the one mismatch was `low`.
- The article header in `article` and `auto` output shows the chosen published date.

### Page cache

- **One row per URL** (`v2_page_cache`), keyed by the URL with lowercase scheme and host, no default port, no fragment and no tracking parameters (`utm_*`, `fbclid`, `gclid` and similar).
- **What is stored:** the HTML, PDF text or provider Markdown of `ok` and `not_found` pages, compressed, with the gate verdict, the origin's validators (`ETag`, `Last-Modified`) and a content hash.
  - The content hash is taken over the page's visible text, so markup churn (script nonces, ad slots) is not a change.
  - Model results computed from a page (completeness probability, compact output) are stored with it.
  - They survive a 304 and a refetch with the same content hash, and are dropped when the content changes, so an unchanged page never pays for the same model call twice.
- **Not stored:** Keenable copies (its storage terms are unpublished), and blocked or failed outcomes.
  - The gateway's own structured-fields answer for a Keenable copy is stored without the copy (`v2_derived_cache`), keyed by a hash of the text, title and publication date it was read from, so an unchanged copy is answered again with the same values and no model call.
    Re-asked on every read, the model worded 12 of a Spectrum product's fields differently on two identical copies a minute apart, which `/v2/monitor` reported as changes (2026-10-26).
  - These rows expire `V2_CACHE_RETENTION_S` after they were last used.
- **Freshness belongs to the caller:** each request says how old a copy it accepts (`max_age_s`); one fetch serves every caller inside its window (E11).
  - Requests without `max_age_s` get `V2_CACHE_TTL_S` (300 s), which only absorbs duplicate retries.
  - Keenable's copy honours the same `max_age_s`, and states the bound it met as `cache.age_max_s` ([Fetch tiers](#fetch-tiers)); without `max_age_s`, no bound is sent.
  - Nothing about freshness is configured per client in the gateway; an app sets its default once in the client library.
- **Revalidation:** live on 2026-10-24, 4 of 5 real pages with validators (docs.python.org, rfc-editor.org, github.com and a news site) answered 304 in 43 to 112 ms.
  - A server that ignores validators answers 200, and the refetch keeps the stored model results when the text is unchanged.
- **Retention and size:** rows older than `V2_CACHE_RETENTION_S` (7 days) are deleted hourly; above `V2_CACHE_MAX_BYTES` (256 MB) the least recently used rows are evicted to 90% of the cap.

## Monitoring

### Request

```json
{"urls": ["https://..."], "max_age_s": null, "include_content": false, "mode": "article | full (default article)",
 "format": "markdown", "render": "auto",
 "paid_fallback": null, "use_proxy": null, "schema": null, "instructions": null, "schema_model": null,
 "archive": false, "archive_days": null}
```

### Fields and fingerprint

- **With a `schema`:** the caller's fields, answered as in extraction ([`10_V2_FIELDS.md`](10_V2_FIELDS.md#monitoring)), with `fields.kind: "schema"` and each value's quote under `evidence`.
  - The answer is cached with the page, so an unchanged page is compared without a model call.
  - When the fields cannot be read (the model is unavailable), or only part of a long page was (`partial`), the observation is `unknown` with error `fields_unavailable` and the stored state is left alone.
  - The observation carries the `fields_version` that answered it, stored with the state.
    A new fields version reads every page again, and a value it reads differently on an unchanged page is a `changed` observation that also carries `fields_version_changed: {"from", "to"}`, so the caller can tell a corrected reading from a change on the page.
- **Product pages** (schema.org Product data or a visible `SKU:` label): `name`, `price`, `currency`, `availability`, `sku`, `stock`.
  - On one shop these matched the rendered page on 47 of 47 names, 46 of 47 prices, and every SKU and stock state (E7).
- **Other pages:** `title` and a hash of the main content (`content_hash`), plus `words` for information.
  - With `mode: "full"`, the hash covers the whole page without navigation, header and footer (images dropped, links reduced to their text), and `fields.scope` is `full`.
    Use it for listing pages: main-content extraction can leave out a listing's items, and a page of open opportunities lost one of its five that way, so a new one there would never read as a change.
    The full-mode hash covers the page's items in any order (`fields.hash: "items"`): its text split at blank lines and where a line starts a list item, heading or table row. LapCabby's DeskCabby listing shows the same products in a new order on most loads, which read as a change twice in eight minutes; a new, removed or edited item still changes it.
    Splitting at blank lines alone (`"blocks"`, deployed for an hour) still moved: each card's last line runs into the next card.
    An observation hashed another way (`"blocks"`, or in the page's order before, with no `fields.hash`) is compared with the page hashed that way, so a new method is never read as a change.
    `include_content` then returns the full-mode content, and a `schema` is answered from it.
  - State is kept per client and URL, so a URL watched in one mode and then the other reads as `changed` once.
- **Fingerprint:** a hash of the state and the fields, ignoring `words`.
- State is stored per client and URL (`v2_monitor_state`); clients never see each other's observations.

### Item

| Field | Values |
|---|---|
| `state` | `ok`, `gone` (HTTP 404/410 or a not-found page), `unknown` (blocked or failed: nothing observed) |
| `change` | `new` (first observation), `changed`, `unchanged`, `unknown` |
| `changed_fields` | Field names that differ, plus `state` when the page appeared or disappeared |
| `previous` | The prior state, fields, check time and (schema fields) `fields_version`, on `changed` and `unknown` |
| `fields`, `fingerprint`, `first_seen`, `last_changed` | The current observation |
| `fields_version`, `fields_version_changed` | With a `schema`: the fields version of this observation, and on a `changed` one whose previous observation had another version, `{"from", "to"}`; the response `summary` counts these as `changed_with_new_fields_version` |

- An `unknown` observation leaves the stored state untouched, so a temporary block never reads as a change.
- **Each rendering is compared with itself.** Each observation stores the tier it was read from, and the last observation of each rendering of the page (its own HTML, Keenable's copy, a paid reader's), since two renderings hash differently whatever the page did.
  A page without a `schema` read from another rendering than last time is compared with that rendering's own last observation (`previous` is that one, with its `tier`); the first time a rendering is read there is nothing to compare it with, and the observation is `unknown` with error `reading_changed`, once.
  B&H's bot check blocks some reads and not others, so its product page is read from its HTML one time and Keenable's copy the next, and read as `changed` though nothing on it had (2026-10-26).
  With a `schema`, the values are copied from the page whatever the rendering, and are compared with the previous observation as usual.
- `include_content: true` adds the page's title, content and content metadata (mode `auto`).
- The monitor uses the page cache: within the request's `max_age_s`, a repeat check costs no fetch, and past it a revalidated page costs one conditional request.

## Per-client settings

Apps state their settings on each request, normally through the client library's constructor; `client-overrides.yaml` under `clients.<client_id>.v2` holds fallbacks for requests that omit them:

| Key | Default | Request field that overrides it | Effect |
|---|---|---|---|
| `purpose` | none | `purpose` | What the app searches and extracts for; used by intent routing and compact mode |
| `route_queries` | true (`V2_ROUTE_QUERIES`) | `route` | Intent routing with the decision model |
| `allow_paid_fallback` | true | `paid_fallback` | Tavily and Jina after the local tiers fail |

How old a cached page an app accepts has no per-client setting: it is `max_age_s` on each request.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `KEENABLE_API_KEY` | none | Keenable search and fetch |
| `KEENABLE_SEARCH_MODE` | `realtime` | Keenable search mode (`pro` ranked the same in E2) |
| `GENERATIVE_GATEWAY_URL` | none | Address of the LLM gateway for decision and chat models ([Models](#models)); unset, every model-backed step is off |
| `V2_LLM_PROJECT_ID` | `search-gateway` | LLM gateway project; each call is billed to `<this>:<client id>`, so per-app v2 model spend shows in its usage summary |
| `V2_LLM_ENABLED` | true | Off: deterministic routing and gate only |
| `V2_GATE_MODEL`, `V2_ROUTER_MODEL` | `typesafe/jev-1.13` | Page-state and completeness gate; intent routing |
| `V2_BLOCKS_MODEL` | `openrouter/qwen/qwen3.7-flash` | Compact mode |
| `V2_OCR_MODEL` | `openrouter/google/gemini-2.5-flash-lite` | PDF pages without text |
| `V2_FIELDS_MODEL`, `V2_RERANK_MODEL`, `V2_FIELDS_THINKING` | `openrouter/google/gemini-2.5-flash-lite`, `cohere/rerank-4-fast`, none | Structured fields: the answering model, the passage reranker for long pages, the reasoning effort sent ([`10_V2_FIELDS.md`](10_V2_FIELDS.md#configuration)) |
| `V2_FIELDS_MAX_INPUT_CHARS`, `V2_FIELDS_LIST_CHUNK_CHARS`, `V2_FIELDS_MAX_CHUNKS`, `V2_FIELDS_CONCURRENCY`, `V2_FIELDS_MAX_OUTPUT_TOKENS` | 60000, 20000, 40, 4, 6000 | Structured fields: text per call (flat schemas), chunk size and chunks per page (list schemas), calls at once, answer length |
| `V2_WEB_SEARCH_CHAIN`, `V2_NEWS_SEARCH_CHAIN`, `V2_ACADEMIC_SEARCH_CHAIN` | see Provider chains | Comma-separated provider order; `google_cse` is always removed |
| `V2_WEB_MERGE_ENGINES`, `V2_NEWS_MERGE_ENGINES`, `V2_ACADEMIC_MERGE_ENGINES` | see [Merged search](#merged-search) | Engines a `merge: true` search asks together |
| `V2_PAID_EXTRACT_CHAIN` | `tavily,jina` | Paid readers after the local tiers |
| `V2_BRAVE_FALLBACK` | true | Brave in default chains and the lexical-miss fallback |
| `V2_UNANSWERABLE_MIN_P` | 0.7 | Router confidence needed to reject a query |
| `V2_CACHE_TTL_S`, `V2_CACHE_RETENTION_S`, `V2_CACHE_MAX_BYTES` | 300, 604800, 268435456 | Page cache: `max_age_s` for requests without one, row retention, size cap |
| `V2_EXTRACT_CONCURRENCY`, `V2_PER_HOST_CONCURRENCY` | 4, 1 | URLs fetched at once per request; requests at once per host |
| `V2_FETCH_TIMEOUT_S`, `V2_MAX_REDIRECTS`, `V2_ITEM_DEADLINE_S` | 20, 8, 90 | Static fetch and per-URL limits |
| `V2_BROWSER_ENABLED`, `V2_BROWSER_TIMEOUT_MS` | true, 20000 | Browser tier |
| `V2_BROWSER_DATA_WAIT_MS` | 5000 | Longest wait after load for a rendered page's own data requests to settle (0: read at load) |
| `V2_KEPT_RATIO_THRESHOLD`, `V2_COMPLETENESS_CHECK_BELOW`, `V2_GATE_LONG_PAGE_WORDS` | 0.2, 0.6, 400 | Content-mode and gate thresholds |
| `V2_DECISION_TIMEOUT_S`, `V2_CHAT_TIMEOUT_S` | 8, 75 | Model call timeouts |
| `V2_DOC_MAX_ROWS` | 2000 | Rows kept per spreadsheet sheet or CSV |
| `V2_DISCOVER_FETCH_BUDGET` | 12 | Fetches per `/v2/discover` call in items mode (map mode: 20) |
| `V2_STREAM_IDLE_DAYS`, `V2_STREAM_ITEM_DAYS` | 90, 180 | Seen-stream retention |
| `V2_GNEWS_DAILY_DECODES`, `V2_GNEWS_INTERVAL_S` | 600, 1.0 | Google News decoding budget per UTC day, pause between signature pages |
| `V2_JOBS_*` | see [`11_V2_JOBS.md`](11_V2_JOBS.md#configuration) | Background-job workers, batch size, limits, deadline, retention, database path |
| `V2_SNAPSHOT*` | see [`12_V2_SNAPSHOTS.md`](12_V2_SNAPSHOTS.md#configuration) | Snapshot life, archive size and free-disk limits, largest body, database path |

## Failure modes

- **LLM gateway down or not configured:** five consecutive failures open a 60-second circuit; with no address configured no call is made.
  - Routing defaults to web, the gate keeps its structural and HTTP-status rules, `auto` uses the kept-ratio rule alone, `compact` falls back to `auto`, and PDF OCR is skipped.
  - Structured fields not already cached come back with `data.error` (fields answered from schema.org data still work), and monitoring with a schema reports `unknown`.
  - No request fails because a model call failed.
- **Keenable down or out of credits (402):** search falls through the chain; extraction skips to the browser and paid tiers.
- **Brave cap exhausted:** Brave is skipped with `status: "429"` in the routing trace.
- **Static fetch fails:** Keenable's index served pages that no local tier could read, in E5 and in the v2 live probe.
- **Cache write failure:** logged and ignored; the response is unaffected.

## Observability

- **Logs** (JSON, `component` field):
  - `v2_fetch` per static fetch (host, status, bytes, redirects, ms, whether it was conditional);
  - `v2_extract` per URL (status, tier, cache hit, content mode, tiers tried);
  - `v2_search` per request (route, provider, fallback, chain);
  - `v2_llm` per model call (route, model, purpose, ms, usd, error);
  - `v2_fields` per page answered (source, model, chunks, missing and rejected counts, error);
  - `v2_jobs` per job submission, batch and finish, with `job_id` also on the batches' own records;
  - `v2_snapshots` per new snapshot, refusal and maintenance pass;
  - `v2_store` cache maintenance.
- **Metrics:**
  - `gateway_requests_total`, `gateway_cost_usd_total` and `gateway_request_duration_seconds` with actions `v2:search`, `v2:extract` and `v2:monitor`;
  - `gateway_v2_items_total{action,status,tier,cache}`, with `cache` one of `hit`, `revalidated` or `miss`;
  - `gateway_v2_llm_usd_total{purpose}`;
  - `gateway_v2_jobs_total{kind,status}` and `gateway_v2_job_items_pending`.
- **Response headers:** `X-Request-Id` and `X-Api-Version: v2`.

## Migrating from v1

| v1 | v2 |
|---|---|
| `POST /v1/search` with `provider: "auto"` | `POST /v2/search`; drop `provider`; `filters.*` and `options.max_results` become top-level fields |
| `operation: "search:news"` | `kind: "news"` |
| `provider: "google_cse"` | Not available; Keenable answers `site:` searches better |
| `POST /v1/extract` with `provider: "headless_playwright"` | `POST /v2/extract`; the browser is used only when a page needs it (`render: "always"` forces it first) |
| `options.format` | `format` |
| A 404 page returned as content | `status: "not_found"` with `http_status: 404` |
| `options.cache_mode: "bypass"` | `max_age_s: 0` (asks the origin; a 304 still serves the stored copy) |
| Each app's own HTTP code, retries and HMAC signing | The client library ([`08_V2_CLIENT_LIBRARY.md`](08_V2_CLIENT_LIBRARY.md)) |
| Polling a page and diffing content | `POST /v2/monitor` (with `schema` for the fields an app cares about) |
| An app's own LLM prompt to pull fields out of extracted text | `schema` on `/v2/extract`: verified quotes, cached with the page |
| Client-side chunking loops, semaphores and long timeouts around big batches | `POST /v2/jobs`, or just `extract`/`monitor` in the client library, which uses a job above 100 URLs |
| An app's own archive of raw page HTML | `archive: true` on extract or monitor; `/v2/snapshots` to read, list and diff versions |
| `POST /v1/map`, `POST /v1/crawl` (Tavily) | `POST /v2/discover` with `mode: "map"`, then `/v2/extract` |
| An app's own RSS parsing, listing-page link scraping and "seen URLs" table | `POST /v2/discover` with `stream` and `since` |

## Implementation map

| File | Responsibility |
|---|---|
| `backend/src/gateway/v2/routes.py` | Endpoints: idempotent replays, budget checks, status codes, the job endpoints and the job runner's lifecycle |
| `backend/src/gateway/v2/ops.py` | The operations behind the endpoints (response bodies, logs, usage rows, metrics), shared with background jobs |
| `backend/src/gateway/v2/jobs.py` | Background jobs: their database, the fair-share worker pool, restarts, deadlines and retention ([`11_V2_JOBS.md`](11_V2_JOBS.md#implementation-map)) |
| `backend/src/gateway/v2/snapshots.py` | Snapshots: page history on change, shared bodies, reads, diffs, expiry ([`12_V2_SNAPSHOTS.md`](12_V2_SNAPSHOTS.md#implementation-map)) |
| `backend/src/gateway/v2/sidedb.py` | The separate SQLite files for jobs and snapshots |
| `backend/src/gateway/v2/search.py` | Routing, chains, filters, lexical-miss fallback |
| `backend/src/gateway/v2/extract.py` | Fetch tiers, cache use, content shaping |
| `backend/src/gateway/v2/fetcher.py` | `curl_cffi` static fetch with SSRF checks, caps and per-host limits |
| `backend/src/gateway/v2/detect.py` | Structural markers and the page-state and completeness questions |
| `backend/src/gateway/v2/content.py` | trafilatura, full-page Markdown, structured data, compact mode, PDFs |
| `backend/src/gateway/v2/dates.py` | Published and modified dates with source and confidence |
| `backend/src/gateway/v2/documents.py` | Excel, CSV and Word detection and conversion to Markdown |
| `backend/src/gateway/v2/fields.py` | Structured fields: schema checks, the answer schema, quote verification, coercion, long pages ([`10_V2_FIELDS.md`](10_V2_FIELDS.md#implementation-map)) |
| `backend/src/gateway/v2/discover.py`, `links.py`, `feeds.py`, `streams.py`, `gnews.py` | Discovery, seen streams and link resolution ([`09_V2_DISCOVERY.md`](09_V2_DISCOVERY.md#implementation-map)) |
| `backend/src/gateway/v2/monitor.py` | Fields, fingerprints and change classification |
| `backend/src/gateway/v2/store.py` | `v2_page_cache` (with validators, content hash, `content_since`) and `v2_monitor_state` tables |
| `backend/src/gateway/v2/providers.py` | Provider calls behind v1's gates |
| `backend/src/gateway/v2/llm.py` | LLM gateway client with a failure circuit and per-request spend ledger |
| `backend/src/gateway/v2/settings.py` | Environment settings and per-client `v2` blocks |
| `backend/src/gateway/adapters/keenable.py` | Keenable search and fetch adapter |
| `tests/test_v2.py`, `tests/v2_support.py` | v2 unit and endpoint tests; shared fakes and the `env` fixture |
| `tests/test_v2_dates.py` | Date sources, confidence rules, extract items and search `page_dates` |
| `tests/test_v2_documents.py` | Document detection and conversion, refusals, attachments and following them |
| `tests/test_v2_fields.py` | Structured fields: schemas, verification, coercion, long pages, retries, extract and monitor with caching |
| `tests/test_v2_jobs.py` | Background jobs: batches, paging, retries, validation, limits, cancel and delete, restarts, deadlines, fairness, budgets, the library path |
| `tests/test_v2_snapshots.py` | Snapshots: versions on change, rendering, history, diffs, isolation, shared bodies, expiry, limits, monitoring, documents, the library |
| `clients/python/` | The client library and its tests (`tests/test_v2_client.py`) |
