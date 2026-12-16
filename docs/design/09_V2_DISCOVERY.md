# v2 discovery, seen streams and link resolution

Three v2 features that replace what consumer apps built for themselves: finding the items a site lists, remembering which URLs an app has already been shown, and turning Google News links into publisher URLs.
In the 2026-10-24 survey, five apps parsed RSS themselves, four picked item links off listing pages, six kept their own "seen" tables, and two used the Tavily-only `/v1/map` and `/v1/crawl`.
Endpoints share v1's authentication, budgets and usage log ([`07_V2_API.md`](07_V2_API.md#shared-with-v1)).

## Discover: `POST /v2/discover`

### Request

```json
{
  "url": "https://news.example.com/",
  "mode": "items | map (default items)",
  "sources": ["feed", "page", "sitemap"],
  "max_items": 100,
  "match": "regular expression the item URLs must match",
  "same_site": true,
  "freshness_days": 30,
  "max_age_s": null,
  "max_fetches": null,
  "max_depth": 2,
  "crawl": true,
  "render": "auto",
  "model": "auto",
  "decode_google_news": false,
  "stream": "example-news",
  "since": 1792859443382,
  "only_new": false,
  "use_proxy": null
}
```

### Items mode

1. **The URL is fetched through the extraction pipeline**: page cache, conditional revalidation, then the browser or Keenable when the static fetch is blocked.
2. **A feed or sitemap URL is parsed directly.**
3. **An HTML listing page is read three ways**, in this order of trust:
   - **Feeds** it advertises with `<link rel="alternate">` (at most two; comment feeds are skipped), or WordPress's `<listing>/feed/` when it advertises none.
     - A section page (`/local/education`) often advertises the whole site's feed; when fewer than half of a feed's same-site items sit under the section's path, only those are kept (`site_wide_feed_filtered_to_section`).
   - **Its own links**, grouped by template (`backend/src/gateway/v2/links.py`).
     - Each link's group is its DOM signature: the tags and classes of four ancestors, digits removed.
     - Links in page chrome are dropped: `nav` and `aside`, page-level `header` and `footer` (not those inside an `article` or `main`, which hold item titles), navigation landmarks, and elements whose class or id has a chrome token (`nav`, `menu`, `footer`, `sidebar`, `breadcrumb`, `pagination`, `social`, `share`, `cookie`, `newsletter` ...).
     - Groups are scored on size, anchor-text length, one URL shape (`/news/{n}/{n}/{slug}`), items living under the listing's path, and URLs with dates, slugs or document extensions.
     - When two groups with different URL shapes score within 15% of each other, or the best is weak, a decision model (`jev-1.13`, about $0.00002) chooses among the top five groups or answers "none" (`model: "never"` turns this off).
     - A static page that yields no items is rendered in the browser once (`page_rendered_in_browser`).
     - Titles prefer the most descriptive anchor among the item's links ("Read More about X" becomes "X", comment counts are ignored); dates come from a `<time>` in the item's container or a dated URL.
   - **Sitemaps**, when `sources` names them, or for a site's home page that offers no feed or page items: `robots.txt` `Sitemap:` lines, else `/sitemap.xml` and `/sitemap_index.xml`; indexes are followed newest first, news and post sitemaps first, gzipped sitemaps included.
4. **Merging:** one item per URL (scheme, `www.`, trailing slash and tracking parameters ignored); a feed's title, date and summary win over the page's, which win over a sitemap's.
5. **Filtering and order:** `same_site` (feed items are always kept, since feeds may point elsewhere), `match`, and `freshness_days` (undated items are kept); items are newest first when at least half are dated, otherwise in source order; `max_items` truncates (`truncated:<n>`).

The items are the cards the page shows, whatever they link to.
A hub of categories lists its categories: a manufacturer's product-systems page gives its four category pages, and a category page gives its product cards, some of which link to a filtered listing (`standing-desks?tid=...`) rather than a product.
An app after one kind of page discovers each category page and keeps the items whose address has that kind's shape (`match`, or its own pattern).

### Map mode

