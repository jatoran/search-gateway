"""
NewsAPI adapter for Search Gateway.

Access to news articles from 80,000+ sources.
- Top Headlines by country/category
- Everything search with date filtering
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, NewsArticle
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class NewsAPIAdapter(BaseAdapter):
    """
    NewsAPI adapter for news search.
    
    Supports:
    - search:news - Search all articles
    - fetch:headlines - Top headlines by country/category
    
    API Key: NEWSAPI_API_KEY (required)
    Free tier: 100 requests/day, 30-day lookback
    """
    
    name = "newsapi"
    base_url = "https://newsapi.org/v2"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:news", "fetch:headlines"],
            "filters_supported": ["country", "category", "sources", "domains", "from_date", "to_date", "lang"],
            "options_supported": ["max_results", "sort_by"],
        }
    
    def _auth_params(self) -> Dict[str, str]:
        """Get auth params (NewsAPI uses query param auth)."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="NEWSAPI_API_KEY not configured",
                provider=self.name
            )
        return {"apiKey": self.api_key}
    
    async def search(self, req: SearchRequestModel) -> List[NewsArticle]:
        """
        Search all news articles.
        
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
        params["pageSize"] = max_results
        
        # Sorting
        params["sortBy"] = "publishedAt"
        
        # Filters
        if req.filters:
            if req.filters.lang:
                params["language"] = req.filters.lang
            if hasattr(req.filters, 'from_date') and req.filters.from_date:
                params["from"] = req.filters.from_date
            if hasattr(req.filters, 'to_date') and req.filters.to_date:
                params["to"] = req.filters.to_date
            if req.filters.include_domains:
                params["domains"] = ",".join(req.filters.include_domains)
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/everything",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"NewsAPI search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("status") != "ok":
            raise ProviderError(
                status_code=400,
                message=f"NewsAPI error: {data.get('message', 'Unknown error')}",
                provider=self.name
            )
        
        items = []
        for article in data.get("articles", []):
            items.append(
                NewsArticle(
                    url=article.get("url"),
                    title=article.get("title"),
                    snippet=article.get("description"),
                    source=article.get("source", {}).get("name"),
                    published_at=article.get("publishedAt"),
                    image_url=article.get("urlToImage"),
                    author=article.get("author"),
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "newsapi-2025"},
                    provider_meta={
                        "content": article.get("content"),  # Truncated on free tier
                        "source_id": article.get("source", {}).get("id"),
                        "raw": article,
                    },
                )
            )
        
        return items
    
    async def fetch_headlines(
        self,
        country: str = "us",
        category: Optional[str] = None,
        sources: Optional[List[str]] = None,
        query: Optional[str] = None,
        max_results: int = 10,
    ) -> List[NewsArticle]:
        """
        Fetch top headlines.
        
        Args:
            country: 2-letter country code
            category: business, entertainment, health, science, sports, technology
            sources: Specific source IDs (mutually exclusive with country/category)
            query: Optional keyword filter
            max_results: Number of results
            
        Returns:
            List of NewsArticle
        """
        params = self._auth_params()
        params["pageSize"] = min(max_results, 100)
        
        if sources:
            params["sources"] = ",".join(sources)
        else:
            params["country"] = country
            if category:
                params["category"] = category
        
        if query:
            params["q"] = query
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/top-headlines",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"NewsAPI headlines failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("status") != "ok":
            raise ProviderError(
                status_code=400,
                message=f"NewsAPI error: {data.get('message', 'Unknown error')}",
                provider=self.name
            )
        
        items = []
        for article in data.get("articles", []):
            items.append(
                NewsArticle(
                    url=article.get("url"),
                    title=article.get("title"),
                    snippet=article.get("description"),
                    source=article.get("source", {}).get("name"),
                    published_at=article.get("publishedAt"),
                    image_url=article.get("urlToImage"),
                    author=article.get("author"),
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "newsapi-2025"},
                    provider_meta={"raw": article},
                )
            )
        
        return items
    
    async def get_sources(
        self,
        category: Optional[str] = None,
        language: Optional[str] = None,
        country: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get available news sources.
        
        Returns:
            List of source info dicts
        """
        params = self._auth_params()
        
        if category:
            params["category"] = category
        if language:
            params["language"] = language
        if country:
            params["country"] = country
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/top-headlines/sources",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"NewsAPI sources failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("status") != "ok":
            raise ProviderError(
                status_code=400,
                message=f"NewsAPI error: {data.get('message', 'Unknown error')}",
                provider=self.name
            )
        
        return data.get("sources", [])
