"""
arXiv adapter for Search Gateway.

Access to 2.4M+ academic papers via the arXiv API.
No API key required - free and open.
"""

from typing import Any, Dict, List, Optional
import logging
import xml.etree.ElementTree as ET

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class ArxivAdapter(NoAuthAdapter):
    """
    arXiv adapter for academic paper search.
    
    Supports:
    - search:academic - Search papers by query
    - fetch:paper - Get paper by arXiv ID
    
    No API key required. Rate limit: ~3 requests/second recommended.
    """
    
    name = "arxiv"
    base_url = "https://export.arxiv.org/api/query"
    user_agent = "SearchGateway/1.0"
    
    # Namespace for Atom feed parsing
    ATOM_NS = "{http://www.w3.org/2005/Atom}"
    ARXIV_NS = "{http://arxiv.org/schemas/atom}"
    
    def __init__(self, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=30.0))
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:academic", "fetch:paper"],
            "filters_supported": ["category", "author", "title", "abstract", "id"],
            "options_supported": ["max_results", "start", "sort_by", "sort_order"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search arXiv papers.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with paper metadata
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        # Build query string
        # arXiv uses prefix search: all:query, ti:title, au:author, abs:abstract, cat:category
        query = req.query
        if req.filters:
            query_parts = []
            if hasattr(req.filters, 'category') and req.filters.category:
                query_parts.append(f"cat:{req.filters.category}")
            if hasattr(req.filters, 'author') and req.filters.author:
                query_parts.append(f"au:{req.filters.author}")
            if query_parts:
                query = f"all:{req.query} AND " + " AND ".join(query_parts)
            else:
                query = f"all:{req.query}"
        
        params = {
            "search_query": query,
            "start": 0,
            "max_results": max_results,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"arXiv search failed: {response.text[:500]}",
                provider=self.name
            )
        
        return self._parse_atom_feed(response.text)
    
    async def fetch_paper(self, arxiv_id: str) -> SearchResult:
        """
        Fetch a specific paper by arXiv ID.
        
        Args:
            arxiv_id: arXiv ID (e.g., "2301.00001" or "hep-th/9901001")
            
        Returns:
            SearchResult with paper metadata
        """
        params = {
            "id_list": arxiv_id,
            "max_results": 1,
        }
        
        response = await self._request_with_retry(
            "GET", self.base_url, params=params, headers=self._default_headers()
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"arXiv fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        results = self._parse_atom_feed(response.text)
        if not results:
            raise ProviderError(
                status_code=404,
                message=f"Paper not found: {arxiv_id}",
                provider=self.name
            )
        
        return results[0]
    
    def _parse_atom_feed(self, xml_content: str) -> List[SearchResult]:
        """Parse arXiv Atom feed into SearchResult list."""
        try:
            root = ET.fromstring(xml_content)
        except ET.ParseError as e:
            raise ProviderError(
                status_code=500,
                message=f"Failed to parse arXiv response: {e}",
                provider=self.name
            )
        
        items = []
        for entry in root.findall(f"{self.ATOM_NS}entry"):
            # Extract arXiv ID from id URL
            id_elem = entry.find(f"{self.ATOM_NS}id")
            arxiv_url = id_elem.text if id_elem is not None else ""
            arxiv_id = arxiv_url.split("/abs/")[-1] if "/abs/" in arxiv_url else arxiv_url
            
            # Title
            title_elem = entry.find(f"{self.ATOM_NS}title")
            title = title_elem.text.strip().replace("\n", " ") if title_elem is not None else ""
            
            # Abstract/summary
            summary_elem = entry.find(f"{self.ATOM_NS}summary")
            abstract = summary_elem.text.strip().replace("\n", " ") if summary_elem is not None else ""
            
            # Authors
            authors = []
            for author in entry.findall(f"{self.ATOM_NS}author"):
                name_elem = author.find(f"{self.ATOM_NS}name")
                if name_elem is not None:
                    authors.append(name_elem.text)
            
            # Published date
            published_elem = entry.find(f"{self.ATOM_NS}published")
            published = published_elem.text if published_elem is not None else None
            
            # Categories
            categories = []
            for cat in entry.findall(f"{self.ARXIV_NS}primary_category"):
                term = cat.get("term")
                if term:
                    categories.append(term)
            for cat in entry.findall(f"{self.ATOM_NS}category"):
                term = cat.get("term")
                if term and term not in categories:
                    categories.append(term)
            
            # PDF link
            pdf_url = None
            for link in entry.findall(f"{self.ATOM_NS}link"):
                if link.get("type") == "application/pdf":
                    pdf_url = link.get("href")
                    break
            
            # DOI
            doi_elem = entry.find(f"{self.ARXIV_NS}doi")
            doi = doi_elem.text if doi_elem is not None else None
            
            items.append(
                SearchResult(
                    url=arxiv_url,
                    title=title,
                    snippet=abstract[:500] + "..." if len(abstract) > 500 else abstract,
                    result_type="academic",
                    source="arXiv",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "arxiv-2025"},
                    provider_meta={
                        "arxiv_id": arxiv_id,
                        "authors": authors,
                        "published": published,
                        "categories": categories,
                        "pdf_url": pdf_url,
                        "doi": doi,
                        "abstract": abstract,
                    },
                )
            )
        
        return items