- Sitemaps from `robots.txt` (or `/sitemap.xml`, `/sitemap_index.xml`, `/wp-sitemap.xml`, `/sitemap-index.xml`), followed through indexes within the fetch budget.
- When they give fewer than `max_items` URLs and `crawl` is true, same-site links are crawled breadth-first with the static tier, up to `max_depth`.
- It replaces the Tavily-only `/v1/map` and `/v1/crawl`; extracting the URLs is a separate `/v2/extract` call.

### Limits and cost

- **Fetch budget:** `max_fetches`, default `V2_DISCOVER_FETCH_BUDGET` (12) in items mode and 20 in map mode, at most 200; exhausting it adds `fetch_budget_exhausted`.
- Feeds, sitemaps and crawled pages use the static tier only (no Keenable credit, browser or paid reader); the listing page itself may use the browser or Keenable.
- Model spend is the page-state gate on short listing pages and the occasional group choice; the live probe of 2026-10-24 spent $0.00025 across eight listings.

### Response

```json
{
  "success": true, "url": "https://news.example.com/", "final_url": "https://news.example.com/", "mode": "items",
  "items": [{"url": "...", "title": "...", "published_at": "2026-10-23T14:02:00Z", "date_source": "feed",
             "source": "feed", "summary": "...", "first_seen_at": "2026-10-24T16:30:43.382Z", "new": true}],
  "count": 20,
  "sources": {"feed": {"feeds": [{"url": ".../feeds/news/", "title": "Example News - Latest", "items": 10}], "items": 10},
              "page": {"links": 173, "groups": 3, "verdict": "clear", "method": "template", "tier": "static", "items": 25},
              "fetch_budget": {"used": 2, "left": 10}},
  "stream": {"name": "example-news", "cursor": 1792859443421, "new": 3, "seen_before": 7, "tracked": 120},
  "warnings": ["truncated:10"],
  "cost": {"usd": 0.0}, "latency_ms": 2343
}
```

- `date_source`: `feed`, `sitemap_news`, `sitemap_lastmod`, `page_time` or `url`.
- `source`: `feed`, `page`, `sitemap` or `crawl`.
- `sources.page.verdict`: `clear`, `ambiguous`, `weak` or `none`; `method`: `template` or `model`.
- **Errors:** `422 not_a_listing` (a PDF, or XML that is neither a feed nor a sitemap); `502` with the page's `error` when the listing could not be fetched; `502 google_news_refused` when Google refuses the address.

### Accuracy (live, 2026-10-24)

- Listing pages: items were found on all seven news, finance and school-district sites tried; two went to the model, which picked the news list.
- One newspaper section renders its list with JavaScript; its feed is site-wide, so it is cut to the section.
- Map mode read 23,439 URLs from one magazine's sitemap index in 1.7 seconds, and crawled a site without a sitemap to 162 URLs within the 20-fetch budget.

## Seen streams

- **Purpose:** an app that runs the same search or discovery repeatedly gets each result marked new or seen, instead of keeping its own table of handled URLs.
- **Use:** pass `stream` (1 to 200 characters of `A-Z a-z 0-9 . _ : / -`) on `/v2/search` or `/v2/discover`.
  - Every result gets `first_seen_at` (when that URL first appeared in this stream) and `new`.
  - `new` means first seen after `since`, a cursor from an earlier response; without `since`, first seen in this call.
  - `only_new: true` returns only the new results.
  - The response's `stream.cursor` is this call's time in unix milliseconds.
- **Crash safety:** an app saves the cursor only after it has processed the results and passes the saved one next time.
  - A call whose results were lost is simply repeated with the old cursor, and the same items come back as new.
- **Identity:** the URL without scheme, `www.`, trailing slash, fragment and tracking parameters, so one article found through two engines counts once.
- **Per client:** streams are keyed by client id; clients never see each other's streams.
- **Retention:** a stream unused for `V2_STREAM_IDLE_DAYS` (90) is deleted with its items; items not seen for `V2_STREAM_ITEM_DAYS` (180) are pruned.
- **Endpoints:** `GET /v2/streams` lists the caller's streams with item counts; `DELETE /v2/streams/{name}` forgets one (`404` when unknown).

## Link resolution: `POST /v2/resolve`

