"""
URL Validator with SSRF Protection.

Validates URLs before fetching to prevent Server-Side Request Forgery (SSRF) attacks.
Includes DNS rebinding protection by resolving hostnames and checking resulting IPs.
"""

import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from typing import List, Optional, Set
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


@dataclass
class URLValidationResult:
    """Result of URL validation."""
    valid: bool
    url: str
    resolved_ip: Optional[str] = None
    reason: Optional[str] = None


class URLValidator:
    """SSRF-safe URL validator with DNS rebinding protection.
    
    Protects against:
    - Private IP access (127.x, 10.x, 172.16-31.x, 192.168.x)
    - Cloud metadata endpoints (169.254.169.254)
    - DNS rebinding attacks (resolves DNS before allowing)
    - Invalid URL schemes (only http/https allowed)
    """
    
    # Private/internal IP ranges to block
    BLOCKED_RANGES = [
        ipaddress.ip_network("0.0.0.0/8"),        # Current network
        ipaddress.ip_network("10.0.0.0/8"),       # Private Class A
        ipaddress.ip_network("127.0.0.0/8"),      # Loopback
        ipaddress.ip_network("169.254.0.0/16"),   # Link-local (AWS/GCP metadata)
        ipaddress.ip_network("172.16.0.0/12"),    # Private Class B
        ipaddress.ip_network("192.168.0.0/16"),   # Private Class C
        ipaddress.ip_network("224.0.0.0/4"),      # Multicast
        ipaddress.ip_network("240.0.0.0/4"),      # Reserved
        ipaddress.ip_network("::1/128"),          # IPv6 loopback
        ipaddress.ip_network("fc00::/7"),         # IPv6 private
        ipaddress.ip_network("fe80::/10"),        # IPv6 link-local
    ]
    
    # Cloud metadata endpoints (hostnames)
    BLOCKED_HOSTS: Set[str] = {
        "169.254.169.254",              # AWS/GCP/Azure/DigitalOcean metadata
        "metadata.google.internal",     # GCP
        "metadata.google",              # GCP alt
        "metadata",                     # Generic
        "instance-data",                # EC2 alt
        "instance-metadata",            # Generic
    }
    
    # Allowed URL schemes
    ALLOWED_SCHEMES: Set[str] = {"http", "https"}
    
    def __init__(
        self,
        allowed_domains: Optional[List[str]] = None,
        blocked_domains: Optional[List[str]] = None,
        allow_private: bool = False,
    ):
        """Initialize URL validator.
        
        Args:
            allowed_domains: If set, only these domains (and subdomains) are allowed
            blocked_domains: Domains (and subdomains) to always block
            allow_private: If True, allows private IPs (for testing only!)
        """
        self.allowed_domains = set(d.lower() for d in (allowed_domains or []))
        self.blocked_domains = set(d.lower() for d in (blocked_domains or []))
        self.allow_private = allow_private
    
    def _is_ip_blocked(self, ip_str: str) -> Optional[str]:
        """Check if IP address is in a blocked range.
        
        Returns:
            Blocked range description if blocked, None otherwise
        """
        try:
            ip = ipaddress.ip_address(ip_str)
            for blocked_range in self.BLOCKED_RANGES:
                if ip in blocked_range:
                    return str(blocked_range)
        except ValueError:
            pass
        return None
    
    def _check_host_is_ip(self, host: str) -> Optional[str]:
        """Check if hostname is actually an IP address.
        
        Returns:
            IP address string if host is an IP, None otherwise
        """
        try:
            ipaddress.ip_address(host)
            return host
        except ValueError:
            return None
    
    def validate(self, url: str, resolve_dns: bool = True) -> URLValidationResult:
        """Validate URL is safe to fetch.
        
        Args:
            url: URL to validate
            resolve_dns: If True, resolves DNS and validates resulting IP.
                        This protects against DNS rebinding attacks.
        
        Returns:
            URLValidationResult with validation status and details
        """
        # Parse URL
        try:
            parsed = urlparse(url)
        except Exception as e:
            logger.warning(f"URL parse failed: {url} - {e}")
            return URLValidationResult(False, url, reason=f"invalid_url: {e}")
        
        # Check scheme
        scheme = (parsed.scheme or "").lower()
        if scheme not in self.ALLOWED_SCHEMES:
            return URLValidationResult(
                False, url, 
                reason=f"invalid_scheme: '{scheme}' (allowed: {', '.join(self.ALLOWED_SCHEMES)})"
            )
        
        # Check host exists
        if not parsed.hostname:
            return URLValidationResult(False, url, reason="missing_host")
        
        host = parsed.hostname.lower()
        
        # Check blocked hosts (metadata endpoints)
        if host in self.BLOCKED_HOSTS:
            logger.warning(f"Blocked metadata endpoint: {url}")
            return URLValidationResult(False, url, reason="blocked_metadata_endpoint")
        
        # Check blocked domains
        for pattern in self.blocked_domains:
            if host == pattern or host.endswith("." + pattern):
                return URLValidationResult(False, url, reason=f"blocked_domain: {pattern}")
        
        # Check allowed domains (if allowlist is specified)
        if self.allowed_domains:
            if not any(host == d or host.endswith("." + d) for d in self.allowed_domains):
                return URLValidationResult(False, url, reason="domain_not_in_allowlist")
        
        # Check if host is already an IP address
        if ip_str := self._check_host_is_ip(host):
            if not self.allow_private:
                if blocked_range := self._is_ip_blocked(ip_str):
                    logger.warning(f"Blocked private IP in URL: {url}")
                    return URLValidationResult(
                        False, url, ip_str,
                        reason=f"private_ip: {ip_str} in {blocked_range}"
                    )
            return URLValidationResult(True, url, ip_str)
        
        # Resolve DNS and check IP (prevents DNS rebinding attacks)
        if resolve_dns:
            try:
                # Resolve to IP
                ip_str = socket.gethostbyname(host)
                
                # Check if resolved IP is in a blocked range
                if not self.allow_private:
                    if blocked_range := self._is_ip_blocked(ip_str):
                        logger.warning(f"DNS resolved to blocked IP: {url} -> {ip_str}")
                        return URLValidationResult(
                            False, url, ip_str,
                            reason=f"dns_resolved_to_private_ip: {ip_str} in {blocked_range}"
                        )
                
                return URLValidationResult(True, url, ip_str)
                
            except socket.gaierror as e:
                return URLValidationResult(False, url, reason=f"dns_resolution_failed: {e}")
            except Exception as e:
                return URLValidationResult(False, url, reason=f"dns_error: {e}")
        
        return URLValidationResult(True, url)
    
    def validate_batch(self, urls: List[str]) -> List[URLValidationResult]:
        """Validate multiple URLs.
        
        Args:
            urls: List of URLs to validate
        
        Returns:
            List of validation results in same order as input
        """
        return [self.validate(url) for url in urls]


# Default validator instance
_default_validator: Optional[URLValidator] = None


def get_default_validator() -> URLValidator:
    """Get or create the default URL validator."""
    global _default_validator
    if _default_validator is None:
        _default_validator = URLValidator()
    return _default_validator


def validate_url(url: str, resolve_dns: bool = True) -> URLValidationResult:
    """Convenience function to validate a URL using default settings.
    
    Args:
        url: URL to validate
        resolve_dns: Whether to resolve DNS and check IP
    
    Returns:
        URLValidationResult with validation status
    """
    return get_default_validator().validate(url, resolve_dns)


def is_safe_url(url: str) -> bool:
    """Quick check if URL is safe to fetch.
    
    Args:
        url: URL to check
    
    Returns:
        True if URL is safe to fetch, False otherwise
    """
    return validate_url(url).valid
