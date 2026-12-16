"""
Base adapter classes for Search Gateway providers.

Provides shared functionality including retry logic, error handling,
and standardized response formatting.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, TypeVar
from dataclasses import dataclass, field
from contextvars import ContextVar
import asyncio
import random
import logging

import httpx
from gateway.util.quota import upstream_call

logger = logging.getLogger(__name__)

T = TypeVar('T')


# ---------------------------------------------------------------------------
# Optional egress proxy (e.g. a VPN tunnel exposed by gluetun).
#
# Routing is resolved from two inputs:
#   * a per-provider default (AdapterConfig.use_proxy_default / catalog flag)
#   * a per-request override carried in this ContextVar, set at the API
#     boundary from the request's ``use_proxy`` option.
# The override wins when set (True/False); None means "fall back to default".
# ---------------------------------------------------------------------------
_proxy_override: ContextVar[Optional[bool]] = ContextVar("gateway_proxy_override", default=None)


def set_proxy_override(value: Optional[bool]) -> None:
    """Set the per-request proxy-routing override for the current async context."""
    _proxy_override.set(value)


def get_proxy_override() -> Optional[bool]:
    """Return the current per-request proxy-routing override (None if unset)."""
    return _proxy_override.get()


def resolve_proxy(proxy_url: Optional[str], use_proxy_default: bool) -> Optional[str]:
    """Resolve the egress proxy URL to use, or None for a direct connection.

    Returns ``proxy_url`` only when (a) a proxy is configured and (b) the
    effective decision — per-request override if present, otherwise the
    provider default — is to route through it.
    """
    if not proxy_url:
        return None
    override = _proxy_override.get()
    use = override if override is not None else use_proxy_default
    return proxy_url if use else None


class ProviderError(Exception):
    """Standard exception for provider errors."""
    
    def __init__(self, status_code: int, message: str, provider: str = "unknown"):
        super().__init__(message)
        self.status_code = status_code
        self.provider = provider


@dataclass
class AdapterConfig:
    """Configuration for an adapter, typically loaded from catalog."""
    name: str
    api_key: Optional[str] = None
    extra_keys: Dict[str, str] = field(default_factory=dict)
    timeout: float = 15.0
    max_retries: int = 2
    base_backoff: float = 0.3
    proxy: Optional[str] = None
    use_proxy_default: bool = False


class BaseAdapter(ABC):
    """
    Abstract base class for provider adapters.
    
    Provides:
    - Standardized retry logic with exponential backoff
    - Common error handling patterns
    - httpx async client management
    """
    
    name: str = "base"
    base_url: str = ""
    
    def __init__(self, config: Optional[AdapterConfig] = None):
        self.config = config or AdapterConfig(name=self.name)
        self._client: Optional[httpx.AsyncClient] = None
        self._proxy_client: Optional[httpx.AsyncClient] = None

    def _should_use_proxy(self) -> bool:
        """Whether the current request should egress through the configured proxy."""
        return resolve_proxy(self.config.proxy, self.config.use_proxy_default) is not None

    @property
    def client(self) -> httpx.AsyncClient:
        """Lazy-initialize the httpx client, routed through the egress proxy when
        the per-request override / provider default selects it."""
        if self._should_use_proxy():
            if self._proxy_client is None:
                self._proxy_client = httpx.AsyncClient(
                    timeout=self.config.timeout, proxy=self.config.proxy
                )
            return self._proxy_client
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout)
        return self._client
    
    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        """
        Return adapter capabilities.
        
        Returns:
            Dict with keys:
            - ops: List of supported operations (e.g., ["search:web", "search:news"])
            - filters_supported: List of filter names
            - options_supported: List of option names
        """
        ...
    
    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        max_retries: Optional[int] = None,
        non_retryable_codes: tuple = (400, 401, 403, 404),
        retry_timeouts: bool = True,
    ) -> httpx.Response:
        """
        Make HTTP request with retry logic.
        
        Implements exponential backoff with jitter for transient failures.
        Does not retry on client errors (4xx except 429).
        
        Args:
            method: HTTP method (GET, POST, etc.)
            url: Full URL to request
            headers: Optional headers dict
            params: Optional query params
            json: Optional JSON body
            max_retries: Override default retry count
            non_retryable_codes: Status codes that should not be retried
            retry_timeouts: False for calls whose timeout is an answer (an upstream that fetches a page for us and
                stalls on it stalls again), so one timeout ends the call

        Returns:
            httpx.Response object
        
        Raises:
            ProviderError: On final failure after retries
        """
        retries = max_retries if max_retries is not None else self.config.max_retries
        backoff = self.config.base_backoff
        attempt = 0
        last_error: Optional[Exception] = None
        
        while attempt <= retries:
            try:
                response = await upstream_call(
                    self.name, self.client.request, method, url, headers=headers, params=params, json=json
                )
                
                # Success or non-retryable error
                if response.status_code < 400 or response.status_code in non_retryable_codes:
                    return response
                
                # Rate limit - always retry with backoff
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        wait_time = min(int(retry_after), 60)
                    else:
                        wait_time = backoff + random.uniform(0, 0.5)
                    logger.warning(f"{self.name}: Rate limited, waiting {wait_time:.1f}s")
                    await asyncio.sleep(wait_time)
                    backoff *= 2
                    attempt += 1
                    continue
                
                # Server error - retry with backoff
                if response.status_code >= 500:
                    logger.warning(f"{self.name}: Server error {response.status_code}, retrying...")
                    await asyncio.sleep(backoff + random.uniform(0, 0.3))
                    backoff *= 2
                    attempt += 1
                    continue
                
                # Other error - return as-is
                return response
                
            except httpx.TimeoutException as e:
                last_error = e
                logger.warning(f"{self.name}: Timeout, attempt {attempt + 1}/{retries + 1}")
                if not retry_timeouts:
                    raise ProviderError(status_code=504, message=f"timed out after {self.config.timeout:g}s",
                                        provider=self.name)
                await asyncio.sleep(backoff)
                backoff *= 2
                attempt += 1
                
            except httpx.RequestError as e:
                last_error = e
                logger.warning(f"{self.name}: Request error: {e}, attempt {attempt + 1}/{retries + 1}")
                await asyncio.sleep(backoff)
                backoff *= 2
                attempt += 1
        
        # All retries exhausted
        raise ProviderError(
            status_code=503,
            message=f"Request failed after {retries + 1} attempts: {last_error}",
            provider=self.name
        )
    
    async def close(self):
        """Close the HTTP client(s)."""
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._proxy_client:
            await self._proxy_client.aclose()
            self._proxy_client = None


class NoAuthAdapter(BaseAdapter):
    """
    Base adapter for providers that don't require authentication.
    
    Suitable for: HackerNews, Lobste.rs, Wikipedia (with User-Agent), etc.
    """
    
    user_agent: str = "SearchGateway/1.0"
    
    def _default_headers(self) -> Dict[str, str]:
        """Return default headers including User-Agent."""
        return {"User-Agent": self.user_agent}
