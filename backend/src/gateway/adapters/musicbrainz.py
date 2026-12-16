"""
MusicBrainz adapter for Search Gateway.

Open music database with artist, album, and track search.
No API key required - just polite User-Agent.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class MusicBrainzAdapter(NoAuthAdapter):
    """
    MusicBrainz adapter for music database search.
    
    Supports:
    - search:artist - Search artists
    - search:album - Search releases/albums
    - search:track - Search recordings
    - fetch:artist - Get artist details
    - fetch:release - Get album details
    
    No API key required - polite pool (1 req/sec).
    """
    
    name = "musicbrainz"
    base_url = "https://musicbrainz.org/ws/2"
    user_agent = "SearchGateway/1.0 (contact@example.com)"
    
    def __init__(
        self,
        app_name: str = "SearchGateway",
        app_version: str = "1.0",
        contact: str = "contact@example.com",
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.user_agent = f"{app_name}/{app_version} ({contact})"
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:artist", "search:album", "search:track", "fetch:artist", "fetch:release"],
            "filters_supported": ["country", "type", "status"],
            "options_supported": ["max_results", "offset"],
        }
    
    async def search_artists(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search artists.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with artist info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "query": req.query,
            "limit": max_results,
            "fmt": "json",
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/artist/",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"MusicBrainz artist search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for artist in data.get("artists", []):
            items.append(
                SearchResult(
                    url=f"https://musicbrainz.org/artist/{artist.get('id')}",
                    title=artist.get("name"),
                    snippet=artist.get("disambiguation", ""),
                    result_type="artist",
                    source="MusicBrainz",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "musicbrainz-cc0"},
                    provider_meta={
                        "id": artist.get("id"),
                        "type": artist.get("type"),
                        "country": artist.get("country"),
                        "area": artist.get("area", {}).get("name"),
                        "begin_date": artist.get("life-span", {}).get("begin"),
                        "end_date": artist.get("life-span", {}).get("end"),
                        "tags": [t.get("name") for t in artist.get("tags", [])[:5]],
                        "score": artist.get("score"),
                        "raw": artist,
                    },
                )
            )
        
        return items
    
    async def search_albums(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search releases/albums.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with album info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "query": req.query,
            "limit": max_results,
            "fmt": "json",
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/release/",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"MusicBrainz album search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for release in data.get("releases", []):
            artist_credit = release.get("artist-credit", [])
            artist_name = artist_credit[0].get("name") if artist_credit else None
            
            items.append(
                SearchResult(
                    url=f"https://musicbrainz.org/release/{release.get('id')}",
                    title=release.get("title"),
                    snippet=f"by {artist_name}" if artist_name else "",
                    result_type="album",
                    source="MusicBrainz",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "musicbrainz-cc0"},
                    provider_meta={
                        "id": release.get("id"),
                        "artist": artist_name,
                        "date": release.get("date"),
                        "country": release.get("country"),
                        "status": release.get("status"),
                        "track_count": release.get("track-count"),
                        "score": release.get("score"),
                        "raw": release,
                    },
                )
            )
        
        return items
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """Default search - searches artists."""
        return await self.search_artists(req)
    
    async def fetch_artist(self, artist_id: str, inc: str = "releases+tags") -> Dict[str, Any]:
        """
        Fetch artist details.
        
        Args:
            artist_id: MusicBrainz artist ID (MBID)
            inc: Include relations (releases, tags, etc.)
            
        Returns:
            Artist details dict
        """
        params = {"fmt": "json", "inc": inc}
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/artist/{artist_id}",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Artist not found: {artist_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"MusicBrainz artist fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
