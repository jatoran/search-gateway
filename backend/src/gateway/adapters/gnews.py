"""
GNews adapter for Search Gateway.

Free news API with search and headline capabilities.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, NewsArticle
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class GNewsAdapter(BaseAdapter):
    """
    GNews adapter for news search.
    
    Supports:
    - search:news - Search articles
    - fetch:headlines - Top headlines by country/category
    
    API Key: GNEWS_API_KEY (required)
    Free tier: 100 requests/day
    """
    
    name = "gnews"
    base_url = "https://gnews.io/api/v4"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:news", "fetch:headlines"],
            "filters_supported": ["country", "category", "lang", "from_date", "to_date"],
            "options_supported": ["max_results", "in"],
        }
    
    def _auth_params(self) -> Dict[str, str]:
        """Get auth params."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="GNEWS_API_KEY not configured",
                provider=self.name
            )
        return {"apikey": self.api_key}
    
    async def search(self, req: SearchRequestModel) -> List[NewsArticle]:
        """
        Search news articles.
        
        Args:
            req: Search request with query
            
        Returns:
            List of NewsArticle
        """
        params = self._auth_params()
        params["q"] = req.query
        
        # Options
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        params["max"] = max_results
        
        # Filters
        if req.filters:
            if req.filters.lang:
                params["lang"] = req.filters.lang
            if hasattr(req.filters, 'from_date') and req.filters.from_date:
                params["from"] = req.filters.from_date
            if hasattr(req.filters, 'to_date') and req.filters.to_date:
                params["to"] = req.filters.to_date
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GNews search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_articles(data)
    
    async def fetch_headlines(
        self,
        country: str = "us",
        category: Optional[str] = None,
        lang: Optional[str] = None,
        max_results: int = 10,
    ) -> List[NewsArticle]:
        """
        Fetch top headlines.
        
        Args:
            country: 2-letter country code
            category: general, world, nation, business, technology, entertainment, sports, science, health
            lang: Language code
            max_results: Number of results
            
        Returns:
            List of NewsArticle
        """
        params = self._auth_params()
        params["country"] = country
        params["max"] = min(max_results, 100)
        
        if category:
            params["category"] = category
        if lang:
            params["lang"] = lang
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/top-headlines",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GNews headlines failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_articles(data)
    
    def _parse_articles(self, data: Dict[str, Any]) -> List[NewsArticle]:
        """Parse GNews API response into NewsArticle list."""
        items = []
        for article in data.get("articles", []):
            items.append(
                NewsArticle(
                    url=article.get("url"),
                    title=article.get("title"),
                    snippet=article.get("description"),
                    source=article.get("source", {}).get("name"),
                    published_at=article.get("publishedAt"),
                    image_url=article.get("image"),
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "gnews-2025"},
                    provider_meta={
                        "content": article.get("content"),
                        "source_url": article.get("source", {}).get("url"),
                        "raw": article,
                    },
                )
            )
        return items
