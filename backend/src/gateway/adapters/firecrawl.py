"""
Firecrawl adapter for Search Gateway.

Provides web scraping and crawling services:
- Scrape: Single URL → Markdown/HTML
- Map: Discover URLs on a site
- Crawl: Async multi-page crawl
- Extract: LLM-powered structured extraction
"""

from typing import Any, Dict, List, Optional
import logging
import asyncio

from gateway.models.models import ExtractRequestModel, ExtractResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class FirecrawlAdapter(BaseAdapter):
    """
    Firecrawl adapter for web scraping and crawling.
    
    Supports:
    - extract:web - Scrape single URL to markdown
    - map:site - Discover URLs on a site
    - crawl:site - Async multi-page crawl
    - extract:structured - LLM-powered structured extraction
    
    API Key: FIRECRAWL_API_KEY (required)
    Free tier: 500 credits/month
    """
    
    name = "firecrawl"
    base_url = "https://api.firecrawl.dev/v1"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=60.0))
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["extract:web", "map:site", "crawl:site", "extract:structured"],
            "filters_supported": [],
            "options_supported": ["formats", "limit", "scrape_options"],
        }
    
    def _auth_headers(self) -> Dict[str, str]:
        """Get authorization headers."""
        if not self.api_key:
            raise ProviderError(
                status_code=401,
                message="FIRECRAWL_API_KEY not configured",
                provider=self.name
            )
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
    
    async def scrape(
        self,
        url: str,
        formats: Optional[List[str]] = None,
        include_screenshot: bool = False,
    ) -> ExtractResult:
        """
        Scrape a single URL.
        
        Args:
            url: URL to scrape
            formats: Output formats (markdown, html, rawHtml, links, screenshot)
            include_screenshot: Include base64 screenshot
            
        Returns:
            ExtractResult with scraped content
        """
        if formats is None:
            formats = ["markdown"]
        
        if include_screenshot and "screenshot" not in formats:
            formats.append("screenshot")
        
        payload = {
            "url": url,
            "formats": formats,
        }
        
        response = await self._request_with_retry(
            "POST",
            f"{self.base_url}/scrape",
            headers=self._auth_headers(),
            json=payload,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Firecrawl scrape failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if not data.get("success"):
            raise ProviderError(
                status_code=500,
                message=f"Firecrawl scrape failed: {data.get('error', 'Unknown error')}",
                provider=self.name
            )
        
        result_data = data.get("data", {})
        
        return ExtractResult(
            url=result_data.get("metadata", {}).get("sourceURL", url),
            title=result_data.get("metadata", {}).get("title"),
            content=result_data.get("markdown", result_data.get("html", "")),
            content_type="text/markdown" if "markdown" in formats else "text/html",
            rights={"cache_ok": True, "display_ok": True, "tos_version": "firecrawl-2025"},
            provider_meta={
                "links": result_data.get("links", []),
                "screenshot": result_data.get("screenshot"),
                "metadata": result_data.get("metadata", {}),
                "raw": result_data,
            },
        )
    
    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        """
        Extract content from multiple URLs.
        
        Args:
            req: Extract request with URLs
            
        Returns:
            List of ExtractResult
        """
        results = []
        for url in req.urls:
            try:
                result = await self.scrape(url)
                results.append(result)
            except ProviderError as e:
                logger.warning(f"Failed to scrape {url}: {e}")
                # Add failed result
                results.append(
                    ExtractResult(
                        url=url,
                        title=None,
                        content="",
                        content_type="text/plain",
                        provider_meta={"error": str(e)},
                    )
                )
        return results
    
    async def map_site(self, url: str, limit: int = 100) -> Dict[str, Any]:
        """
        Discover URLs on a site.
        
        Args:
            url: Starting URL
            limit: Maximum URLs to discover
            
        Returns:
            Dict with discovered links
        """
        payload = {
            "url": url,
            "limit": limit,
        }
        
        response = await self._request_with_retry(
            "POST",
            f"{self.base_url}/map",
            headers=self._auth_headers(),
            json=payload,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Firecrawl map failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if not data.get("success"):
            raise ProviderError(
                status_code=500,
                message=f"Firecrawl map failed: {data.get('error', 'Unknown error')}",
                provider=self.name
            )
        
        return {
            "success": True,
            "links": data.get("links", []),
            "count": len(data.get("links", [])),
        }
    
    async def crawl_start(
        self,
        url: str,
        limit: int = 50,
        formats: Optional[List[str]] = None,
    ) -> str:
        """
        Start an async crawl job.
        
        Args:
            url: Starting URL
            limit: Maximum pages to crawl
            formats: Output formats
            
        Returns:
            Job ID for polling
        """
        if formats is None:
            formats = ["markdown"]
        
        payload = {
            "url": url,
            "limit": limit,
            "scrapeOptions": {
                "formats": formats,
            },
        }
        
        response = await self._request_with_retry(
            "POST",
            f"{self.base_url}/crawl",
            headers=self._auth_headers(),
            json=payload,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Firecrawl crawl start failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        
        if not data.get("success"):
            raise ProviderError(
                status_code=500,
                message=f"Firecrawl crawl start failed: {data.get('error', 'Unknown error')}",
                provider=self.name
            )
        
        return data.get("id")
    
    async def crawl_status(self, job_id: str) -> Dict[str, Any]:
        """
        Check status of a crawl job.
        
        Args:
            job_id: Job ID from crawl_start
            
        Returns:
            Job status and results if complete
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/crawl/{job_id}",
            headers=self._auth_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Firecrawl crawl status failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def crawl_and_wait(
        self,
        url: str,
        limit: int = 50,
        formats: Optional[List[str]] = None,
        poll_interval: float = 2.0,
        max_wait: float = 300.0,
    ) -> Dict[str, Any]:
        """
        Start a crawl and wait for completion.
        
        Args:
            url: Starting URL
            limit: Maximum pages
            formats: Output formats
            poll_interval: Seconds between status checks
            max_wait: Maximum wait time in seconds
            
        Returns:
            Complete crawl results
        """
        job_id = await self.crawl_start(url, limit, formats)
        
        elapsed = 0.0
        while elapsed < max_wait:
            status = await self.crawl_status(job_id)
            
            if status.get("status") == "completed":
                return {
                    "success": True,
                    "job_id": job_id,
                    "status": "completed",
                    "data": status.get("data", []),
                    "count": len(status.get("data", [])),
                }
            elif status.get("status") == "failed":
                raise ProviderError(
                    status_code=500,
                    message=f"Crawl job failed: {status.get('error', 'Unknown error')}",
                    provider=self.name
                )
            
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval
        
        # Timeout
        return {
            "success": False,
            "job_id": job_id,
            "status": "timeout",
            "message": f"Crawl did not complete within {max_wait}s",
        }
    
    async def extract_structured(
        self,
        urls: List[str],
        schema: Dict[str, Any],
        prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Extract structured data using LLM.
        
        Args:
            urls: URLs to extract from
            schema: JSON schema for extraction
            prompt: Optional extraction prompt
            
        Returns:
            Extracted structured data
        """
        payload = {
            "urls": urls,
            "schema": schema,
        }
        if prompt:
            payload["prompt"] = prompt
        
        response = await self._request_with_retry(
            "POST",
            f"{self.base_url}/extract",
            headers=self._auth_headers(),
            json=payload,
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Firecrawl extract failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
