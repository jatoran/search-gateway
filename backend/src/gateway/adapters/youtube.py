"""
YouTube Data API adapter for Search Gateway.

Access to video search via YouTube Data API v3.
API key required.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class YouTubeAdapter(BaseAdapter):
    """
    YouTube adapter for video search.
    
    Supports:
    - search:video - Search videos
    - fetch:video - Get video details
    - fetch:channel - Get channel info
    
    API Key: YOUTUBE_API_KEY (required)
    Free quota: 10,000 units/day (search = 100 units)
    """
    
    name = "youtube"
    base_url = "https://www.googleapis.com/youtube/v3"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:video", "fetch:video", "fetch:channel"],
            "filters_supported": ["channel_id", "published_after", "region", "duration", "type"],
            "options_supported": ["max_results", "order"],
        }
    
    def _params(self) -> Dict[str, str]:
        """Get base params with API key."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="YOUTUBE_API_KEY not configured",
                provider=self.name
            )
        return {"key": self.api_key}
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search YouTube videos.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with video info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 50)
        
        params = self._params()
        params["part"] = "snippet"
        params["q"] = req.query
        params["type"] = "video"
        params["maxResults"] = max_results
        params["order"] = "relevance"
        
        # Apply filters
        if req.filters:
            if hasattr(req.filters, 'channel_id') and req.filters.channel_id:
                params["channelId"] = req.filters.channel_id
            if hasattr(req.filters, 'published_after') and req.filters.published_after:
                params["publishedAfter"] = req.filters.published_after
            if hasattr(req.filters, 'region') and req.filters.region:
                params["regionCode"] = req.filters.region
            if hasattr(req.filters, 'duration') and req.filters.duration:
                params["videoDuration"] = req.filters.duration  # short, medium, long
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"YouTube search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if "error" in data:
            raise ProviderError(
                status_code=data["error"].get("code", 500),
                message=f"YouTube API error: {data['error'].get('message', 'Unknown')}",
                provider=self.name
            )
        
        items = []
        for item in data.get("items", []):
            snippet = item.get("snippet", {})
            video_id = item.get("id", {}).get("videoId")
            
            items.append(
                SearchResult(
                    url=f"https://www.youtube.com/watch?v={video_id}",
                    title=snippet.get("title"),
                    snippet=snippet.get("description", "")[:500],
                    result_type="video",
                    source="YouTube",
                    rights={"cache_ok": False, "display_ok": True, "tos_version": "youtube-2025"},
                    provider_meta={
                        "video_id": video_id,
                        "channel_id": snippet.get("channelId"),
                        "channel_title": snippet.get("channelTitle"),
                        "published_at": snippet.get("publishedAt"),
                        "thumbnails": snippet.get("thumbnails", {}),
                        "raw": item,
                    },
                )
            )
        
        return items
    
    async def fetch_video(self, video_id: str) -> Dict[str, Any]:
        """
        Fetch video details.
        
        Args:
            video_id: YouTube video ID
            
        Returns:
            Video details dict
        """
        params = self._params()
        params["part"] = "snippet,contentDetails,statistics"
        params["id"] = video_id
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/videos",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"YouTube video fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = data.get("items", [])
        
        if not items:
            raise ProviderError(
                status_code=404,
                message=f"Video not found: {video_id}",
                provider=self.name
            )
        
        return items[0]
    
    async def fetch_channel(self, channel_id: str) -> Dict[str, Any]:
        """
        Fetch channel details.
        
        Args:
            channel_id: YouTube channel ID
            
        Returns:
            Channel details dict
        """
        params = self._params()
        params["part"] = "snippet,statistics,contentDetails"
        params["id"] = channel_id
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/channels",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"YouTube channel fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = data.get("items", [])
        
        if not items:
            raise ProviderError(
                status_code=404,
                message=f"Channel not found: {channel_id}",
                provider=self.name
            )
        
        return items[0]
