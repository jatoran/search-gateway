"""
Semantic Scholar adapter for Search Gateway.

Access to 200M+ academic papers via the Semantic Scholar API.
No API key required for basic access (100 req/5min), API key for higher limits.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class SemanticScholarAdapter(BaseAdapter):
    """
    Semantic Scholar adapter for academic paper search.
    
    Supports:
    - search:academic - Search papers
    - fetch:paper - Get paper by ID (S2, DOI, arXiv, etc.)
    - fetch:citations - Get citing papers
    - fetch:references - Get referenced papers
    
    API Key: SEMANTIC_SCHOLAR_API_KEY (optional, higher limits)
    Free tier: 100 requests/5 minutes
    """
    
    name = "semantic_scholar"
    base_url = "https://api.semanticscholar.org/graph/v1"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=30.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:academic", "fetch:paper", "fetch:citations", "fetch:references"],
            "filters_supported": ["year", "venue", "fields_of_study", "open_access"],
            "options_supported": ["max_results", "fields"],
        }
    
    def _headers(self) -> Dict[str, str]:
        """Get request headers."""
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search academic papers.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with paper metadata
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        fields = "paperId,title,abstract,url,year,authors,venue,citationCount,openAccessPdf,externalIds"
        
        params = {
            "query": req.query,
            "limit": max_results,
            "fields": fields,
        }
        
        # Add filters
        if req.filters:
            if hasattr(req.filters, 'year') and req.filters.year:
                params["year"] = req.filters.year
            if hasattr(req.filters, 'venue') and req.filters.venue:
                params["venue"] = req.filters.venue
            if hasattr(req.filters, 'fields_of_study') and req.filters.fields_of_study:
                params["fieldsOfStudy"] = req.filters.fields_of_study
            if hasattr(req.filters, 'open_access') and req.filters.open_access:
                params["openAccessPdf"] = ""
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/paper/search",
            params=params,
            headers=self._headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Semantic Scholar search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_papers(data.get("data", []))
    
    async def fetch_paper(self, paper_id: str, fields: Optional[str] = None) -> SearchResult:
        """
        Fetch a specific paper by ID.
        
        Args:
            paper_id: Paper ID (S2 ID, DOI, arXiv:XXXX, etc.)
            fields: Comma-separated field names
            
        Returns:
            SearchResult with paper metadata
        """
        if fields is None:
            fields = "paperId,title,abstract,url,year,authors,venue,citationCount,referenceCount,openAccessPdf,externalIds,tldr"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/paper/{paper_id}",
            params={"fields": fields},
            headers=self._headers(),
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Paper not found: {paper_id}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Semantic Scholar fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        papers = self._parse_papers([response.json()])
        return papers[0] if papers else None
    
    async def fetch_citations(self, paper_id: str, limit: int = 10) -> List[SearchResult]:
        """
        Fetch papers that cite this paper.
        
        Args:
            paper_id: Paper ID
            limit: Maximum citations to return
            
        Returns:
            List of citing papers
        """
        fields = "paperId,title,abstract,url,year,authors,venue,citationCount"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/paper/{paper_id}/citations",
            params={"fields": fields, "limit": limit},
            headers=self._headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Semantic Scholar citations failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        # Citations are nested under "citingPaper"
        papers = [item.get("citingPaper", {}) for item in data.get("data", [])]
        return self._parse_papers(papers)
    
    async def fetch_references(self, paper_id: str, limit: int = 10) -> List[SearchResult]:
        """
        Fetch papers referenced by this paper.
        
        Args:
            paper_id: Paper ID
            limit: Maximum references to return
            
        Returns:
            List of referenced papers
        """
        fields = "paperId,title,abstract,url,year,authors,venue,citationCount"
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/paper/{paper_id}/references",
            params={"fields": fields, "limit": limit},
            headers=self._headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Semantic Scholar references failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        # References are nested under "citedPaper"
        papers = [item.get("citedPaper", {}) for item in data.get("data", [])]
        return self._parse_papers(papers)
    
    def _parse_papers(self, papers: List[Dict[str, Any]]) -> List[SearchResult]:
        """Parse S2 paper objects into SearchResult list."""
        items = []
        for paper in papers:
            if not paper:
                continue
            
            # Extract authors
            authors = []
            for author in paper.get("authors", []):
                if author.get("name"):
                    authors.append(author["name"])
            
            # Extract abstract snippet
            abstract = paper.get("abstract") or ""
            snippet = abstract[:500] + "..." if len(abstract) > 500 else abstract
            
            # Get PDF URL if available
            pdf_url = None
            open_access = paper.get("openAccessPdf")
            if open_access:
                pdf_url = open_access.get("url")
            
            # External IDs
            external_ids = paper.get("externalIds", {})
            
            items.append(
                SearchResult(
                    url=paper.get("url") or f"https://www.semanticscholar.org/paper/{paper.get('paperId')}",
                    title=paper.get("title"),
                    snippet=snippet,
                    result_type="academic",
                    source="Semantic Scholar",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "s2-2025"},
                    provider_meta={
                        "paper_id": paper.get("paperId"),
                        "authors": authors,
                        "year": paper.get("year"),
                        "venue": paper.get("venue"),
                        "citation_count": paper.get("citationCount"),
                        "reference_count": paper.get("referenceCount"),
                        "pdf_url": pdf_url,
                        "doi": external_ids.get("DOI"),
                        "arxiv_id": external_ids.get("ArXiv"),
                        "tldr": paper.get("tldr", {}).get("text") if paper.get("tldr") else None,
                        "abstract": abstract,
                    },
                )
            )
        
        return items
