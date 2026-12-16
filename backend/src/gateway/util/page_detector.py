"""
Page Type Detector.

Analyzes HTML content to determine if a page requires JavaScript rendering.
Used to optimize fetch strategy - avoiding expensive Playwright calls for static pages.
"""

import re
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)


class PageType(str, Enum):
    """Classification of page rendering requirements."""
    STATIC = "static"           # Traditional server-rendered HTML
    JS_HEAVY = "js_heavy"       # Requires JS execution (React, Vue, etc.)
    AMBIGUOUS = "ambiguous"     # Uncertain - may need fallback
    BLOCKED = "blocked"         # Bot detection triggered


@dataclass
class DetectionResult:
    """Result of page type detection."""
    page_type: PageType
    confidence: float  # 0.0 - 1.0
    signals: Dict[str, bool] = field(default_factory=dict)
    recommendation: str = ""
    
    def __post_init__(self):
        if not self.recommendation:
            self.recommendation = {
                PageType.STATIC: "use_static",
                PageType.JS_HEAVY: "use_playwright",
                PageType.AMBIGUOUS: "try_static_then_fallback",
                PageType.BLOCKED: "retry_with_headers",
            }.get(self.page_type, "use_static")


class PageTypeDetector:
    """Detect if a page requires JavaScript rendering.
    
    Uses multiple signals to classify pages:
    - SPA framework markers (React, Vue, Angular, etc.)
    - Bot blocking patterns (Cloudflare, captcha)
    - Content-to-script ratio
    - Placeholder/loading patterns
    """
    
    # SPA framework markers - indicate JS rendering required
    SPA_MARKERS: List[str] = [
        '<div id="root"></div>',
        '<div id="root">',
        '<div id="app"></div>',
        '<div id="app">',
        '<div id="__next">',
        '<div id="__next"></div>',
        '__NEXT_DATA__',
        '__NUXT__',
        '__GATSBY',
        'window.__INITIAL_STATE__',
        'window.__PRELOADED_STATE__',
        'data-reactroot',
        'data-reactid',
        'ng-app',
        'ng-version',
        'data-v-',  # Vue scoped styles
        '_app.js',
        'chunks/pages/',
        'ember-view',
        'data-ember',
    ]
    
    # Patterns that indicate bot blocking/challenges
    BLOCKED_PATTERNS: List[str] = [
        'captcha',
        'cf-browser-verification',
        'challenge-running', 
        'challenge-form',
        'enable javascript',
        'javascript required',
        'browser check',
        'please wait',
        'just a moment',
        'checking your browser',
        'ddos protection',
        'cloudflare ray id',
        'attention required',
        'access denied',
        'bot detected',
        'verify you are human',
        'security check',
    ]
    
    # Loading/placeholder patterns that suggest incomplete render
    PLACEHOLDER_PATTERNS: List[str] = [
        'loading...',
        'please wait...',
        '<div class="loading"',
        '<div class="spinner"',
        'skeleton-loading',
        'shimmer',
        'data-loading',
    ]
    
    # Minimum content length to consider page "rendered"
    MIN_CONTENT_THRESHOLD: int = 500
    
    # Minimum text-to-HTML ratio for "meaningful" content
    MIN_TEXT_RATIO: float = 0.02
    
    def __init__(
        self,
        min_content_threshold: int = 500,
        min_text_ratio: float = 0.02,
    ):
        """Initialize detector with configurable thresholds.
        
        Args:
            min_content_threshold: Minimum visible text chars for "static" classification
            min_text_ratio: Minimum ratio of text to HTML for meaningful content
        """
        self.min_content_threshold = min_content_threshold
        self.min_text_ratio = min_text_ratio
    
    def _extract_text(self, html: str) -> str:
        """Extract visible text from HTML (simple version)."""
        # Remove script and style content
        text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
        # Remove HTML tags
        text = re.sub(r'<[^>]+>', ' ', text)
        # Normalize whitespace
        text = re.sub(r'\s+', ' ', text).strip()
        return text
    
    def _count_scripts(self, html: str) -> int:
        """Count number of script tags."""
        return len(re.findall(r'<script', html, re.IGNORECASE))
    
    def _has_patterns(self, html: str, patterns: List[str]) -> List[str]:
        """Check which patterns are present in HTML."""
        html_lower = html.lower()
        return [p for p in patterns if p.lower() in html_lower]
    
    def detect(
        self, 
        html: str, 
        status_code: int = 200,
        content_type: Optional[str] = None,
    ) -> DetectionResult:
        """Analyze HTML to determine page type.
        
        Args:
            html: Raw HTML content
            status_code: HTTP status code from fetch
            content_type: Optional Content-Type header
        
        Returns:
            DetectionResult with page type, confidence, and signals
        """
        signals: Dict[str, bool] = {}
        html_len = len(html)
        
        # Handle error status codes
        if status_code == 403:
            signals["http_403"] = True
            return DetectionResult(
                page_type=PageType.BLOCKED,
                confidence=0.9,
                signals=signals,
            )
        
        if status_code == 503:
            signals["http_503"] = True
            return DetectionResult(
                page_type=PageType.BLOCKED,
                confidence=0.8,
                signals=signals,
            )
        
        if status_code >= 400:
            signals[f"http_{status_code}"] = True
            return DetectionResult(
                page_type=PageType.BLOCKED,
                confidence=0.7,
                signals=signals,
            )
        
        # Check for very short response (likely not rendered)
        if html_len < 200:
            signals["very_short_response"] = True
            return DetectionResult(
                page_type=PageType.AMBIGUOUS,
                confidence=0.6,
                signals=signals,
            )
        
        # Check for blocking patterns
        blocked_matches = self._has_patterns(html, self.BLOCKED_PATTERNS)
        if blocked_matches:
            signals["blocked_patterns"] = True
            signals["blocked_matches"] = True  # Simplified for signal dict
            logger.info(f"Detected blocking patterns: {blocked_matches[:3]}")
            return DetectionResult(
                page_type=PageType.BLOCKED,
                confidence=0.85,
                signals=signals,
            )
        
        # Check for SPA markers
        spa_matches = self._has_patterns(html, self.SPA_MARKERS)
        if spa_matches:
            signals["spa_markers"] = True
            logger.debug(f"Detected SPA markers: {spa_matches[:3]}")
        
        # Extract text content
        text = self._extract_text(html)
        text_len = len(text)
        signals["text_length"] = text_len > self.min_content_threshold
        
        # Calculate text-to-HTML ratio
        text_ratio = text_len / html_len if html_len > 0 else 0
        signals["good_text_ratio"] = text_ratio >= self.min_text_ratio
        
        # Count script tags
        script_count = self._count_scripts(html)
        signals["many_scripts"] = script_count > 10
        
        # Check for placeholder patterns
        placeholder_matches = self._has_patterns(html, self.PLACEHOLDER_PATTERNS)
        if placeholder_matches:
            signals["placeholder_patterns"] = True
        
        # Decision logic
        if signals.get("spa_markers"):
            # SPA detected
            if text_len < self.min_content_threshold:
                # SPA with little content = needs JS
                return DetectionResult(
                    page_type=PageType.JS_HEAVY,
                    confidence=0.9,
                    signals=signals,
                )
            else:
                # SPA but has content (maybe SSR'd React/Next.js)
                return DetectionResult(
                    page_type=PageType.AMBIGUOUS,
                    confidence=0.6,
                    signals=signals,
                )
        
        if text_len < self.min_content_threshold:
            # Little content, no SPA markers
            if signals.get("placeholder_patterns"):
                return DetectionResult(
                    page_type=PageType.JS_HEAVY,
                    confidence=0.75,
                    signals=signals,
                )
            return DetectionResult(
                page_type=PageType.AMBIGUOUS,
                confidence=0.5,
                signals=signals,
            )
        
        if text_ratio < self.min_text_ratio and script_count > 5:
            # Very script-heavy page
            return DetectionResult(
                page_type=PageType.AMBIGUOUS,
                confidence=0.55,
                signals=signals,
            )
        
        # Good content, no SPA markers = static page
        return DetectionResult(
            page_type=PageType.STATIC,
            confidence=0.85,
            signals=signals,
        )


# Default detector instance
_default_detector: Optional[PageTypeDetector] = None


def get_default_detector() -> PageTypeDetector:
    """Get or create the default page type detector."""
    global _default_detector
    if _default_detector is None:
        _default_detector = PageTypeDetector()
    return _default_detector


def detect_page_type(html: str, status_code: int = 200) -> DetectionResult:
    """Convenience function to detect page type.
    
    Args:
        html: Raw HTML content
        status_code: HTTP status code from fetch
    
    Returns:
        DetectionResult with classification and confidence
    """
    return get_default_detector().detect(html, status_code)
