"""Unit tests for A8 category-specific response schemas."""

import pytest
from gateway.models.models import (
    CostInfo,
    WebResult,
    NewsArticle,
    GatewayResponse,
    SearchResponse,
    ExtractResponse,
    ExtractResult,
    ResultType,
)


class TestResultTypes:
    """Test ResultType enum values."""

    def test_result_type_values(self):
        """ResultType enum should have expected values."""
        assert ResultType.WEB_RESULTS.value == "web_results"
        assert ResultType.NEWS_ARTICLES.value == "news_articles"
        assert ResultType.EXTRACTED_CONTENT.value == "extracted_content"


class TestCostInfo:
    """Test CostInfo model."""

    def test_cost_info_valid(self):
        """Valid CostInfo model."""
        cost = CostInfo(unit="request", value=1.0, usd_estimate=0.003)
        assert cost.unit == "request"
        assert cost.value == 1.0
        assert cost.usd_estimate == 0.003

    def test_cost_info_credit(self):
        """CostInfo with credit units."""
        cost = CostInfo(unit="credit", value=2.0, usd_estimate=0.016)
        assert cost.unit == "credit"
        assert cost.value == 2.0


class TestWebResult:
    """Test WebResult model."""

    def test_web_result_minimal(self):
        """Minimal WebResult with only url."""
        result = WebResult(url="https://example.com")
        assert result.url == "https://example.com"
        assert result.title is None
        assert result.snippet is None

    def test_web_result_full(self):
        """WebResult with all fields."""
        result = WebResult(
            url="https://example.com/page",
            title="Example Page",
            snippet="This is a test snippet",
            source="example.com",
            favicon="https://example.com/favicon.ico",
            score=0.95,
        )
        assert result.title == "Example Page"
        assert result.score == 0.95


class TestNewsArticle:
    """Test NewsArticle model."""

    def test_news_article_minimal(self):
        """Minimal NewsArticle."""
        article = NewsArticle(url="https://news.example.com/story")
        assert article.url == "https://news.example.com/story"

    def test_news_article_full(self):
        """NewsArticle with all fields."""
        article = NewsArticle(
            url="https://news.example.com/story",
            title="Breaking News",
            snippet="Latest news update",
            source="Example News",
            published_at="2025-12-14T12:00:00Z",
            image_url="https://news.example.com/img.jpg",
            author="John Doe",
        )
        assert article.title == "Breaking News"
        assert article.published_at == "2025-12-14T12:00:00Z"
        assert article.author == "John Doe"


class TestGatewayResponse:
    """Test GatewayResponse base envelope."""

    def test_gateway_response_valid(self):
        """Valid GatewayResponse."""
        resp = GatewayResponse(
            success=True,
            operation="search:web",
            provider="brave",
            request_id="abc-123",
            latency_ms=150,
            cached=False,
            result_type="web_results",
        )
        assert resp.success is True
        assert resp.operation == "search:web"
        assert resp.provider == "brave"
        assert resp.latency_ms == 150
        assert resp.cached is False

    def test_gateway_response_cached(self):
        """GatewayResponse with cached=True."""
        resp = GatewayResponse(
            success=True,
            operation="extract:web",
            provider="tavily",
            request_id="def-456",
            latency_ms=5,
            cached=True,
            result_type="extracted_content",
        )
        assert resp.cached is True


class TestSearchResponse:
    """Test SearchResponse model."""

    def test_search_response_web_results(self):
        """SearchResponse with web results."""
        resp = SearchResponse(
            success=True,
            operation="search:web",
            provider="brave",
            request_id="test-123",
            latency_ms=200,
            cached=False,
            result_type="web_results",
            results=[
                {"url": "https://example.com/a", "title": "A"},
                {"url": "https://example.com/b", "title": "B"},
            ],
            items_count=2,
            cost=CostInfo(unit="request", value=1.0, usd_estimate=0.003),
            client_id="test-client",
            action="search",
        )
        assert resp.result_type == "web_results"
        assert resp.items_count == 2
        assert len(resp.results) == 2
        assert resp.cost.unit == "request"

    def test_search_response_news(self):
        """SearchResponse with news articles."""
        resp = SearchResponse(
            success=True,
            operation="search:news",
            provider="brave",
            request_id="news-456",
            latency_ms=180,
            cached=False,
            result_type="news_articles",
            results=[],
            items_count=0,
            cost=CostInfo(unit="request", value=1.0, usd_estimate=0.0),
        )
        assert resp.result_type == "news_articles"
        assert resp.operation == "search:news"

    def test_search_response_serialization(self):
        """SearchResponse serializes correctly."""
        resp = SearchResponse(
            success=True,
            operation="search:web",
            provider="brave",
            request_id="ser-789",
            latency_ms=100,
            cached=False,
            result_type="web_results",
            results=[],
            items_count=0,
            cost=CostInfo(unit="request", value=1.0, usd_estimate=0.0),
        )
        data = resp.model_dump()
        assert "success" in data
        assert "operation" in data
        assert "result_type" in data
        assert "cost" in data
        assert data["cost"]["unit"] == "request"


class TestExtractResponse:
    """Test ExtractResponse model."""

    def test_extract_response_valid(self):
        """Valid ExtractResponse."""
        resp = ExtractResponse(
            success=True,
            operation="extract:web",
            provider="tavily",
            request_id="ext-123",
            latency_ms=500,
            cached=False,
            result_type="extracted_content",
            items=[
                {"url": "https://example.com", "title": "Test", "content": "Hello", "content_type": "text"},
            ],
            items_count=1,
            cost=CostInfo(unit="credit", value=1.0, usd_estimate=0.008),
            client_id="test-client",
            action="extract",
        )
        assert resp.result_type == "extracted_content"
        assert resp.items_count == 1
        assert resp.cost.unit == "credit"

    def test_extract_response_serialization(self):
        """ExtractResponse serializes correctly."""
        resp = ExtractResponse(
            success=True,
            operation="extract:web",
            provider="headless_playwright",
            request_id="ext-ser-456",
            latency_ms=1500,
            cached=False,
            result_type="extracted_content",
            items=[],
            items_count=0,
            cost=CostInfo(unit="request", value=1.0, usd_estimate=0.0),
        )
        data = resp.model_dump()
        assert data["success"] is True
        assert data["operation"] == "extract:web"
        assert "items" in data
        assert "cost" in data
