# Search Gateway

Search Gateway is a self-hosted HTTP API that puts web search, page extraction and specialized content sources behind one set of endpoints.
Your applications send it a query or a URL, and it picks a provider, falls back to another when that one fails, caches the answer, and records what the call cost.

The provider keys live in the gateway, so an application needs only the gateway's address and a client name.
It is one FastAPI process with SQLite storage, plus an optional web dashboard.

## An example

```bash
curl -s http://localhost:7083/v2/search \
  -H "X-Client-Id: my-app" -H "Content-Type: application/json" \
  -d '{"query": "how do heat pumps work in cold climates", "max_results": 3}'
```

With no provider keys set, DuckDuckGo answers (shortened):

```json
{
  "success": true,
  "kind": "web",
  "provider": "duckduckgo",
  "results": [
    {
      "rank": 1,
      "title": "Can Heat Pumps Actually Work in Cold Climates?",
      "url": "https://www.consumerreports.org/heat-pumps/can-heat-pumps-actually-work-in-cold-climates-a4929629430/",
      "snippet": "Heat pumps can work almost anywhere if carefully chosen and properly installed. ...",
      "source": "duckduckgo"
    }
  ],
  "count": 3,
  "routing": [
    { "provider": "keenable", "status": "500", "error": "ProviderError: KEENABLE_API_KEY not configured" },
    { "provider": "duckduckgo", "status": "200", "ms": 2202, "results": 3 }
  ],
  "cost": { "usd": 0.0 }
}
```

`routing` shows which providers were tried and why each was passed over.

Reading a page works the same way:

```bash
curl -s http://localhost:7083/v2/extract \
  -H "X-Client-Id: my-app" -H "Content-Type: application/json" \
  -d '{"urls": ["https://en.wikipedia.org/wiki/Heat_pump"], "mode": "article"}'
```

```json
{
  "success": true,
  "items": [
    {
      "url": "https://en.wikipedia.org/wiki/Heat_pump",
      "status": "ok",
      "http_status": 200,
      "tier": "static",
      "title": "Heat pump",
      "language": "en",
      "modified_at": "2026-12-15T09:03:23Z",
      "content": "..."
    }
  ]
}
```

## What it does

- **Search** the web, news and academic papers, with provider fallbacks and an option to ask several engines at once and merge their rankings.
- **Extract** pages as Markdown or text, including JavaScript pages (through headless Chromium), PDFs, Word and Excel files.
- **Monitor** pages for changes, and keep a snapshot of each version.
- **Discover** the items a feed, sitemap or listing page lists, and remember which ones a client has already seen.
- **Run large batches** as background jobs.
- **Search specialized sources:** Reddit listings and threads, GitHub, Wikipedia, YouTube, films, books, music, podcasts and games.
- **Control use per client:** rate limits, daily budgets in USD, usage and cost history, circuit breakers per provider.

There are two sets of endpoints.
`/v2/*` is the one to start with for search and page reading; `/v1/*` reaches every provider and operation directly.

## Providers

| Kind | No key needed | Key needed |
|---|---|---|
| Web search | DuckDuckGo | Keenable, Brave, Tavily, Jina, Google Custom Search |
| Page reading | the gateway's own fetcher and browser | Keenable, Tavily, Jina, Firecrawl |
| News | DuckDuckGo, Hacker News | NewsAPI, GNews, Brave, Keenable |
| Academic | arXiv, OpenAlex, Semantic Scholar (a key raises its limit) | |
| Social and code | Reddit, Lemmy, X (a token adds a paid fallback), GitHub (a token raises its limit) | |
| Reference and media | Wikipedia, MusicBrainz | YouTube, TMDB, OMDB, Google Books, PodcastIndex, IGDB, ComicVine |

[`provider-catalog.yaml`](provider-catalog.yaml) lists each provider's operations, limits and prices.

## Install and run

### With Docker

Needs Docker with Compose 2.24 or newer.

```bash
git clone https://github.com/jatoran/search-gateway.git
cd search-gateway
cp env.example .env        # optional: add provider keys
docker compose up -d --build
```

