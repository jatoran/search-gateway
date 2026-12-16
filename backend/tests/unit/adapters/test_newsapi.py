"""
Unit tests for NewsAPI adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.adapters.newsapi import NewsAPIAdapter
from gateway.adapters.base import ProviderError
from gateway.models.models import SearchRequestModel


@pytest.fixture
def adapter():
    return NewsAPIAdapter(api_key="test_key")


@pytest.fixture
def adapter_no_key():
    return NewsAPIAdapter()


class TestNewsAPIAdapter:
    """Tests for NewsAPIAdapter."""
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "search:news" in caps["ops"]
        assert "fetch:headlines" in caps["ops"]
    
    @pytest.mark.asyncio
    async def test_search_returns_news_articles(self, adapter):
        """Test that search returns NewsArticle objects."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": "ok",
            "totalResults": 2,
            "articles": [
                {
                    "source": {"id": "bbc-news", "name": "BBC News"},
                    "author": "John Doe",
                    "title": "Breaking News Story",
                    "description": "This is a breaking news story.",
                    "url": "https://bbc.com/news/story",
                    "urlToImage": "https://bbc.com/image.jpg",
                    "publishedAt": "2025-12-14T10:00:00Z",
                    "content": "Full content here...",
                },
                {
                    "source": {"id": None, "name": "Example News"},
                    "author": None,
                    "title": "Another Story",
                    "description": "Another description.",
                    "url": "https://example.com/story",
                    "urlToImage": None,
                    "publishedAt": "2025-12-14T09:00:00Z",
                    "content": None,
                },
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="breaking news")
            results = await adapter.search(req)
            
            assert len(results) == 2
            assert results[0].title == "Breaking News Story"
            assert results[0].source == "BBC News"
            assert results[0].author == "John Doe"
    
    @pytest.mark.asyncio
    async def test_search_requires_api_key(self, adapter_no_key):
        """Test that search raises error without API key."""
        req = SearchRequestModel(query="test")
        
        with pytest.raises(ProviderError) as exc_info:
            await adapter_no_key.search(req)
        
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_fetch_headlines(self, adapter):
        """Test fetching top headlines."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": "ok",
            "totalResults": 1,
            "articles": [
                {
                    "source": {"id": "cnn", "name": "CNN"},
                    "title": "Top Story",
                    "description": "The top story of the day.",
                    "url": "https://cnn.com/top",
                    "publishedAt": "2025-12-14T12:00:00Z",
                },
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            results = await adapter.fetch_headlines(country="us", category="technology")
            
            assert len(results) == 1
            assert results[0].title == "Top Story"
            assert results[0].source == "CNN"
    
    @pytest.mark.asyncio
    async def test_search_handles_api_errors(self, adapter):
        """Test that search handles API errors correctly."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": "error",
            "code": "rateLimited",
            "message": "Rate limit exceeded",
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="test")
            with pytest.raises(ProviderError) as exc_info:
                await adapter.search(req)
            
            assert "Rate limit exceeded" in str(exc_info.value)
