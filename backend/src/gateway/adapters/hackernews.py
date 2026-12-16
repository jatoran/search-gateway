"""
Hacker News adapter for Search Gateway.

Uses the Firebase API for story listings and Algolia for full-text search.
No API key required - unlimited free access.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, NewsArticle
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class HackerNewsAdapter(NoAuthAdapter):
    """
    Hacker News adapter using Firebase and Algolia APIs.
    
    Supports:
    - search:news - Full-text search via Algolia
    - fetch:story - Get story by ID (Firebase)
    - fetch:top - Get top stories
    - fetch:new - Get new stories
    - fetch:best - Get best stories
    
    No API key required. Be polite with request rate.
    """
    
    name = "hackernews"
    firebase_url = "https://hacker-news.firebaseio.com/v0"
    algolia_url = "https://hn.algolia.com/api/v1"
    user_agent = "SearchGateway/1.0"
    
    def __init__(self, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=10.0))
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:news", "fetch:story", "fetch:top", "fetch:new", "fetch:best"],
            "filters_supported": ["tags", "points_min", "created_after"],
            "options_supported": ["max_results", "sort"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[NewsArticle]:
        """
        Search HN stories using Algolia.
        
        Args:
            req: Search request with query and options
            
        Returns:
            List of NewsArticle objects
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "query": req.query,
            "tags": "story",  # Only stories, not comments
            "hitsPerPage": max_results,
        }
        
        # Add numeric filters if specified
        if req.filters:
            numeric_filters = []
            if hasattr(req.filters, 'points_min') and req.filters.points_min:
                numeric_filters.append(f"points>{req.filters.points_min}")
            if hasattr(req.filters, 'created_after') and req.filters.created_after:
                numeric_filters.append(f"created_at_i>{req.filters.created_after}")
            if numeric_filters:
                params["numericFilters"] = ",".join(numeric_filters)
        
        url = f"{self.algolia_url}/search"
        response = await self._request_with_retry(
            "GET", url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"HackerNews search failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for hit in data.get("hits", []):
            items.append(
                NewsArticle(
                    url=hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                    title=hit.get("title"),
                    snippet=hit.get("story_text") or hit.get("comment_text") or "",
                    source="Hacker News",
                    published_at=hit.get("created_at"),
                    author=hit.get("author"),
                    score=hit.get("points"),
                    provider_meta={
                        "objectID": hit.get("objectID"),
                        "num_comments": hit.get("num_comments"),
                        "raw": hit,
                    },
                )
            )
        
        return items
    
    async def fetch_top_stories(self, limit: int = 30) -> List[int]:
        """
        Fetch IDs of top stories.
        
        Args:
            limit: Maximum number of story IDs to return
            
        Returns:
            List of story IDs
        """
        url = f"{self.firebase_url}/topstories.json"
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Failed to fetch top stories: {response.text}",
                provider=self.name
            )
        
        story_ids = response.json()
        return story_ids[:limit] if story_ids else []
    
    async def fetch_new_stories(self, limit: int = 30) -> List[int]:
        """Fetch IDs of newest stories."""
        url = f"{self.firebase_url}/newstories.json"
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Failed to fetch new stories: {response.text}",
                provider=self.name
            )
        
        story_ids = response.json()
        return story_ids[:limit] if story_ids else []
    
    async def fetch_best_stories(self, limit: int = 30) -> List[int]:
        """Fetch IDs of best stories."""
        url = f"{self.firebase_url}/beststories.json"
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Failed to fetch best stories: {response.text}",
                provider=self.name
            )
        
        story_ids = response.json()
        return story_ids[:limit] if story_ids else []
    
    async def fetch_story(self, story_id: int) -> Dict[str, Any]:
        """
        Fetch a single story by ID.
        
        Args:
            story_id: HN item ID
            
        Returns:
            Story data dict
        """
        url = f"{self.firebase_url}/item/{story_id}.json"
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Failed to fetch story {story_id}: {response.text}",
                provider=self.name
            )
        
        return response.json()
    
    async def fetch_stories_batch(self, story_ids: List[int]) -> List[Dict[str, Any]]:
        """
        Fetch multiple stories by ID.
        
        Args:
            story_ids: List of HN item IDs
            
        Returns:
            List of story data dicts
        """
        import asyncio
        
        async def fetch_one(sid: int) -> Optional[Dict[str, Any]]:
            try:
                return await self.fetch_story(sid)
            except Exception as e:
                logger.warning(f"Failed to fetch story {sid}: {e}")
                return None
        
        results = await asyncio.gather(*[fetch_one(sid) for sid in story_ids])
        return [r for r in results if r is not None]
