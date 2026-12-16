"""
PodcastIndex adapter for Search Gateway.

Open podcast database with search and trending feeds.
Requires API key + secret for authentication.
"""

from typing import Any, Dict, List, Optional
import logging
import hashlib
import time

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class PodcastIndexAdapter(BaseAdapter):
    """
    PodcastIndex adapter for podcast search.
    
    Supports:
    - search:podcast - Search podcasts
    - fetch:podcast - Get podcast by feed ID
    - fetch:episodes - Get podcast episodes
    - trending:podcasts - Get trending podcasts
    
    API Key: PODCASTINDEX_API_KEY, PODCASTINDEX_API_SECRET (required)
    Free tier: Unlimited
    """
    
    name = "podcastindex"
    base_url = "https://api.podcastindex.org/api/1.0"
    
    def __init__(
        self, 
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
        self.api_secret = api_secret
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:podcast", "fetch:podcast", "fetch:episodes", "trending:podcasts"],
            "filters_supported": ["category", "language"],
            "options_supported": ["max_results"],
        }
    
    def _auth_headers(self) -> Dict[str, str]:
        """Generate authentication headers."""
        if not self.api_key or not self.api_secret:
            raise ProviderError(
                status_code=401,
                message="PODCASTINDEX_API_KEY and PODCASTINDEX_API_SECRET required",
                provider=self.name
            )
        
        epoch = int(time.time())
        auth_string = f"{self.api_key}{self.api_secret}{epoch}"
        auth_hash = hashlib.sha1(auth_string.encode()).hexdigest()
        
        return {
            "X-Auth-Date": str(epoch),
            "X-Auth-Key": self.api_key,
            "Authorization": auth_hash,
            "User-Agent": "SearchGateway/1.0",
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search podcasts.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with podcast info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "q": req.query,
            "max": max_results,
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/byterm",
            params=params,
            headers=self._auth_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"PodcastIndex search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("status") == "false" or not data.get("feeds"):
            return []
        
        items = []
        for feed in data.get("feeds", []):
            items.append(
                SearchResult(
                    url=feed.get("link") or feed.get("url"),
                    title=feed.get("title"),
                    snippet=feed.get("description", "")[:500] if feed.get("description") else "",
                    result_type="podcast",
                    source="PodcastIndex",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "podcastindex-2025"},
                    provider_meta={
                        "id": feed.get("id"),
                        "feed_url": feed.get("url"),
                        "author": feed.get("author"),
                        "image": feed.get("image"),
                        "artwork": feed.get("artwork"),
                        "language": feed.get("language"),
                        "categories": feed.get("categories", {}),
                        "episode_count": feed.get("episodeCount"),
                        "last_update_time": feed.get("lastUpdateTime"),
                        "raw": feed,
                    },
                )
            )
        
        return items
    
    async def fetch_podcast(self, feed_id: int) -> Dict[str, Any]:
        """
        Fetch podcast details.
        
        Args:
            feed_id: PodcastIndex feed ID
            
        Returns:
            Podcast details dict
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/podcasts/byfeedid",
            params={"id": feed_id},
            headers=self._auth_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"PodcastIndex fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return data.get("feed", {})
    
    async def fetch_episodes(self, feed_id: int, max_results: int = 10) -> List[Dict[str, Any]]:
        """
        Fetch podcast episodes.
        
        Args:
            feed_id: PodcastIndex feed ID
            max_results: Number of episodes
            
        Returns:
            List of episode dicts
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/episodes/byfeedid",
            params={"id": feed_id, "max": max_results},
            headers=self._auth_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"PodcastIndex episodes failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return data.get("items", [])
    
    async def trending(self, max_results: int = 10, category: Optional[str] = None) -> List[SearchResult]:
        """
        Get trending podcasts.
        
        Args:
            max_results: Number of podcasts
            category: Optional category filter
            
        Returns:
            List of SearchResult with trending podcasts
        """
        params = {"max": max_results}
        if category:
            params["cat"] = category
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/podcasts/trending",
            params=params,
            headers=self._auth_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"PodcastIndex trending failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for feed in data.get("feeds", []):
            items.append(
                SearchResult(
                    url=feed.get("link") or feed.get("url"),
                    title=feed.get("title"),
                    snippet=feed.get("description", "")[:500] if feed.get("description") else "",
                    result_type="podcast",
                    source="PodcastIndex",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "podcastindex-2025"},
                    provider_meta={
                        "id": feed.get("id"),
                        "trend_score": feed.get("trendScore"),
                        "raw": feed,
                    },
                )
            )
        
        return items
