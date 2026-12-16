"""
ComicVine adapter for Search Gateway.

Access to comic book database for characters, issues, and volumes.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class ComicVineAdapter(BaseAdapter):
    """
    ComicVine adapter for comic book search.
    
    Supports:
    - search:character - Search comic characters
    - search:issue - Search comic issues
    - search:volume - Search comic series/volumes
    - fetch:character - Get character details
    - fetch:issue - Get issue details
    
    API Key: COMICVINE_API_KEY (required)
    Free tier: Unlimited (rate-limited)
    """
    
    name = "comicvine"
    base_url = "https://comicvine.gamespot.com/api"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:character", "search:issue", "search:volume", "fetch:character", "fetch:issue"],
            "filters_supported": ["resources"],
            "options_supported": ["max_results", "page"],
        }
    
    def _check_key(self):
        """Verify API key is configured."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="COMICVINE_API_KEY not configured",
                provider=self.name
            )
    
    async def search(self, req: SearchRequestModel, resources: str = "character") -> List[SearchResult]:
        """
        Search comics database.
        
        Args:
            req: Search request with query
            resources: Resource type (character, issue, volume, story_arc, etc.)
            
        Returns:
            List of SearchResult with comic info
        """
        self._check_key()
        
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "api_key": self.api_key,
            "format": "json",
            "query": req.query,
            "resources": resources,
            "limit": max_results,
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/",
            params=params,
            headers={"User-Agent": "SearchGateway/1.0"},
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"ComicVine search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("error") != "OK":
            raise ProviderError(
                status_code=400,
                message=f"ComicVine error: {data.get('error')}",
                provider=self.name
            )
        
        return self._parse_results(data.get("results", []), resources)
    
    async def search_characters(self, req: SearchRequestModel) -> List[SearchResult]:
        """Search comic characters."""
        return await self.search(req, resources="character")
    
    async def search_issues(self, req: SearchRequestModel) -> List[SearchResult]:
        """Search comic issues."""
        return await self.search(req, resources="issue")
    
    async def search_volumes(self, req: SearchRequestModel) -> List[SearchResult]:
        """Search comic volumes/series."""
        return await self.search(req, resources="volume")
    
    async def fetch_character(self, character_id: int) -> Dict[str, Any]:
        """
        Fetch character details.
        
        Args:
            character_id: ComicVine character ID
            
        Returns:
            Character details dict
        """
        self._check_key()
        
        params = {
            "api_key": self.api_key,
            "format": "json",
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/character/4005-{character_id}/",
            params=params,
            headers={"User-Agent": "SearchGateway/1.0"},
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"ComicVine fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("error") != "OK":
            raise ProviderError(
                status_code=404,
                message=f"Character not found: {character_id}",
                provider=self.name
            )
        
        return data.get("results", {})
    
    async def fetch_issue(self, issue_id: int) -> Dict[str, Any]:
        """
        Fetch issue details.
        
        Args:
            issue_id: ComicVine issue ID
            
        Returns:
            Issue details dict
        """
        self._check_key()
        
        params = {
            "api_key": self.api_key,
            "format": "json",
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/issue/4000-{issue_id}/",
            params=params,
            headers={"User-Agent": "SearchGateway/1.0"},
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"ComicVine fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("error") != "OK":
            raise ProviderError(
                status_code=404,
                message=f"Issue not found: {issue_id}",
                provider=self.name
            )
        
        return data.get("results", {})
    
    def _parse_results(self, results: List[Dict[str, Any]], resource_type: str) -> List[SearchResult]:
        """Parse ComicVine results into SearchResult list."""
        items = []
        for item in results:
            # Skip if no name
            name = item.get("name") or item.get("volume", {}).get("name", "")
            if not name:
                continue
            
            # Build snippet
            snippet = item.get("deck") or item.get("description", "")[:500] if item.get("description") else ""
            
            # Get image
            image = item.get("image", {})
            thumbnail = image.get("medium_url") or image.get("small_url")
            
            # Determine result type
            result_type = resource_type
            if resource_type == "character":
                result_type = "character"
            elif resource_type == "issue":
                result_type = "issue"
                # For issues, add issue number to name
                if item.get("issue_number"):
                    name = f"{item.get('volume', {}).get('name', '')} #{item.get('issue_number')}"
            elif resource_type == "volume":
                result_type = "series"
            
            items.append(
                SearchResult(
                    url=item.get("site_detail_url"),
                    title=name,
                    snippet=snippet[:500] if snippet else "",
                    result_type=result_type,
                    source="ComicVine",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "comicvine-2025"},
                    provider_meta={
                        "id": item.get("id"),
                        "api_detail_url": item.get("api_detail_url"),
                        "publisher": item.get("publisher", {}).get("name") if item.get("publisher") else None,
                        "issue_number": item.get("issue_number"),
                        "cover_date": item.get("cover_date"),
                        "thumbnail": thumbnail,
                        "count_of_issues": item.get("count_of_issues"),
                        "aliases": item.get("aliases"),
                        "raw": item,
                    },
                )
            )
        
        return items
