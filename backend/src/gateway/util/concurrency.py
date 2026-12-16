"""
Concurrency Manager.

Provides per-provider concurrency limits using asyncio semaphores.
Ensures providers aren't overwhelmed with simultaneous requests.
"""

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ConcurrencyManager:
    """Manages per-provider concurrency limits using semaphores.
    
    Provides controlled execution of async tasks with configurable 
    limits per provider to prevent overwhelming external services.
    """
    
    def __init__(self, default_limit: int = 5):
        """Initialize concurrency manager.
        
        Args:
            default_limit: Default concurrency limit per provider
        """
        self.default_limit = default_limit
        self._semaphores: Dict[str, asyncio.Semaphore] = {}
        self._provider_limits: Dict[str, int] = {}
    
    def set_provider_limit(self, provider: str, limit: int) -> None:
        """Set a custom concurrency limit for a provider.
        
        Args:
            provider: Provider name
            limit: Maximum concurrent requests
        """
        self._provider_limits[provider] = limit
        # Reset semaphore so next access creates new one with correct limit
        if provider in self._semaphores:
            del self._semaphores[provider]
    
    def get_limit(self, provider: str) -> int:
        """Get the concurrency limit for a provider.
        
        Args:
            provider: Provider name
        
        Returns:
            Concurrency limit for this provider
        """
        return self._provider_limits.get(provider, self.default_limit)
    
    def _get_semaphore(self, provider: str) -> asyncio.Semaphore:
        """Get or create semaphore for a provider.
        
        Args:
            provider: Provider name
        
        Returns:
            Semaphore for this provider
        """
        if provider not in self._semaphores:
            limit = self.get_limit(provider)
            self._semaphores[provider] = asyncio.Semaphore(limit)
            logger.debug(f"Created semaphore for {provider} with limit {limit}")
        return self._semaphores[provider]
    
    async def run_with_limit(
        self, 
        provider: str, 
        coro: Awaitable[T],
    ) -> T:
        """Run a coroutine with provider concurrency limit.
        
        Args:
            provider: Provider name for limit lookup
            coro: Coroutine to execute
        
        Returns:
            Result of the coroutine
        """
        semaphore = self._get_semaphore(provider)
        async with semaphore:
            return await coro
    
    async def run_batch(
        self,
        tasks: list[tuple[str, Awaitable[T]]],
        max_concurrent: Optional[int] = None,
    ) -> list[T]:
        """Run multiple tasks with a shared concurrency limit.
        
        Args:
            tasks: List of (provider, coroutine) tuples
            max_concurrent: Override limit for this batch (None = use per-provider limits)
        
        Returns:
            List of results in same order as input
        """
        if max_concurrent:
            # Use a single semaphore for the entire batch
            sem = asyncio.Semaphore(max_concurrent)
            
            async def limited(coro: Awaitable[T]) -> T:
                async with sem:
                    return await coro
            
            return await asyncio.gather(*[limited(coro) for _, coro in tasks])
        else:
            # Use per-provider limits
            return await asyncio.gather(*[
                self.run_with_limit(provider, coro) 
                for provider, coro in tasks
            ])


# Default concurrency manager instance
_default_manager: Optional[ConcurrencyManager] = None


def get_concurrency_manager() -> ConcurrencyManager:
    """Get the default concurrency manager."""
    global _default_manager
    if _default_manager is None:
        _default_manager = ConcurrencyManager()
    return _default_manager
