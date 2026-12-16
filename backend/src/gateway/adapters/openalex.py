"""
OpenAlex adapter for Search Gateway.

Access to 250M+ academic works via the OpenAlex API.
Completely free, no API key required. Polite pool with email.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class OpenAlexAdapter(NoAuthAdapter):
    """
    OpenAlex adapter for academic search.
    
    Supports:
    - search:academic - Search works (papers, articles, etc.)
    - fetch:work - Get work by OpenAlex ID or DOI
    - fetch:author - Get author profile
    - fetch:institution - Get institution info
    
    No API key required. Add email to User-Agent for polite pool (faster).
    """
    
    name = "openalex"
    base_url = "https://api.openalex.org"
    user_agent = "SearchGateway/1.0 (mailto:contact@example.com)"
    
    def __init__(self, email: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=30.0))
        if email:
            self.user_agent = f"SearchGateway/1.0 (mailto:{email})"
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:academic", "fetch:work", "fetch:author", "fetch:institution"],
            "filters_supported": ["from_publication_date", "to_publication_date", "type", "is_oa", "cited_by_count_min"],
            "options_supported": ["max_results", "page", "sort"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search academic works.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with work metadata
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 200)
        
        params = {
            "search": req.query,
            "per_page": max_results,
        }
        
        # Build filter string
        filters = []
        if req.filters:
            if hasattr(req.filters, 'from_publication_date') and req.filters.from_publication_date:
                filters.append(f"from_publication_date:{req.filters.from_publication_date}")
            if hasattr(req.filters, 'to_publication_date') and req.filters.to_publication_date:
                filters.append(f"to_publication_date:{req.filters.to_publication_date}")
            if hasattr(req.filters, 'type') and req.filters.type:
                filters.append(f"type:{req.filters.type}")
            if hasattr(req.filters, 'is_oa') and req.filters.is_oa:
                filters.append("is_oa:true")
            if hasattr(req.filters, 'cited_by_count_min') and req.filters.cited_by_count_min:
                filters.append(f"cited_by_count:>{req.filters.cited_by_count_min}")
        
        if filters:
            params["filter"] = ",".join(filters)
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/works",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OpenAlex search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_works(data.get("results", []))
    
    async def fetch_work(self, work_id: str) -> SearchResult:
        """
        Fetch a specific work by ID.
        
        Args:
            work_id: OpenAlex ID (W123...) or DOI (https://doi.org/...)
            
        Returns:
            SearchResult with work metadata
        """
        # Handle DOI format
        if work_id.startswith("10.") or "doi.org" in work_id:
            work_id = f"https://doi.org/{work_id.split('doi.org/')[-1]}"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/works/{work_id}",
            headers=self._default_headers(),
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Work not found: {work_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OpenAlex fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        works = self._parse_works([response.json()])
        return works[0] if works else None
    
    async def fetch_author(self, author_id: str) -> Dict[str, Any]:
        """
        Fetch author profile.
        
        Args:
            author_id: OpenAlex author ID (A123...)
            
        Returns:
            Author data dict
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/authors/{author_id}",
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OpenAlex author fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def fetch_institution(self, institution_id: str) -> Dict[str, Any]:
        """
        Fetch institution info.
        
        Args:
            institution_id: OpenAlex institution ID (I123...)
            
        Returns:
            Institution data dict
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/institutions/{institution_id}",
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"OpenAlex institution fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    def _parse_works(self, works: List[Dict[str, Any]]) -> List[SearchResult]:
        """Parse OpenAlex work objects into SearchResult list."""
        items = []
        for work in works:
            # Extract authors
            authors = []
            for authorship in work.get("authorships", []):
                author = authorship.get("author", {})
                if author.get("display_name"):
                    authors.append(author["display_name"])
            
            # Get abstract from inverted index
            abstract = ""
            abstract_inv = work.get("abstract_inverted_index")
            if abstract_inv:
                # Reconstruct abstract from inverted index
                words = {}
                for word, positions in abstract_inv.items():
                    for pos in positions:
                        words[pos] = word
                abstract = " ".join(words[i] for i in sorted(words.keys()))
            
            snippet = abstract[:500] + "..." if len(abstract) > 500 else abstract
            
            # Get PDF URL
            pdf_url = None
            locations = work.get("primary_location") or work.get("best_oa_location")
            if locations:
                pdf_url = locations.get("pdf_url")
            
            # Get institution
            institutions = []
            for authorship in work.get("authorships", []):
                for inst in authorship.get("institutions", []):
                    if inst.get("display_name") and inst["display_name"] not in institutions:
                        institutions.append(inst["display_name"])
            
            # Concepts/topics
            concepts = []
            for concept in work.get("concepts", [])[:5]:
                if concept.get("display_name"):
                    concepts.append(concept["display_name"])
            
            items.append(
                SearchResult(
                    url=work.get("doi") or work.get("id"),
                    title=work.get("title") or work.get("display_name"),
                    snippet=snippet,
                    result_type="academic",
                    source="OpenAlex",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "openalex-cc0"},
                    provider_meta={
                        "openalex_id": work.get("id"),
                        "doi": work.get("doi"),
                        "authors": authors,
                        "publication_year": work.get("publication_year"),
                        "publication_date": work.get("publication_date"),
                        "type": work.get("type"),
                        "cited_by_count": work.get("cited_by_count"),
                        "is_oa": work.get("is_oa"),
                        "pdf_url": pdf_url,
                        "institutions": institutions,
                        "concepts": concepts,
                        "abstract": abstract,
                    },
                )
            )
        
        return items
