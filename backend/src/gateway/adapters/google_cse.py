"""
Google Custom Search Engine adapter for Search Gateway.

Provides web and image search through Google's CSE API.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class GoogleCSEAdapter(BaseAdapter):
    """
    Google Custom Search Engine adapter.
    
    Supports:
    - search:web - Web search
    - search:image - Image search
    
    Required env vars:
    - GOOGLE_SEARCH_API_KEY
    - GOOGLE_SEARCH_ENGINE_ID (cx)
    
    Free tier: 100 queries/day
    Paid: $5 per 1,000 queries
    """
    
    name = "google_cse"
    base_url = "https://www.googleapis.com/customsearch/v1"
    
    def __init__(
        self, 
        api_key: Optional[str] = None, 
        engine_id: Optional[str] = None,
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
        self.engine_id = engine_id
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:web", "search:image"],
            "filters_supported": ["site_search", "date_restrict", "file_type", "lang", "country", "safe"],
            "options_supported": ["max_results", "start", "exact_terms", "exclude_terms"],
        }
    
    def _base_params(self) -> Dict[str, str]:
        """Get base params with auth."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="GOOGLE_SEARCH_API_KEY not configured",
                provider=self.name
            )
        if not self.engine_id:
            raise ProviderError(
                status_code=401,
                message="GOOGLE_SEARCH_ENGINE_ID not configured",
                provider=self.name
            )
        return {
            "key": self.api_key,
            "cx": self.engine_id,
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Execute web search.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult
        """
        params = self._base_params()
        params["q"] = req.query
        
        # Options
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 10)  # Google CSE max 10 per request
        params["num"] = max_results
        
        # Filters
        if req.filters:
            if req.filters.lang:
                params["lr"] = f"lang_{req.filters.lang}"
            if req.filters.country:
                params["gl"] = req.filters.country
            if hasattr(req.filters, 'safe') and req.filters.safe:
                params["safe"] = "active"
            if hasattr(req.filters, 'site_search') and req.filters.site_search:
                params["siteSearch"] = req.filters.site_search
            if hasattr(req.filters, 'date_restrict') and req.filters.date_restrict:
                params["dateRestrict"] = req.filters.date_restrict
            if hasattr(req.filters, 'file_type') and req.filters.file_type:
                params["fileType"] = req.filters.file_type
        
        response = await self._request_with_retry(
            "GET",
            self.base_url,
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Google CSE search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if "error" in data:
            raise ProviderError(
                status_code=data["error"].get("code", 500),
                message=f"Google CSE error: {data['error'].get('message', 'Unknown error')}",
                provider=self.name
            )
        
        items = []
        for item in data.get("items", []):
            # Get image from pagemap if available
            image_url = None
            pagemap = item.get("pagemap", {})
            if pagemap.get("cse_image"):
                image_url = pagemap["cse_image"][0].get("src")
            
            items.append(
                SearchResult(
                    url=item.get("link"),
                    title=item.get("title"),
                    snippet=item.get("snippet"),
                    result_type="web",
                    source="google_cse",
                    rights={"cache_ok": False, "display_ok": True, "tos_version": "google-cse-2025"},
                    provider_meta={
                        "display_link": item.get("displayLink"),
                        "image_url": image_url,
                        "pagemap": pagemap,
                        "raw": item,
                    },
                )
            )
        
        return items
    
    async def search_images(
        self,
        query: str,
        max_results: int = 10,
        safe: str = "active",
    ) -> List[Dict[str, Any]]:
        """
        Search for images.
        
        Args:
            query: Search query
            max_results: Number of results (max 10 per request)
            safe: Safe search setting
            
        Returns:
            List of image result dicts
        """
        params = self._base_params()
        params["q"] = query
        params["num"] = min(max_results, 10)
        params["searchType"] = "image"
        params["safe"] = safe
        
        response = await self._request_with_retry(
            "GET",
            self.base_url,
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Google CSE image search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if "error" in data:
            raise ProviderError(
                status_code=data["error"].get("code", 500),
                message=f"Google CSE error: {data['error'].get('message', 'Unknown error')}",
                provider=self.name
            )
        
        items = []
        for item in data.get("items", []):
            image_info = item.get("image", {})
            items.append({
                "url": item.get("link"),
                "title": item.get("title"),
                "snippet": item.get("snippet"),
                "thumbnail_url": image_info.get("thumbnailLink"),
                "context_url": image_info.get("contextLink"),
                "width": image_info.get("width"),
                "height": image_info.get("height"),
                "raw": item,
            })
        
        return items
