"""
Wikipedia adapter for Search Gateway.

Uses the MediaWiki API for article search and content extraction.
No API key required - unlimited free access with proper User-Agent.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult, ExtractResult
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class WikipediaAdapter(NoAuthAdapter):
    """
    Wikipedia adapter using the MediaWiki API.
    
    Supports:
    - search:wiki - Search Wikipedia articles
    - extract:article - Get article content/extract
    - fetch:page - Get full page data
    
    No API key required but MUST include proper User-Agent.
    """
    
    name = "wikipedia"
    base_url = "https://en.wikipedia.org/w/api.php"
    user_agent = "SearchGateway/1.0 (contact@example.com)"
    
    def __init__(self, config: Optional[AdapterConfig] = None, lang: str = "en"):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.lang = lang
        self.base_url = f"https://{lang}.wikipedia.org/w/api.php"
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:wiki", "extract:article", "fetch:page"],
            "filters_supported": ["lang"],
            "options_supported": ["max_results", "extract_intro_only"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search Wikipedia articles.
        
        Args:
            req: Search request with query and options
            
        Returns:
            List of SearchResult objects
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 50)
        
        params = {
            "action": "query",
            "list": "search",
            "srsearch": req.query,
            "srlimit": max_results,
            "srprop": "snippet|titlesnippet|timestamp|wordcount",
            "format": "json",
            "origin": "*",
        }
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Wikipedia search failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        
        if "error" in data:
            raise ProviderError(
                status_code=400,
                message=f"Wikipedia API error: {data['error'].get('info', 'Unknown error')}",
                provider=self.name
            )
        
        items = []
        for result in data.get("query", {}).get("search", []):
            title = result.get("title", "")
            # Clean HTML from snippet
            snippet = result.get("snippet", "")
            snippet = snippet.replace('<span class="searchmatch">', '').replace('</span>', '')
            
            items.append(
                SearchResult(
                    url=f"https://{self.lang}.wikipedia.org/wiki/{title.replace(' ', '_')}",
                    title=title,
                    snippet=snippet,
                    result_type="wiki",
                    source="Wikipedia",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "cc-by-sa-4.0"},
                    provider_meta={
                        "pageid": result.get("pageid"),
                        "wordcount": result.get("wordcount"),
                        "timestamp": result.get("timestamp"),
                        "raw": result,
                    },
                )
            )
        
        return items
    
    async def extract_article(
        self, 
        title: str, 
        intro_only: bool = True,
        plaintext: bool = True,
    ) -> ExtractResult:
        """
        Extract article content.
        
        Args:
            title: Article title
            intro_only: Only extract intro section
            plaintext: Return plain text (vs HTML)
            
        Returns:
            ExtractResult object
        """
        params = {
            "action": "query",
            "titles": title,
            "prop": "extracts|info|pageprops",
            "inprop": "url",
            "format": "json",
            "origin": "*",
        }
        
        if intro_only:
            params["exintro"] = "true"
        if plaintext:
            params["explaintext"] = "true"
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Wikipedia extract failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        pages = data.get("query", {}).get("pages", {})
        
        if not pages:
            raise ProviderError(
                status_code=404,
                message=f"Article not found: {title}",
                provider=self.name
            )
        
        # Get first (and likely only) page
        page = next(iter(pages.values()))
        
        if page.get("missing"):
            raise ProviderError(
                status_code=404,
                message=f"Article not found: {title}",
                provider=self.name
            )
        
        return ExtractResult(
            url=page.get("fullurl", f"https://{self.lang}.wikipedia.org/wiki/{title.replace(' ', '_')}"),
            title=page.get("title", title),
            content=page.get("extract", ""),
            content_type="text/plain" if plaintext else "text/html",
            language=self.lang,
            rights={"cache_ok": True, "display_ok": True, "tos_version": "cc-by-sa-4.0"},
            provider_meta={
                "pageid": page.get("pageid"),
                "raw": page,
            },
        )
    
    async def fetch_page_data(self, title: str) -> Dict[str, Any]:
        """
        Fetch comprehensive page data including categories and links.
        
        Args:
            title: Article title
            
        Returns:
            Page data dict
        """
        params = {
            "action": "query",
            "titles": title,
            "prop": "info|categories|links|extracts|pageprops|images",
            "inprop": "url|protection",
            "cllimit": "50",
            "pllimit": "50",
            "imlimit": "20",
            "exintro": "true",
            "explaintext": "true",
            "format": "json",
            "origin": "*",
        }
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Wikipedia fetch failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        pages = data.get("query", {}).get("pages", {})
        
        if not pages:
            raise ProviderError(
                status_code=404,
                message=f"Page not found: {title}",
                provider=self.name
            )
        
        return next(iter(pages.values()))
    
    async def get_random_articles(self, count: int = 5) -> List[Dict[str, Any]]:
        """
        Get random article titles.
        
        Args:
            count: Number of random articles
            
        Returns:
            List of article info dicts
        """
        params = {
            "action": "query",
            "list": "random",
            "rnnamespace": "0",  # Main namespace only
            "rnlimit": min(count, 20),
            "format": "json",
            "origin": "*",
        }
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Wikipedia random failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        return data.get("query", {}).get("random", [])
