from typing import Any, Dict, List, Optional

import httpx
from gateway.util.quota import upstream_call

from gateway.models.models import ExtractRequestModel, ExtractResult, SearchRequestModel, SearchResult
import asyncio, random


class ProviderError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class TavilyAdapter:
    name = "tavily"
    base_url = "https://api.tavily.com"

    def __init__(self, api_key: Optional[str]):
        self.api_key = api_key
        self._client: Optional[httpx.AsyncClient] = None
        self._proxy_client: Optional[httpx.AsyncClient] = None
        self._client_timeout = 15.0
        self._proxy_url: Optional[str] = None      # set by ProviderRegistry
        self._use_proxy_default = False            # set by ProviderRegistry

    @property
    def client(self) -> httpx.AsyncClient:
        """httpx client, routed through the egress/VPN proxy when selected."""
        from gateway.adapters.base import resolve_proxy
        proxy = resolve_proxy(self._proxy_url, self._use_proxy_default)
        if proxy:
            if self._proxy_client is None:
                self._proxy_client = httpx.AsyncClient(timeout=self._client_timeout, proxy=proxy)
            return self._proxy_client
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._client_timeout)
        return self._client

    async def _request_with_retry(self, method: str, url: str, *, headers: Dict[str, str], params: Optional[Dict[str, Any]] = None, json: Optional[Dict[str, Any]] = None, max_retries: int = 2) -> httpx.Response:
        attempt = 0
        backoff = 0.3
        while True:
            r = await upstream_call(self.name, self.client.request, method, url, headers=headers, params=params, json=json)
            if r.status_code < 400 or attempt >= max_retries or r.status_code in (400, 401, 403):
                return r
            await asyncio.sleep(backoff + random.uniform(0, 0.3))
            backoff *= 2
            attempt += 1

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:web", "extract:web", "map:site", "crawl:site"],
            "filters_supported": ["include_domains", "exclude_domains", "freshness_days", "lang"],
            "options_supported": ["search_depth", "extract_depth", "max_results", "format"],
        }

    def _auth_headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise ProviderError(500, "TAVILY_API_KEY not configured")
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        headers = self._auth_headers()
        payload: Dict[str, Any] = {"query": req.query}
        if req.options and req.options.max_results:
            payload["max_results"] = req.options.max_results
        if req.options and req.options.depth:
            payload["search_depth"] = req.options.depth
        if req.filters and req.filters.lang:
            payload["lang"] = req.filters.lang
        if req.filters and req.filters.include_domains:
            payload["include_domains"] = req.filters.include_domains
        if req.filters and req.filters.exclude_domains:
            payload["exclude_domains"] = req.filters.exclude_domains
        url = f"{self.base_url}/search"
        r = await self._request_with_retry("POST", url, headers=headers, json=payload)
        if r.status_code >= 400:
            raise ProviderError(r.status_code, f"tavily error: {r.text}")
        data = r.json()
        items = []
        for it in data.get("results", []):
            items.append(
                SearchResult(
                    url=it.get("url"),
                    title=it.get("title"),
                    snippet=it.get("content"),
                    result_type="web",
                    source="tavily",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "tavily-2025-10"},
                    provider_meta={"raw": it},
                )
            )
        return items

    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        headers = self._auth_headers()
        payload: Dict[str, Any] = {
            "urls": req.urls,
        }
        if req.options and req.options.extract_depth:
            payload["extract_depth"] = req.options.extract_depth
        if req.options and req.options.format:
            payload["format"] = req.options.format
        url = f"{self.base_url}/extract"
        r = await self._request_with_retry("POST", url, headers=headers, json=payload)
        if r.status_code >= 400:
            raise ProviderError(r.status_code, f"tavily error: {r.text}")
        data = r.json()
        fmt = (req.options.format if req.options and req.options.format else "markdown")
        rights = {"cache_ok": True, "display_ok": True, "tos_version": "tavily-2025-10"}
        out: List[ExtractResult] = []
        # Tavily answers {"results": [{url, raw_content, ...}], "failed_results": [{url, error}]}. This parser read a
        # non-existent "items" key until 2026-10-23, so every production Tavily extract returned no items.
        for it in data.get("results") or data.get("items") or []:
            content = it.get("raw_content") if it.get("raw_content") is not None else it.get("content", "")
            out.append(
                ExtractResult(
                    url=it.get("url"),
                    title=it.get("title"),
                    content=content or "",
                    content_type=it.get("content_type") or ("text/markdown" if fmt == "markdown" else "text/plain"),
                    content_tokens=it.get("content_tokens"),
                    language=it.get("language"),
                    fetched_at=it.get("fetched_at"),
                    rights=rights,
                    provider_meta={k: v for k, v in it.items() if k not in ("raw_content", "content")},
                )
            )
        for it in data.get("failed_results") or []:
            out.append(
                ExtractResult(
                    url=it.get("url") or "",
                    content="",
                    content_type="error",
                    rights={"cache_ok": False, "display_ok": False},
                    provider_meta={"error": str(it.get("error") or "tavily_failed")[:300]},
                )
            )
        return out

    async def map_site(self, url_in: str, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        headers = self._auth_headers()
        payload = {"url": url_in}
        if options:
            payload.update(options)
        r = await self._request_with_retry("POST", f"{self.base_url}/map", headers=headers, json=payload)
        if r.status_code >= 400:
            raise ProviderError(r.status_code, f"tavily map error: {r.text}")
        return r.json()

    async def crawl_site(self, seed_urls: List[str], instructions: Optional[str], limits: Optional[Dict[str, Any]], options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        headers = self._auth_headers()
        payload = {"seed_urls": seed_urls}
        if instructions:
            payload["instructions"] = instructions
        if limits:
            payload["limits"] = limits
        if options:
            payload["options"] = options
        r = await self._request_with_retry("POST", f"{self.base_url}/crawl", headers=headers, json=payload)
        if r.status_code >= 400:
            raise ProviderError(r.status_code, f"tavily crawl error: {r.text}")
        return r.json()
