"""
TMDB (The Movie Database) adapter for Search Gateway.

Access to movie and TV show data via TMDB API v3.
API key required (free tier available).
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class TMDBAdapter(BaseAdapter):
    """
    TMDB adapter for movie and TV search.
    
    Supports:
    - search:movie - Search movies
    - search:tv - Search TV shows
    - search:person - Search people (actors, directors)
    - fetch:movie - Get movie details
    - fetch:tv - Get TV show details
    
    API Key: TMDB_API_KEY (required)
    Free tier: Unlimited with attribution
    """
    
    name = "tmdb"
    base_url = "https://api.themoviedb.org/3"
    image_base_url = "https://image.tmdb.org/t/p"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:movie", "search:tv", "search:person", "fetch:movie", "fetch:tv"],
            "filters_supported": ["year", "region", "language", "include_adult"],
            "options_supported": ["max_results", "page"],
        }
    
    def _params(self) -> Dict[str, str]:
        """Get base params with API key."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="TMDB_API_KEY not configured",
                provider=self.name
            )
        return {"api_key": self.api_key}
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search movies (default).
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with movie info
        """
        return await self.search_movies(req)
    
    async def search_movies(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search movies.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with movie info
        """
        params = self._params()
        params["query"] = req.query
        
        # Apply filters
        if req.filters:
            if hasattr(req.filters, 'year') and req.filters.year:
                params["year"] = req.filters.year
            if hasattr(req.filters, 'region') and req.filters.region:
                params["region"] = req.filters.region
            if hasattr(req.filters, 'language') and req.filters.language:
                params["language"] = req.filters.language
            if hasattr(req.filters, 'include_adult') and req.filters.include_adult:
                params["include_adult"] = "true"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/movie",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"TMDB movie search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        max_results = 10
        if req.options and req.options.max_results:
            max_results = req.options.max_results
        
        for movie in data.get("results", [])[:max_results]:
            poster_url = None
            if movie.get("poster_path"):
                poster_url = f"{self.image_base_url}/w500{movie['poster_path']}"
            
            items.append(
                SearchResult(
                    url=f"https://www.themoviedb.org/movie/{movie.get('id')}",
                    title=movie.get("title"),
                    snippet=movie.get("overview", "")[:500],
                    result_type="movie",
                    source="TMDB",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "tmdb-2025"},
                    provider_meta={
                        "id": movie.get("id"),
                        "original_title": movie.get("original_title"),
                        "release_date": movie.get("release_date"),
                        "vote_average": movie.get("vote_average"),
                        "vote_count": movie.get("vote_count"),
                        "popularity": movie.get("popularity"),
                        "poster_url": poster_url,
                        "genre_ids": movie.get("genre_ids", []),
                        "raw": movie,
                    },
                )
            )
        
        return items
    
    async def search_tv(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search TV shows.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with TV show info
        """
        params = self._params()
        params["query"] = req.query
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/tv",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"TMDB TV search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        max_results = 10
        if req.options and req.options.max_results:
            max_results = req.options.max_results
        
        for show in data.get("results", [])[:max_results]:
            poster_url = None
            if show.get("poster_path"):
                poster_url = f"{self.image_base_url}/w500{show['poster_path']}"
            
            items.append(
                SearchResult(
                    url=f"https://www.themoviedb.org/tv/{show.get('id')}",
                    title=show.get("name"),
                    snippet=show.get("overview", "")[:500],
                    result_type="tv",
                    source="TMDB",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "tmdb-2025"},
                    provider_meta={
                        "id": show.get("id"),
                        "original_name": show.get("original_name"),
                        "first_air_date": show.get("first_air_date"),
                        "vote_average": show.get("vote_average"),
                        "vote_count": show.get("vote_count"),
                        "popularity": show.get("popularity"),
                        "poster_url": poster_url,
                        "genre_ids": show.get("genre_ids", []),
                        "raw": show,
                    },
                )
            )
        
        return items
    
    async def fetch_movie(self, movie_id: int) -> Dict[str, Any]:
        """
        Fetch movie details.
        
        Args:
            movie_id: TMDB movie ID
            
        Returns:
            Movie details dict
        """
        params = self._params()
        params["append_to_response"] = "credits,videos,images"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/movie/{movie_id}",
            params=params,
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Movie not found: {movie_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"TMDB movie fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def fetch_tv(self, tv_id: int) -> Dict[str, Any]:
        """
        Fetch TV show details.
        
        Args:
            tv_id: TMDB TV show ID
            
        Returns:
            TV show details dict
        """
        params = self._params()
        params["append_to_response"] = "credits,videos,images"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/tv/{tv_id}",
            params=params,
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"TV show not found: {tv_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"TMDB TV fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
