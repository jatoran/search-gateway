"""
Lobste.rs adapter for Search Gateway.

Simple JSON API for the Lobste.rs tech community site.
No API key required - unlimited free access.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import NewsArticle
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class LobstersAdapter(NoAuthAdapter):
    """
    Lobste.rs adapter.
    
    Supports:
    - fetch:hottest - Get hottest stories
    - fetch:newest - Get newest stories  
    - fetch:active - Get most active discussions
    
    No API key required. Limited to ~25 stories per feed.
    Does not have full-text search - only feed-based access.
    """
    
    name = "lobsters"
    base_url = "https://lobste.rs"
    user_agent = "SearchGateway/1.0"
    
    def __init__(self, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=10.0))
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["fetch:hottest", "fetch:newest", "fetch:active"],
            "filters_supported": ["tag"],
            "options_supported": [],
        }
    
    async def fetch_hottest(self, tag: Optional[str] = None) -> List[NewsArticle]:
        """
        Fetch hottest stories.
        
        Args:
            tag: Optional tag filter (e.g., "python", "rust")
            
        Returns:
            List of NewsArticle objects
        """
        if tag:
            url = f"{self.base_url}/t/{tag}.json"
        else:
            url = f"{self.base_url}/hottest.json"
        
        return await self._fetch_feed(url)
    
    async def fetch_newest(self, tag: Optional[str] = None) -> List[NewsArticle]:
        """
        Fetch newest stories.
        
        Args:
            tag: Optional tag filter
            
        Returns:
            List of NewsArticle objects
        """
        if tag:
            url = f"{self.base_url}/t/{tag}/newest.json"
        else:
            url = f"{self.base_url}/newest.json"
        
        return await self._fetch_feed(url)
    
    async def fetch_active(self) -> List[NewsArticle]:
        """
        Fetch most active discussions.
        
        Returns:
            List of NewsArticle objects
        """
        url = f"{self.base_url}/active.json"
        return await self._fetch_feed(url)
    
    async def _fetch_feed(self, url: str) -> List[NewsArticle]:
        """
        Fetch and parse a Lobste.rs JSON feed.
        
        Args:
            url: Feed URL
            
        Returns:
            List of NewsArticle objects
        """
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Lobste.rs fetch failed: {response.text}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for story in data:
            items.append(
                NewsArticle(
                    url=story.get("url") or f"{self.base_url}/s/{story.get('short_id')}",
                    title=story.get("title"),
                    snippet=story.get("description") or "",
                    source="Lobste.rs",
                    published_at=story.get("created_at"),
                    author=story.get("submitter_user", {}).get("username") if isinstance(story.get("submitter_user"), dict) else story.get("submitter_user"),
                    score=story.get("score"),
                    provider_meta={
                        "short_id": story.get("short_id"),
                        "comment_count": story.get("comment_count"),
                        "tags": story.get("tags", []),
                        "raw": story,
                    },
                )
            )
        
        return items
    
    async def fetch_story(self, short_id: str) -> Dict[str, Any]:
        """
        Fetch a single story by short ID.
        
        Args:
            short_id: Lobste.rs short ID (e.g., "abc123")
            
        Returns:
            Story data dict
        """
        url = f"{self.base_url}/s/{short_id}.json"
        response = await self._request_with_retry(
            "GET", url, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Failed to fetch story {short_id}: {response.text}",
                provider=self.name
            )
        
        return response.json()
