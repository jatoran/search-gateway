"""Unit tests for page type detection."""

import pytest
from gateway.util.page_detector import (
    PageType,
    PageTypeDetector,
    DetectionResult,
    detect_page_type,
    get_default_detector,
)


class TestPageTypeDetector:
    """Test PageTypeDetector classification."""

    def test_static_html_page(self):
        """Normal static HTML page should be detected as static."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>Example Page</title></head>
        <body>
            <h1>Welcome to Example</h1>
            <p>This is a normal static page with plenty of content. Lorem ipsum dolor sit amet,
            consectetur adipiscing elit. Sed do eiusmod tempor incididunt ut labore et dolore
            magna aliqua. Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris
            nisi ut aliquip ex ea commodo consequat. Duis aute irure dolor in reprehenderit
            in voluptate velit esse cillum dolore eu fugiat nulla pariatur. Excepteur sint
            occaecat cupidatat non proident, sunt in culpa qui officia deserunt mollit anim
            id est laborum. More filler content to ensure we reach the threshold required.</p>
            <p>More content here to ensure we meet the threshold for static classification.
            This paragraph adds even more visible text content to make sure the detector
            properly identifies this as a fully-rendered static HTML page. We want to make
            absolutely certain that there is enough textual content here.</p>
            <footer>Copyright 2024. All rights reserved. Contact us for more information.</footer>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type == PageType.STATIC
        assert result.confidence >= 0.7
        assert result.recommendation == "use_static"

    def test_react_spa_empty_root(self):
        """React SPA with empty root div should be JS_HEAVY."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>React App</title></head>
        <body>
            <div id="root"></div>
            <script src="/static/js/main.js"></script>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type == PageType.JS_HEAVY
        assert result.signals.get("spa_markers") is True
        assert result.recommendation == "use_playwright"

    def test_nextjs_spa_marker(self):
        """Next.js page with __NEXT_DATA__ should be detected."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>Next.js App</title></head>
        <body>
            <div id="__next"></div>
            <script id="__NEXT_DATA__" type="application/json">{"props":{}}</script>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type in (PageType.JS_HEAVY, PageType.AMBIGUOUS)
        assert result.signals.get("spa_markers") is True

    def test_vue_app_marker(self):
        """Vue app with id=app should be detected."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>Vue App</title></head>
        <body>
            <div id="app"></div>
            <script src="/app.js"></script>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type == PageType.JS_HEAVY
        assert result.signals.get("spa_markers") is True

    def test_angular_app_marker(self):
        """Angular app with ng-app should be detected."""
        html = """
        <!DOCTYPE html>
        <html ng-app="myApp" ng-version="15.0.0">
        <head><title>Angular App</title></head>
        <body>
            <app-root></app-root>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type in (PageType.JS_HEAVY, PageType.AMBIGUOUS)
        assert result.signals.get("spa_markers") is True

    def test_cloudflare_challenge(self):
        """Cloudflare challenge page should be BLOCKED."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>Just a moment...</title></head>
        <body>
            <div class="cf-browser-verification">
                <p>Checking your browser before accessing example.com.</p>
                <p>Please wait...</p>
                <p>Cloudflare Ray ID: abc123</p>
            </div>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type == PageType.BLOCKED
        assert result.signals.get("blocked_patterns") is True
        assert result.recommendation == "retry_with_headers"

    def test_captcha_page(self):
        """Captcha challenge should be BLOCKED."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>Security Check</title></head>
        <body>
            <h1>Verify you are human</h1>
            <div class="captcha-container">
                <p>Please complete the captcha below to continue.</p>
            </div>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type == PageType.BLOCKED

    def test_http_403_error(self):
        """HTTP 403 should be BLOCKED."""
        html = "<html><body>Access Denied</body></html>"
        result = detect_page_type(html, status_code=403)
        assert result.page_type == PageType.BLOCKED
        assert result.confidence >= 0.8
        assert result.signals.get("http_403") is True

    def test_http_503_error(self):
        """HTTP 503 should be BLOCKED."""
        html = "<html><body>Service Unavailable</body></html>"
        result = detect_page_type(html, status_code=503)
        assert result.page_type == PageType.BLOCKED
        assert result.signals.get("http_503") is True

    def test_very_short_response(self):
        """Very short response should be AMBIGUOUS."""
        html = "<html><body>Loading</body></html>"
        result = detect_page_type(html)
        assert result.page_type in (PageType.AMBIGUOUS, PageType.JS_HEAVY)

    def test_loading_placeholder(self):
        """Page with loading placeholder should be JS_HEAVY."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>App</title></head>
        <body>
            <div class="loading">
                <div class="spinner"></div>
                <p>Loading...</p>
            </div>
        </body>
        </html>
        """
        result = detect_page_type(html)
        assert result.page_type in (PageType.JS_HEAVY, PageType.AMBIGUOUS)

    def test_ssr_react_with_content(self):
        """SSR React with actual content - will have SPA markers but may have content."""
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>SSR React App</title></head>
        <body>
            <div id="root" data-reactroot="">
                <header>Welcome to Our Site</header>
                <main>
                    <h1>Server-Side Rendered React</h1>
                    <p>This page has been server-side rendered and contains actual content.
                    The content is fully visible without JavaScript. Lorem ipsum dolor sit amet,
                    consectetur adipiscing elit. Sed do eiusmod tempor incididunt ut labore.
                    More content to reach threshold. Vestibulum ante ipsum primis in faucibus
                    orci luctus et ultrices posuere cubilia curae. Donec velit neque, auctor
                    sit amet aliquam vel, ullamcorper sit amet ligula. Praesent sapien massa.</p>
                    <p>More paragraphs with substantial content that should meet our thresholds.
                    Additional text here to ensure we have enough content for proper detection.
                    The detector should see this as having meaningful content despite SPA markers.</p>
                </main>
            </div>
        </body>
        </html>
        """
        result = detect_page_type(html)
        # SSR React has markers - it could be JS_HEAVY, AMBIGUOUS, or even STATIC if well-rendered
        # The key point is we detected the markers
        assert result.signals.get("spa_markers") is True


class TestDetectionResult:
    """Test DetectionResult dataclass."""

    def test_default_recommendation_static(self):
        """Static page should recommend use_static."""
        result = DetectionResult(page_type=PageType.STATIC, confidence=0.9)
        assert result.recommendation == "use_static"

    def test_default_recommendation_js_heavy(self):
        """JS-heavy page should recommend use_playwright."""
        result = DetectionResult(page_type=PageType.JS_HEAVY, confidence=0.9)
        assert result.recommendation == "use_playwright"

    def test_default_recommendation_blocked(self):
        """Blocked page should recommend retry_with_headers."""
        result = DetectionResult(page_type=PageType.BLOCKED, confidence=0.9)
        assert result.recommendation == "retry_with_headers"


class TestConvenienceFunctions:
    """Test module-level convenience functions."""

    def test_get_default_detector_singleton(self):
        """Default detector should be a singleton."""
        d1 = get_default_detector()
        d2 = get_default_detector()
        assert d1 is d2

    def test_detect_page_type_function(self):
        """detect_page_type should work."""
        result = detect_page_type("<html><body>Test</body></html>")
        assert isinstance(result, DetectionResult)
        assert isinstance(result.page_type, PageType)
