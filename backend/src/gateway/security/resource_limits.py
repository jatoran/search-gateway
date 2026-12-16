"""
Resource Limits Configuration.

Centralized configuration for request timeouts, response sizes, 
and concurrency limits to prevent resource exhaustion attacks.
"""

import os
from dataclasses import dataclass
from typing import Optional


@dataclass
class ResourceLimits:
    """Configurable resource limits for fetch operations.
    
    These limits help prevent:
    - Denial of Service via slow responses
    - Memory exhaustion via large responses
    - Resource starvation via too many concurrent requests
    """
    
    # Timeouts (seconds)
    request_timeout_default: float = 15.0
    request_timeout_max: float = 60.0
    request_timeout_min: float = 1.0
    
    # Response size limits (bytes)
    max_html_bytes: int = 10 * 1024 * 1024      # 10 MB
    max_pdf_bytes: int = 50 * 1024 * 1024       # 50 MB  
    max_json_bytes: int = 5 * 1024 * 1024       # 5 MB
    max_generic_bytes: int = 10 * 1024 * 1024   # 10 MB fallback
    
    # Request limits
    max_urls_per_extract: int = 20
    max_urls_per_batch: int = 100
    max_concurrent_per_client: int = 10
    max_query_length: int = 2000
    
    def effective_timeout(self, requested_ms: Optional[int]) -> float:
        """Get effective timeout, clamping to allowed range.
        
        Args:
            requested_ms: Requested timeout in milliseconds (from user)
        
        Returns:
            Effective timeout in seconds, within allowed bounds
        """
        if requested_ms is None:
            return self.request_timeout_default
        
        requested_sec = requested_ms / 1000.0
        return min(max(self.request_timeout_min, requested_sec), self.request_timeout_max)
    
    def max_bytes_for_content_type(self, content_type: str) -> int:
        """Get max response size based on content type.
        
        Args:
            content_type: HTTP Content-Type header value
        
        Returns:
            Maximum allowed response size in bytes
        """
        ct = (content_type or "").lower()
        
        if "html" in ct or "text" in ct:
            return self.max_html_bytes
        elif "pdf" in ct:
            return self.max_pdf_bytes
        elif "json" in ct:
            return self.max_json_bytes
        else:
            return self.max_generic_bytes


def load_limits_from_env() -> ResourceLimits:
    """Load resource limits from environment variables.
    
    Environment variables:
        FETCH_TIMEOUT_DEFAULT: Default timeout in seconds
        FETCH_TIMEOUT_MAX: Maximum allowed timeout in seconds
        MAX_RESPONSE_MB: Maximum response size in MB
        MAX_URLS_PER_EXTRACT: Maximum URLs per extract request
        MAX_CONCURRENT_PER_CLIENT: Maximum concurrent requests per client
    
    Returns:
        ResourceLimits with values from env or defaults
    """
    limits = ResourceLimits()
    
    if val := os.environ.get("FETCH_TIMEOUT_DEFAULT"):
        try:
            limits.request_timeout_default = float(val)
        except ValueError:
            pass
    
    if val := os.environ.get("FETCH_TIMEOUT_MAX"):
        try:
            limits.request_timeout_max = float(val)
        except ValueError:
            pass
    
    if val := os.environ.get("MAX_RESPONSE_MB"):
        try:
            mb = float(val)
            limits.max_html_bytes = int(mb * 1024 * 1024)
            limits.max_generic_bytes = int(mb * 1024 * 1024)
        except ValueError:
            pass
    
    if val := os.environ.get("MAX_URLS_PER_EXTRACT"):
        try:
            limits.max_urls_per_extract = int(val)
        except ValueError:
            pass
    
    if val := os.environ.get("MAX_CONCURRENT_PER_CLIENT"):
        try:
            limits.max_concurrent_per_client = int(val)
        except ValueError:
            pass
    
    return limits


# Default limits instance (loaded from environment)
DEFAULT_LIMITS = load_limits_from_env()
