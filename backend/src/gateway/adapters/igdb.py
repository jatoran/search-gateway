"""
IGDB (Internet Game Database) adapter for Search Gateway.

Access to game database via IGDB API with Twitch OAuth authentication.
Requires Twitch client credentials.
"""

from typing import Any, Dict, List, Optional
import logging
import time

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class IGDBAdapter(BaseAdapter):
    """
    IGDB adapter for video game search.
    
    Supports:
    - search:game - Search games
    - fetch:game - Get game details
    - fetch:platform - Get platform info
    - trending:games - Get popular games
    
    Auth: Twitch OAuth (TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET)
    Free tier: Unlimited (rate-limited)
    """
    
    name = "igdb"
    base_url = "https://api.igdb.com/v4"
    token_url = "https://id.twitch.tv/oauth2/token"
    
    def __init__(
        self, 
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.client_id = client_id
        self.client_secret = client_secret
        self._access_token: Optional[str] = None
        self._token_expires: float = 0
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:game", "fetch:game", "fetch:platform", "trending:games"],
            "filters_supported": ["platform", "genre", "year", "rating_min"],
            "options_supported": ["max_results", "fields"],
        }
    
    async def _get_access_token(self) -> str:
        """Get or refresh Twitch access token."""
        if not self.client_id or not self.client_secret:
            raise ProviderError(
                status_code=401,
                message="TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET required for IGDB",
                provider=self.name
            )
        
        # Return cached token if still valid
        if self._access_token and time.time() < self._token_expires - 60:
            return self._access_token
        
        # Get new token
        response = await self._request_with_retry(
            "POST",
            self.token_url,
            params={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            },
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Twitch OAuth failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        self._access_token = data.get("access_token")
        self._token_expires = time.time() + data.get("expires_in", 3600)
        
        return self._access_token
    
    async def _igdb_request(self, endpoint: str, body: str) -> Any:
        """Make authenticated IGDB request."""
        token = await self._get_access_token()
        
        headers = {
            "Client-ID": self.client_id,
            "Authorization": f"Bearer {token}",
            "Content-Type": "text/plain",
        }
        
        response = await self._request_with_retry(
            "POST",
            f"{self.base_url}/{endpoint}",
            content=body,
            headers=headers,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"IGDB request failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search games.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with game info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 50)
        
        # Build IGDB query
        fields = "id,name,summary,url,rating,rating_count,first_release_date,cover.url,genres.name,platforms.name"
        body = f'search "{req.query}"; fields {fields}; limit {max_results};'
        
        games = await self._igdb_request("games", body)
        return self._parse_games(games)
    
    async def fetch_game(self, game_id: int) -> Dict[str, Any]:
        """
        Fetch game details.
        
        Args:
            game_id: IGDB game ID
            
        Returns:
            Game details dict
        """
        fields = "id,name,summary,storyline,url,rating,rating_count,aggregated_rating,first_release_date,cover.url,genres.name,platforms.name,involved_companies.company.name,screenshots.url,videos.video_id"
        body = f"fields {fields}; where id = {game_id};"
        
        games = await self._igdb_request("games", body)
        if not games:
            raise ProviderError(
                status_code=404,
                message=f"Game not found: {game_id}",
                provider=self.name
            )
        
        return games[0]
    
    async def trending(self, max_results: int = 10) -> List[SearchResult]:
        """
        Get popular games.
        
        Args:
            max_results: Number of games
            
        Returns:
            List of popular games
        """
        fields = "id,name,summary,url,rating,rating_count,first_release_date,cover.url,genres.name"
        body = f"fields {fields}; sort rating_count desc; where rating_count > 100; limit {max_results};"
        
        games = await self._igdb_request("games", body)
        return self._parse_games(games)
    
    def _parse_games(self, games: List[Dict[str, Any]]) -> List[SearchResult]:
        """Parse IGDB game objects into SearchResult list."""
        items = []
        for game in games:
            # Get cover URL
            cover_url = None
            if game.get("cover"):
                cover_url = game["cover"].get("url", "").replace("//", "https://").replace("t_thumb", "t_cover_big")
            
            # Get genres/platforms as lists
            genres = [g.get("name") for g in game.get("genres", []) if g.get("name")]
            platforms = [p.get("name") for p in game.get("platforms", []) if p.get("name")]
            
            items.append(
                SearchResult(
                    url=game.get("url") or f"https://www.igdb.com/games/{game.get('id')}",
                    title=game.get("name"),
                    snippet=game.get("summary", "")[:500] if game.get("summary") else "",
                    result_type="game",
                    source="IGDB",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "igdb-2025"},
                    provider_meta={
                        "id": game.get("id"),
                        "rating": game.get("rating"),
                        "rating_count": game.get("rating_count"),
                        "first_release_date": game.get("first_release_date"),
                        "cover_url": cover_url,
                        "genres": genres,
                        "platforms": platforms,
                        "raw": game,
                    },
                )
            )
        
        return items
