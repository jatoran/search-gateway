"""
Google Books adapter for Search Gateway.

Access to Google Books API for book search and metadata.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class GoogleBooksAdapter(BaseAdapter):
    """
    Google Books adapter for book search.
    
    Supports:
    - search:book - Search books
    - fetch:book - Get book details
    
    API Key: GOOGLE_BOOKS_API_KEY (optional, higher limits)
    Free tier: 1,000 requests/day
    """
    
    name = "google_books"
    base_url = "https://www.googleapis.com/books/v1"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:book", "fetch:book"],
            "filters_supported": ["author", "title", "subject", "isbn", "publisher"],
            "options_supported": ["max_results", "start_index", "order_by"],
        }
    
    def _params(self) -> Dict[str, str]:
        """Get base params."""
        params = {}
        if self.api_key:
            params["key"] = self.api_key
        return params
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search books.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with book info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 40)
        
        # Build query with filters
        query = req.query
        if req.filters:
            if hasattr(req.filters, 'author') and req.filters.author:
                query = f"inauthor:{req.filters.author} {query}"
            if hasattr(req.filters, 'title') and req.filters.title:
                query = f"intitle:{req.filters.title}"
            if hasattr(req.filters, 'subject') and req.filters.subject:
                query = f"subject:{req.filters.subject} {query}"
            if hasattr(req.filters, 'isbn') and req.filters.isbn:
                query = f"isbn:{req.filters.isbn}"
        
        params = self._params()
        params["q"] = query
        params["maxResults"] = max_results
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/volumes",
            params=params,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Google Books search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for item in data.get("items", []):
            volume_info = item.get("volumeInfo", {})
            
            # Get thumbnail
            image_links = volume_info.get("imageLinks", {})
            thumbnail = image_links.get("thumbnail") or image_links.get("smallThumbnail")
            
            # Get ISBN
            isbn = None
            for identifier in volume_info.get("industryIdentifiers", []):
                if identifier.get("type") in ("ISBN_13", "ISBN_10"):
                    isbn = identifier.get("identifier")
                    break
            
            items.append(
                SearchResult(
                    url=volume_info.get("infoLink") or f"https://books.google.com/books?id={item.get('id')}",
                    title=volume_info.get("title"),
                    snippet=volume_info.get("description", "")[:500] if volume_info.get("description") else "",
                    result_type="book",
                    source="Google Books",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "google-books-2025"},
                    provider_meta={
                        "id": item.get("id"),
                        "authors": volume_info.get("authors", []),
                        "publisher": volume_info.get("publisher"),
                        "published_date": volume_info.get("publishedDate"),
                        "page_count": volume_info.get("pageCount"),
                        "categories": volume_info.get("categories", []),
                        "average_rating": volume_info.get("averageRating"),
                        "ratings_count": volume_info.get("ratingsCount"),
                        "isbn": isbn,
                        "thumbnail": thumbnail,
                        "language": volume_info.get("language"),
                        "raw": item,
                    },
                )
            )
        
        return items
    
    async def fetch_book(self, volume_id: str) -> Dict[str, Any]:
        """
        Fetch book details.
        
        Args:
            volume_id: Google Books volume ID
            
        Returns:
            Book details dict
        """
        params = self._params()
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/volumes/{volume_id}",
            params=params,
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Book not found: {volume_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Google Books fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
