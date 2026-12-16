"""
Unit tests for HackerNews adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import httpx

from gateway.adapters.hackernews import HackerNewsAdapter
from gateway.adapters.base import ProviderError
from gateway.models.models import SearchRequestModel


@pytest.fixture
def adapter():
    return HackerNewsAdapter()


class TestHackerNewsAdapter:
    """Tests for HackerNewsAdapter."""
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "search:news" in caps["ops"]
        assert "fetch:story" in caps["ops"]
        assert "fetch:top" in caps["ops"]
    
    @pytest.mark.asyncio
    async def test_search_returns_news_articles(self, adapter):
        """Test that search returns NewsArticle objects."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "hits": [
                {
                    "objectID": "12345",
                    "title": "Test Story",
                    "url": "https://example.com/story",
                    "author": "testuser",
                    "points": 100,
                    "num_comments": 42,
                    "created_at": "2025-12-14T10:00:00.000Z",
                },
                {
                    "objectID": "12346",
                    "title": "Another Story",
                    "url": None,  # Self-post, no external URL
                    "author": "user2",
                    "points": 50,
                    "num_comments": 10,
                    "created_at": "2025-12-14T09:00:00.000Z",
                    "story_text": "This is the story content.",
                },
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="python")
            results = await adapter.search(req)
            
            assert len(results) == 2
            assert results[0].title == "Test Story"
            assert results[0].url == "https://example.com/story"
            assert results[0].author == "testuser"
            assert results[0].provider_meta["raw"]["points"] == 100
            
            # Self-post should use HN link
            assert "news.ycombinator.com/item?id=12346" in results[1].url
    
    @pytest.mark.asyncio
    async def test_search_handles_errors(self, adapter):
        """Test that search raises ProviderError on failure."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="test")
            with pytest.raises(ProviderError) as exc_info:
                await adapter.search(req)
            
            assert exc_info.value.status_code == 500
            assert "hackernews" in exc_info.value.provider
    
    @pytest.mark.asyncio
    async def test_fetch_top_stories(self, adapter):
        """Test fetching top story IDs."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [12345, 12346, 12347, 12348, 12349]
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            ids = await adapter.fetch_top_stories(limit=3)
            
            assert len(ids) == 3
            assert ids == [12345, 12346, 12347]
    
    @pytest.mark.asyncio
    async def test_fetch_story(self, adapter):
        """Test fetching a single story."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": 12345,
            "type": "story",
            "title": "Test Story",
            "by": "testuser",
            "score": 100,
            "url": "https://example.com",
            "time": 1702550000,
            "kids": [12346, 12347],
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            story = await adapter.fetch_story(12345)
            
            assert story["id"] == 12345
            assert story["title"] == "Test Story"
            assert story["by"] == "testuser"
