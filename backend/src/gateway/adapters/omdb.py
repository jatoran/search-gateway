"""
OMDB adapter for Search Gateway.

Simple movie/TV data from the Open Movie Database.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class OMDBAdapter(BaseAdapter):
    """
    OMDB adapter for movie/TV search.
    
    Supports:
    - search:movie - Search movies/series
    - fetch:movie - Get movie by IMDB ID or title
    
    API Key: OMDB_API_KEY (required)
    Free tier: 1,000 requests/day
    """
    
    name = "omdb"
    base_url = "https://www.omdbapi.com/"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:movie", "fetch:movie"],
            "filters_supported": ["type", "year"],
            "options_supported": ["page"],
        }
    
    def _check_key(self):
        """Verify API key is configured."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="OMDB_API_KEY not configured",
                provider=self.name
            )
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search movies/series.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with movie info
        """
        self._check_key()
        
        params = {
            "apikey": self.api_key,
            "s": req.query,
        }
        
        # Apply filters
        if req.filters:
            if hasattr(req.filters, 'type') and req.filters.type:
                params["type"] = req.filters.type  # movie, series, episode
            if hasattr(req.filters, 'year') and req.filters.year:
                params["y"] = req.filters.year
        
        response = await self._request_with_retry(
            "GET",
            self.base_url,
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OMDB search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("Response") == "False":
            if data.get("Error") == "Movie not found!":
                return []
            raise ProviderError(
                status_code=400,
                message=f"OMDB error: {data.get('Error')}",
                provider=self.name
            )
        
        items = []
        for movie in data.get("Search", []):
            items.append(
                SearchResult(
                    url=f"https://www.imdb.com/title/{movie.get('imdbID')}",
                    title=movie.get("Title"),
                    snippet=f"{movie.get('Type', '').title()} ({movie.get('Year')})",
                    result_type="movie" if movie.get("Type") == "movie" else "tv",
                    source="OMDB",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "omdb-2025"},
                    provider_meta={
                        "imdb_id": movie.get("imdbID"),
                        "year": movie.get("Year"),
                        "type": movie.get("Type"),
                        "poster": movie.get("Poster") if movie.get("Poster") != "N/A" else None,
                        "raw": movie,
                    },
                )
            )
        
        return items
    
    async def fetch_movie(
        self, 
        imdb_id: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[str] = None,
        plot: str = "short",
    ) -> Dict[str, Any]:
        """
        Fetch movie details by IMDB ID or title.
        
        Args:
            imdb_id: IMDB ID (e.g., "tt0111161")
            title: Movie title (if no IMDB ID)
            year: Year filter
            plot: "short" or "full"
            
        Returns:
            Movie details dict
        """
        self._check_key()
        
        if not imdb_id and not title:
            raise ProviderError(
                status_code=400,
                message="Either imdb_id or title required",
                provider=self.name
            )
        
        params = {"apikey": self.api_key, "plot": plot}
        if imdb_id:
            params["i"] = imdb_id
        else:
            params["t"] = title
            if year:
                params["y"] = year
        
        response = await self._request_with_retry(
            "GET",
            self.base_url,
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OMDB fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if data.get("Response") == "False":
            raise ProviderError(
                status_code=404,
                message=f"Movie not found: {data.get('Error')}",
                provider=self.name
            )
        
        return {
            "imdb_id": data.get("imdbID"),
            "title": data.get("Title"),
            "year": data.get("Year"),
            "rated": data.get("Rated"),
            "released": data.get("Released"),
            "runtime": data.get("Runtime"),
            "genre": data.get("Genre"),
            "director": data.get("Director"),
            "writer": data.get("Writer"),
            "actors": data.get("Actors"),
            "plot": data.get("Plot"),
            "language": data.get("Language"),
            "country": data.get("Country"),
            "awards": data.get("Awards"),
            "poster": data.get("Poster") if data.get("Poster") != "N/A" else None,
            "ratings": data.get("Ratings", []),
            "imdb_rating": data.get("imdbRating"),
            "imdb_votes": data.get("imdbVotes"),
            "box_office": data.get("BoxOffice"),
            "type": data.get("Type"),
            "raw": data,
        }
