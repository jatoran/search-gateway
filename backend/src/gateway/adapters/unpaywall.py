"""
Unpaywall adapter for Search Gateway.

Find Open Access versions of academic papers by DOI.
No API key required - just email in User-Agent or query param.
"""

from typing import Any, Dict, Optional
import logging

from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class UnpaywallAdapter(NoAuthAdapter):
    """
    Unpaywall adapter for Open Access lookup.
    
    Supports:
    - resolve:doi - Find open access version of a paper
    
    No API key required - email in User-Agent/query param.
    Free tier: Unlimited
    """
    
    name = "unpaywall"
    base_url = "https://api.unpaywall.org/v2"
    user_agent = "SearchGateway/1.0 (contact@example.com)"
    
    def __init__(
        self, 
        email: Optional[str] = None,
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.email = email or "contact@example.com"
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["resolve:doi", "fetch:oa_location"],
            "filters_supported": [],
            "options_supported": [],
        }
    
    async def resolve_doi(self, doi: str) -> Dict[str, Any]:
        """
        Find Open Access location for a DOI.
        
        Args:
            doi: DOI string (e.g., "10.1038/nature12373")
            
        Returns:
            Unpaywall data with OA locations
        """
        # Clean DOI
        if doi.startswith("https://doi.org/"):
            doi = doi.replace("https://doi.org/", "")
        elif doi.startswith("http://doi.org/"):
            doi = doi.replace("http://doi.org/", "")
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/{doi}",
            params={"email": self.email},
            headers=self._default_headers(),
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"DOI not found: {doi}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Unpaywall lookup failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        # Extract key info
        best_oa = data.get("best_oa_location", {}) or {}
        
        return {
            "doi": data.get("doi"),
            "title": data.get("title"),
            "is_oa": data.get("is_oa"),
            "oa_status": data.get("oa_status"),  # gold, green, bronze, hybrid, closed
            "best_oa_url": best_oa.get("url"),
            "pdf_url": best_oa.get("url_for_pdf"),
            "publisher": data.get("publisher"),
            "journal": data.get("journal_name"),
            "year": data.get("year"),
            "authors": [a.get("family", "") + ", " + a.get("given", "") 
                       for a in (data.get("z_authors") or [])],
            "all_locations": data.get("oa_locations", []),
            "raw": data,
        }