- API: `http://localhost:7083`, with interactive documentation at `http://localhost:7083/docs`
- Dashboard: `http://localhost:4000`

### With Python

Needs Python 3.12 or newer.

```bash
git clone https://github.com/jatoran/search-gateway.git
cd search-gateway
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium            # optional: for pages that need a browser
cp env.example .env                    # optional: add provider keys
uvicorn app_server:app --port 7083
```

The dashboard runs separately with Node 20.9 or newer: `cd frontend && npm ci && npm run dev`, then open `http://localhost:4000`.

### Check it

```bash
curl -s http://localhost:7083/v2/health -H "X-Client-Id: my-app"
```

## Configuration

Settings are environment variables, read from `.env`.
[`env.example`](env.example) lists the ones you are likely to need, with placeholder values; every one is optional.

```bash
API_KEYS=my-app:choose-a-long-random-key
ADMIN_CLIENT_IDS=admin
BRAVE_API_KEY=your-brave-key
TAVILY_API_KEY=your-tavily-key
```

Two YAML files hold the rest:

- [`provider-catalog.yaml`](provider-catalog.yaml): each provider's plan, limits, prices and fallbacks.
  Set `active_plan` to the plan you are on, so limits and cost estimates match it.
- [`client-overrides.yaml`](client-overrides.yaml): budgets, rate limits and search purpose per client.

Put your own changes in `provider-catalog.local.yaml` and `client-overrides.local.yaml`.
They are merged over the shipped files key by key, so pulling an update never conflicts with them.

```yaml
# client-overrides.local.yaml
clients:
  my-app:
    budgets: { daily_usd: 1 }
    v2:
      purpose: "Follows battery storage news: launches, partnerships, prices and research."
```

To send some providers through a VPN, set the `MULLVAD_*` values and `GATEWAY_PROXY_URL` in `.env` and start the stack with `docker compose --profile vpn up -d`.

## From Python

The client library adds retries, request signing, idempotency and splitting of long URL lists:

```bash
pip install http://localhost:7083/v2/client/python/search_gateway_client-0.6.3.tar.gz
```

```python
from search_gateway_client import SearchGateway

gw = SearchGateway("my-app", base_url="http://localhost:7083", max_age_s=3600)
results = gw.search("grid battery projects", kind="news", freshness_days=30)["results"]
pages = gw.extract([r["url"] for r in results])["items"]
```

Any other language can use the HTTP API; the OpenAPI schema is at `/openapi.json`.

## Limits

- **It trusts its network by default.**
  A client listed in `API_KEYS` must send its key, but a client id that is not listed is accepted without one, and the usage endpoints are readable by anyone who can reach them.
  Run it on a private network or behind your own authentication, not on the open internet.
- **One process.**
  Storage is SQLite, and the gateway runs as a single worker.
- **Some sources are read from public web pages, not an official API.**
  DuckDuckGo, Reddit and X work this way, and they break or block requests when those sites change.
  Check each site's terms before you rely on one.
- **Costs are estimates** computed from the prices in `provider-catalog.yaml`, which you keep up to date.
- **Parts of v2 need an LLM gateway.**
  Answering a JSON Schema from a page, reading scanned PDFs and classifying queries call language models through a small HTTP API described in [Models](docs/design/07_V2_API.md#models).
  This repository does not include one, so you need a server with that API, or a small adapter in front of your own provider.
  Without one these steps are off, and search and extraction use fixed rules instead.
- **The VPN setup is written for Mullvad**, through [gluetun](https://github.com/qdm12/gluetun).

## Documentation

- [API guide](docs/API_USAGE.md): every endpoint, with examples
- [Design overview](docs/design/00_OVERVIEW.md): how it is built, with a document per subsystem
- [v2 API](docs/design/07_V2_API.md) and [Python client](clients/python/README.md)

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests backend/tests -q
```

The tests run offline and need no keys.
Those that parse captured X, Reddit and Nitter pages are skipped here, because the captures hold other people's posts and are not in this repository.

## License

[MIT](LICENSE)
