"""
Jina AI adapter for Search Gateway.

Provides multiple AI-powered services:
- Reader: URL → Markdown extraction
- Search: Web search with content extraction
- Grounding: Fact-checking/verification
- Segmenter: Text chunking
- Embeddings: Vector embeddings
- Reranker: Result reranking
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult, ExtractRequestModel, ExtractResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class JinaAdapter(BaseAdapter):
    """
    Jina AI adapter for web reading, search, and AI services.
    
    Supports:
    - extract:web - Reader API (URL → Markdown)
    - search:web - Search with full content extraction
    - ai:grounding - Fact verification
    - ai:segment - Text chunking
    - ai:embed - Vector embeddings
    - ai:rerank - Result reranking
    
    API Key: JINA_AI_API_KEY (optional for reader, required for others)
    """
    
    name = "jina"
    
    # Different base URLs for different services
    READER_URL = "https://r.jina.ai"
    SEARCH_URL = "https://s.jina.ai"
    GROUNDING_URL = "https://g.jina.ai"
    SEGMENT_URL = "https://segment.jina.ai"
    API_URL = "https://api.jina.ai/v1"
    
    def __init__(self, api_key: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=60.0))  # Jina Search is slow
        self.api_key = api_key
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["extract:web", "search:web", "ai:grounding", "ai:segment", "ai:embed", "ai:rerank"],
            "filters_supported": [],
            "options_supported": ["format", "timeout_ms"],
        }
    
    def _auth_headers(self, required: bool = True) -> Dict[str, str]:
        """Get authorization headers."""
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        elif required:
            raise ProviderError(
                status_code=401,
                message="JINA_AI_API_KEY required for this operation",
                provider=self.name
            )
        return headers
    
    async def extract(self, url: str | ExtractRequestModel, format: str = "markdown") -> ExtractResult | List[ExtractResult]:
        """
        Extract content from URL using Jina Reader.
        
        Args:
            url: URL to extract content from
            format: Output format ("markdown" or "json")
            
        Returns:
            ExtractResult with content
        """
        # The gateway passes a batch request, while direct adapter users may pass
        # one URL. Never interpolate the request model into the upstream URL.
        if isinstance(url, ExtractRequestModel):
            return [await self.extract(target, format="markdown") for target in url.urls]

        # Reader API: GET https://r.jina.ai/{url}
        reader_url = f"{self.READER_URL}/{url}"
        
        headers = self._auth_headers(required=False)
        if format == "json":
            headers["Accept"] = "application/json"
        else:
            headers["Accept"] = "text/markdown"
        
        response = await self._request_with_retry(
            "GET", reader_url, headers=headers
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Reader failed: {response.text[:500]}",
                provider=self.name
            )
        
        if format == "json":
            data = response.json()
            return ExtractResult(
                url=data.get("data", {}).get("url", url),
                title=data.get("data", {}).get("title"),
                content=data.get("data", {}).get("content", ""),
                content_type="text/markdown",
                rights={"cache_ok": True, "display_ok": True, "tos_version": "jina-2025"},
                provider_meta={"raw": data},
            )
        else:
            # Plain markdown response
            return ExtractResult(
                url=url,
                title=None,
                content=response.text,
                content_type="text/markdown",
                rights={"cache_ok": True, "display_ok": True, "tos_version": "jina-2025"},
                provider_meta={},
            )
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search and extract content using Jina Search.
        
        Note: This is SLOW (15-30 seconds) as it fetches full page content.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with full extracted content
        """
        import urllib.parse
        
        # Search API: GET https://s.jina.ai/{query}
        encoded_query = urllib.parse.quote(req.query)
        search_url = f"{self.SEARCH_URL}/{encoded_query}"
        
        headers = self._auth_headers(required=True)
        headers["Accept"] = "application/json"
        
        response = await self._request_with_retry(
            "GET", search_url, headers=headers
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for result in data.get("data", []):
            items.append(
                SearchResult(
                    url=result.get("url"),
                    title=result.get("title"),
                    snippet=result.get("content", "")[:500],  # Truncate for snippet
                    result_type="web",
                    source="jina",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "jina-2025"},
                    provider_meta={
                        "full_content": result.get("content"),
                        "raw": result,
                    },
                )
            )
        
        return items
    
    async def grounding(self, statement: str) -> Dict[str, Any]:
        """
        Verify a factual statement using Jina Grounding.
        
        Args:
            statement: Statement to verify
            
        Returns:
            Grounding result with factuality score and sources
        """
        import urllib.parse
        
        encoded_statement = urllib.parse.quote(statement)
        grounding_url = f"{self.GROUNDING_URL}/{encoded_statement}"
        
        headers = self._auth_headers(required=True)
        headers["Accept"] = "application/json"
        
        response = await self._request_with_retry(
            "GET", grounding_url, headers=headers
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Grounding failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def segment(
        self, 
        content: str, 
        return_tokens: bool = False,
        return_chunks: bool = True,
    ) -> Dict[str, Any]:
        """
        Chunk text using Jina Segmenter.
        
        Args:
            content: Text to segment
            return_tokens: Include token count
            return_chunks: Include chunk list
            
        Returns:
            Segmentation result with chunks and positions
        """
        headers = self._auth_headers(required=True)
        
        payload = {
            "content": content,
            "return_tokens": return_tokens,
            "return_chunks": return_chunks,
        }
        
        response = await self._request_with_retry(
            "POST", f"{self.SEGMENT_URL}/", headers=headers, json=payload
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Segment failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def embed(
        self,
        texts: List[str],
        model: str = "jina-embeddings-v3",
    ) -> Dict[str, Any]:
        """
        Generate embeddings for texts.
        
        Args:
            texts: List of texts to embed
            model: Embedding model to use
            
        Returns:
            Embeddings result with vectors
        """
        headers = self._auth_headers(required=True)
        
        payload = {
            "model": model,
            "input": texts,
        }
        
        response = await self._request_with_retry(
            "POST", f"{self.API_URL}/embeddings", headers=headers, json=payload
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Embeddings failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
    
    async def rerank(
        self,
        query: str,
        documents: List[str],
        model: str = "jina-reranker-v2-base-multilingual",
        top_n: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Rerank documents by relevance to query.
        
        Args:
            query: Query to rank against
            documents: Documents to rerank
            model: Reranker model to use
            top_n: Only return top N results
            
        Returns:
            Reranked results with scores
        """
        headers = self._auth_headers(required=True)
        
        payload = {
            "model": model,
            "query": query,
            "documents": documents,
        }
        if top_n:
            payload["top_n"] = top_n
        
        response = await self._request_with_retry(
            "POST", f"{self.API_URL}/rerank", headers=headers, json=payload
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Jina Rerank failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
