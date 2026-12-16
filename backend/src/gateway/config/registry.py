import logging
import os
from typing import Any, Dict, List, Tuple

from gateway.adapters.brave import BraveAdapter

logger = logging.getLogger(__name__)
from gateway.adapters.tavily import TavilyAdapter
from gateway.adapters.headless import HeadlessAdapter
try:
    from gateway.adapters.headless_playwright import PlaywrightHeadlessAdapter
except Exception:  # pragma: no cover
    PlaywrightHeadlessAdapter = None  # type: ignore

# Phase 1 adapters - no API keys required
from gateway.adapters.hackernews import HackerNewsAdapter
from gateway.adapters.lobsters import LobstersAdapter
from gateway.adapters.wikipedia import WikipediaAdapter

# DuckDuckGo requires ddgs package - optional
try:
    from gateway.adapters.duckduckgo import DuckDuckGoAdapter
except ImportError:  # pragma: no cover
    DuckDuckGoAdapter = None  # type: ignore

# Phase 2 adapters - premium extraction (API key optional/required)
from gateway.adapters.jina import JinaAdapter
from gateway.adapters.keenable import KeenableAdapter
from gateway.adapters.firecrawl import FirecrawlAdapter

# Phase 3 adapters - news aggregators (API key required)
from gateway.adapters.newsapi import NewsAPIAdapter
from gateway.adapters.gnews import GNewsAdapter
from gateway.adapters.google_cse import GoogleCSEAdapter

# Phase 4 adapters - academic (no/optional API keys)
from gateway.adapters.arxiv import ArxivAdapter
from gateway.adapters.semantic_scholar import SemanticScholarAdapter
from gateway.adapters.openalex import OpenAlexAdapter

# Phase 5 adapters - social
from gateway.adapters.github import GitHubAdapter
from gateway.adapters.reddit import RedditAdapter
from gateway.adapters.reddit_arctic import ArcticShiftAdapter
from gateway.adapters.reddit_composite import RedditCompositeAdapter
from gateway.adapters.reddit_rss import RedditRssAdapter
from gateway.adapters.lemmy import LemmyAdapter
from gateway.adapters.nitter import NitterAdapter
from gateway.adapters.x import XAdapter

# Phase 6 adapters - media
from gateway.adapters.youtube import YouTubeAdapter
from gateway.adapters.tmdb import TMDBAdapter
from gateway.adapters.omdb import OMDBAdapter
from gateway.adapters.musicbrainz import MusicBrainzAdapter
from gateway.adapters.podcastindex import PodcastIndexAdapter
from gateway.adapters.igdb import IGDBAdapter
from gateway.adapters.comicvine import ComicVineAdapter

# Additional adapters
from gateway.adapters.google_books import GoogleBooksAdapter
from gateway.adapters.unpaywall import UnpaywallAdapter

from gateway.config.config import ProviderCatalog
from gateway.util.local_modules import local_module