```json
{"urls": ["https://news.google.com/rss/articles/CBMi...", "https://bit.ly/abc"]}
```

- **Google News links** become publisher URLs; other URLs (at most 20 per call) are fetched and their redirects followed.
- Each item has `url`, `resolved_url`, `method` (`google_news` or `redirect`) and, on failure, `error`; the response reports the Google News budget.
- A Google News link not decoded says why in `error`, and only the first says anything about the link:
  - `decode_failed`: the link's own failure (no signature on its page, an answer without its URL, a URL over 2,048 characters), now or within the last week, with the reason in `failure`; it is retried a week after;
  - `refused`: Google refused the address, and decoding is closed until the next UTC day;
  - `budget_spent`: the day's budget is used up;
  - `deferred`: over this call's 50 new links, or not reached because of a network or server error;
  - `not_an_article`: a Google News link with no article id.
- `/v2/discover` with `decode_google_news: true` decodes up to 25 new links per call the same way.
- Google News items keep their publisher in `publisher`, with the " - Publisher" suffix removed from the title, so an app can filter on headlines first and resolve only what it keeps.

### Google News decoding

- **Protocol:** the article's signature page (`data-n-a-sg`, `data-n-a-ts`), then one `batchexecute` call (RPC `Fbv4je`) for every signed link.
- **One budget for all apps:** `V2_GNEWS_DAILY_DECODES` signature pages per UTC day (600), signed one at a time `V2_GNEWS_INTERVAL_S` apart (1 s) and sent ten to a decode call, one decode at a time per process.
  Every app on the gateway decodes from one public address, and so does any app decoding on its own from the same network: two decoders with a budget each would ask Google for both.
  Ten to a call has run every day since 2026-10-10 with no refusal; a call carrying more was never tried.
  - Google refused an address after about 1,400 decodes in ten minutes in September 2026; refusals lasted at least twelve hours and cleared overnight.
  - The first refusal (HTTP 429 or a redirect to `/sorry/`), or a refused Google News feed fetch, closes decoding until the next UTC day.
- **Decoded links never change** and are kept in `v2_gnews`, so each link is paid for once across all apps; failures are retried after a week.
- `GET /v2/health` reports the day's budget under `google_news_decoding`.
- On 2026-10-24 the gateway's Google News requests were answered 503 "Sorry...", so decoding was first verified against scripted Google answers only.
  It was not the address: another client on the same address decoded 103 links that day with no refusal.
- **Live, 2026-10-27:** a Google News search feed read through `/v2/discover`, and its three links decoded through `/v2/resolve` to the publishers' URLs (EdTech Magazine, Tech Times, the Tallahassee Democrat) in 3.5 s, three of the day's budget.

## Storage

| Table | Holds | Expiry |
|---|---|---|
| `v2_streams`, `v2_stream_items` | Stream names; URL key, URL, first and last seen per stream | Idle streams 90 days; items 180 days |
| `v2_gnews` | Google News id to publisher URL, or a failure | Decodes kept; failures retried after 7 days |
| `v2_gnews_budget` | Signature pages used per UTC day, refusal time | One row per day |

## Observability

- Logs: `v2_discover` per request (mode, host, items, fetches, sources, status, ms, usd), `v2_streams` per observation and on maintenance, `v2_gnews` per decode batch and refusal.
- Usage rows: `v2:discover`, `v2:resolve`.

## Implementation map

| File | Responsibility |
|---|---|
| `backend/src/gateway/v2/discover.py` | Items and map modes, merging, filters, Google News decoding in discovery |
| `backend/src/gateway/v2/links.py` | Link extraction, chrome detection, template groups and scoring |
| `backend/src/gateway/v2/feeds.py` | Feed and sitemap detection, parsing, feed links, `robots.txt` sitemaps, gzip |
| `backend/src/gateway/v2/streams.py` | Seen streams |
| `backend/src/gateway/v2/gnews.py` | Google News decoding, budget, refusals, the decode store |
| `backend/src/gateway/v2/routes.py` | `/v2/discover`, `/v2/resolve`, `/v2/streams` |
| `tests/test_v2_discover.py` | Feeds, sitemaps, listing items, model choice, map, streams, Google News, resolve |