class ProviderRegistry:
    def __init__(self, catalog: ProviderCatalog):
        self.catalog = catalog
        self.adapters: Dict[str, Any] = {}
        self.reload()

    def reload(self):
        providers = self.catalog.get_providers()
        brave_cfg = self.catalog.effective_provider("brave")
        tavily_cfg = self.catalog.effective_provider("tavily")
        brave_key = os.environ.get((brave_cfg.get("env_keys", {}) or {}).get("api_key", "BRAVE_API_KEY"), None)
        brave_base_key = os.environ.get("BRAVE_BASE_API_KEY", None)
        tavily_key = os.environ.get((tavily_cfg.get("env_keys", {}) or {}).get("api_key", "TAVILY_API_KEY"), None)
        
        self.adapters = {
            "brave": BraveAdapter(brave_key, brave_base_key),
            "tavily": TavilyAdapter(tavily_key),
            "headless": HeadlessAdapter(),
        }
        
        # Phase 1 adapters - no API keys required
        self.adapters["hackernews"] = HackerNewsAdapter()
        self.adapters["lobsters"] = LobstersAdapter()
        self.adapters["wikipedia"] = WikipediaAdapter()
        
        # DuckDuckGo - requires ddgs package
        if DuckDuckGoAdapter is not None:
            try:
                self.adapters["duckduckgo"] = DuckDuckGoAdapter()
            except Exception:
                pass
        
        # Phase 2 adapters - premium extraction
        jina_key = os.environ.get("JINA_AI_API_KEY")
        firecrawl_key = os.environ.get("FIRECRAWL_API_KEY")
        
        self.adapters["jina"] = JinaAdapter(api_key=jina_key)
        # Keenable: the v2 primary search engine and an extraction fallback. Registered
        # without a key too, so /v2/health can report it as unconfigured.
        self.adapters["keenable"] = KeenableAdapter(api_key=os.environ.get("KEENABLE_API_KEY"))
        if firecrawl_key:
            self.adapters["firecrawl"] = FirecrawlAdapter(api_key=firecrawl_key)
        
        # Phase 3 adapters - news aggregators
        newsapi_key = os.environ.get("NEWSAPI_API_KEY")
        gnews_key = os.environ.get("GNEWS_API_KEY")
        google_api_key = os.environ.get("GOOGLE_SEARCH_API_KEY")
        google_engine_id = os.environ.get("GOOGLE_SEARCH_ENGINE_ID")
        
        if newsapi_key:
            self.adapters["newsapi"] = NewsAPIAdapter(api_key=newsapi_key)
        if gnews_key:
            self.adapters["gnews"] = GNewsAdapter(api_key=gnews_key)
        if google_api_key and google_engine_id:
            self.adapters["google_cse"] = GoogleCSEAdapter(
                api_key=google_api_key, 
                engine_id=google_engine_id
            )
        
        # Phase 4 adapters - academic
        self.adapters["arxiv"] = ArxivAdapter()
        self.adapters["openalex"] = OpenAlexAdapter()
        self.adapters["unpaywall"] = UnpaywallAdapter()
        s2_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        self.adapters["semantic_scholar"] = SemanticScholarAdapter(api_key=s2_key)
        
        # Phase 5 adapters - social
        # Reddit primary path = `auto` (the default since 2026-09-18): the Arctic
        # Shift archive for fidelity, reddit.com's anonymous Atom feeds for
        # freshness, routed per operation by health. See reddit_composite.py —
        # the archive is a community mirror that stalls silently (10h on
        # 2026-09-18) and the feeds are live but capped at 1 request/60s/IP, so
        # neither is sufficient alone.
        #
        # `arctic` and `rss` pin a single backend; `oauth` uses a registered Reddit
        # app (REDDIT_CLIENT_ID and the other REDDIT_* credentials).
        local_providers = local_module("providers")
        reddit_backend = os.environ.get("REDDIT_BACKEND", "auto").strip().lower()
        if reddit_backend == "oauth":
            self.adapters["reddit"] = RedditAdapter(
                client_id=os.environ.get("REDDIT_CLIENT_ID"),
                client_secret=os.environ.get("REDDIT_CLIENT_SECRET"),
                username=os.environ.get("REDDIT_USERNAME"),
                password=os.environ.get("REDDIT_PASSWORD"),
                user_agent=os.environ.get("REDDIT_USER_AGENT"),
            )
        elif local_providers is not None and reddit_backend in local_providers.REDDIT_BACKENDS:
            self.adapters["reddit"] = local_providers.REDDIT_BACKENDS[reddit_backend]()
        elif reddit_backend == "arctic":
            self.adapters["reddit"] = ArcticShiftAdapter(
                user_agent=os.environ.get("REDDIT_USER_AGENT"),
            )
        elif reddit_backend == "rss":
            self.adapters["reddit"] = RedditRssAdapter(
                user_agent=os.environ.get("REDDIT_USER_AGENT"),
            )
        else:
            if reddit_backend != "auto":
                logger.warning("unknown REDDIT_BACKEND, using auto", extra={"extra_fields": {
                    "component": "registry", "reddit_backend": reddit_backend}})
            self.adapters["reddit"] = RedditCompositeAdapter(
                user_agent=os.environ.get("REDDIT_USER_AGENT"),
            )
        self.adapters["lemmy"] = LemmyAdapter()
        self.adapters["nitter"] = NitterAdapter()
        # X: x.com's logged-out pages first, the official X API (daily budget in x.db) as the backstop.
        self.adapters["x"] = XAdapter(self.catalog.effective_provider("x"))
        if local_providers is not None:
            self.adapters.update(local_providers.adapters())
        # Support both GITHUB_ACCESS_TOKEN and GITHUB_TOKEN
        github_token = os.environ.get("GITHUB_ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.adapters["github"] = GitHubAdapter(token=github_token)
        
        # Phase 6 adapters - media
        youtube_key = os.environ.get("YOUTUBE_API_KEY")
        # Support both TMDB_API_KEY and TMDB_READ_ACCESS_TOKEN
        tmdb_key = os.environ.get("TMDB_API_KEY") or os.environ.get("TMDB_READ_ACCESS_TOKEN")
        omdb_key = os.environ.get("OMDB_API_KEY")
        google_books_key = os.environ.get("GOOGLE_BOOKS_API_KEY")
        podcast_key = os.environ.get("PODCASTINDEX_API_KEY")
        podcast_secret = os.environ.get("PODCASTINDEX_API_SECRET")
        twitch_client_id = os.environ.get("TWITCH_CLIENT_ID")
        twitch_client_secret = os.environ.get("TWITCH_CLIENT_SECRET")
        comicvine_key = os.environ.get("COMICVINE_API_KEY")
        mb_app_name = os.environ.get("MUSICBRAINZ_APP_NAME", "SearchGateway")
        mb_version = os.environ.get("MUSICBRAINZ_APP_VERSION", "1.0")
        mb_contact = os.environ.get("MUSICBRAINZ_CONTACT", "contact@example.com")
        
        self.adapters["musicbrainz"] = MusicBrainzAdapter(
            app_name=mb_app_name, 
            app_version=mb_version,
            contact=mb_contact
        )
        if youtube_key:
            self.adapters["youtube"] = YouTubeAdapter(api_key=youtube_key)
        if tmdb_key:
            self.adapters["tmdb"] = TMDBAdapter(api_key=tmdb_key)
        if omdb_key:
            self.adapters["omdb"] = OMDBAdapter(api_key=omdb_key)
        if google_books_key:
            self.adapters["google_books"] = GoogleBooksAdapter(api_key=google_books_key)
        if podcast_key and podcast_secret:
            self.adapters["podcastindex"] = PodcastIndexAdapter(
                api_key=podcast_key,
                api_secret=podcast_secret
            )
        if twitch_client_id and twitch_client_secret:
            self.adapters["igdb"] = IGDBAdapter(
                client_id=twitch_client_id,
                client_secret=twitch_client_secret
            )
        if comicvine_key:
            self.adapters["comicvine"] = ComicVineAdapter(api_key=comicvine_key)
        
        # Optional Playwright-backed adapter, feature-flagged
        if os.environ.get("HEADLESS_ENABLE_PLAYWRIGHT", "false").lower() in ("1", "true", "yes") and PlaywrightHeadlessAdapter is not None:
            try:
                self.adapters["headless_playwright"] = PlaywrightHeadlessAdapter()
            except Exception:
                pass

        # Nitter instances need JavaScript, so the adapter reads them through the
        # Playwright adapter when that is available; otherwise its raw-httpx fallback
        # fails loudly, so the operator sees the missing dependency.
        pw = self.adapters.get("headless_playwright")
        nit = self.adapters.get("nitter")
        if pw is not None and nit is not None and hasattr(nit, "set_renderer"):
            nit.set_renderer(_make_playwright_renderer(pw))
        elif nit is not None and hasattr(nit, "set_renderer"):
            logger.warning(
                "nitter adapter loaded without a Playwright renderer; "
                "Nitter instances need JavaScript, so calls will fail. "
                "Set HEADLESS_ENABLE_PLAYWRIGHT=true."
            )

        self._apply_proxy_config()

    def _apply_proxy_config(self) -> None:
        """Wire the optional egress proxy (VPN via gluetun) onto every adapter.

        GATEWAY_PROXY_URL points at an HTTP proxy that egresses through the VPN
        tunnel (e.g. ``http://gluetun:8888``). A provider routes through it
        either per-request (the request's ``use_proxy`` option) or by default
        when listed in GATEWAY_PROXY_PROVIDERS (comma-separated) or flagged
        ``use_proxy: true`` in the catalog. When GATEWAY_PROXY_URL is unset the
        proxy is disabled everywhere regardless of the per-provider defaults.
        """
        proxy_url = os.environ.get("GATEWAY_PROXY_URL") or None
        env_default = {
            p.strip().lower()
            for p in os.environ.get("GATEWAY_PROXY_PROVIDERS", "").split(",")
            if p.strip()
        }
        for pname, adapter in self.adapters.items():
            prov_cfg = self.catalog.effective_provider(pname) or {}
            use_default = bool(prov_cfg.get("use_proxy", False)) or (pname in env_default)
            cfg = getattr(adapter, "config", None)
            if cfg is not None:
                # BaseAdapter / NoAuthAdapter subclasses read AdapterConfig.
                cfg.proxy = proxy_url
                cfg.use_proxy_default = use_default
            # Standalone-client adapters (brave/tavily/headless) and the
            # Playwright adapter read these attributes instead.
            setattr(adapter, "_proxy_url", proxy_url)
            setattr(adapter, "_use_proxy_default", use_default)
        if proxy_url:
            routed = sorted(
                n for n, a in self.adapters.items()
                if getattr(a, "_use_proxy_default", False)
            )
            logger.info(
                "egress proxy enabled (%s); default-routed providers: %s "
                "(any provider can opt in per-request via use_proxy)",
                proxy_url, routed or "none",
            )


    def list_capabilities(self) -> List[Dict[str, Any]]:
        out = []
        providers = {name: self.catalog.effective_provider(name) for name in self.adapters.keys()}
        for name, adapter in self.adapters.items():
            cap = adapter.capabilities()
            prov_cfg = providers.get(name, {})
            entry = {
                "name": name,
                "display_name": prov_cfg.get("display_name", name),
                "dashboard_url": prov_cfg.get("dashboard_url"),
                "ops": cap.get("ops", []),
                "limits": prov_cfg.get("limits"),
                "units": prov_cfg.get("units"),
                "pricing_usd": prov_cfg.get("pricing_usd"),
                "active_plan": prov_cfg.get("active_plan"),
                "features": prov_cfg.get("features"),
                "pricing_last_refreshed_at": prov_cfg.get("pricing_last_refreshed_at"),
                "credits_per": prov_cfg.get("credits_per"),
                "filters": cap.get("filters_supported", []),
            }
            out.append(entry)
        return out

    def get(self, name: str):
        return self.adapters.get(name)


def _make_playwright_renderer(pw_adapter):
    """Build the (url) -> (html, status) callback the Nitter adapter expects.

    Bypasses the gateway's outer /v1/extract router (no double-billing,
    no recursive cache lookups) and calls the Playwright adapter directly.
    The wait selector list covers all Nitter response shapes we care about:
    profile pages, single tweets, search results, and error pages.
    """
    from gateway.models.models import ExtractRequestModel, ExtractOptions

    NITTER_WAIT_SELECTOR = ".profile-card, .timeline-item, .main-tweet, .error-panel"

    async def renderer(url: str) -> Tuple[str, int]:
        req = ExtractRequestModel(
            provider="headless_playwright",
            urls=[url],
            options=ExtractOptions(
                include_html=True,
                wait_until="domcontentloaded",
                wait_for_selector=NITTER_WAIT_SELECTOR,
                wait_for_timeout_ms=10000,
                timeout_ms=30000,
                cache_mode="bypass",
            ),
        )
        items = await pw_adapter.extract(req)
        if not items:
            return "", 503
        item = items[0]
        meta = getattr(item, "provider_meta", None) or {}
        html = meta.get("html") or ""
        # When wait_for_selector times out, the adapter still returns the
        # last DOM state — keep it so the parser can decide if it's usable
        # (e.g. Nitter sometimes serves a real page but without any of the
        # expected selectors when an account is suspended).
        if meta.get("error") and not html:
            return "", 503
        return html, 200

    return renderer
