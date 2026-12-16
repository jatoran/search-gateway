"""
Unit tests for Firecrawl adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.adapters.firecrawl import FirecrawlAdapter
from gateway.adapters.base import ProviderError


@pytest.fixture
def adapter():
    return FirecrawlAdapter(api_key="test_key")


@pytest.fixture
def adapter_no_key():
    return FirecrawlAdapter()


class TestFirecrawlAdapter:
    """Tests for FirecrawlAdapter."""
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "extract:web" in caps["ops"]
        assert "map:site" in caps["ops"]
        assert "crawl:site" in caps["ops"]
        assert "extract:structured" in caps["ops"]
    
    @pytest.mark.asyncio
    async def test_scrape(self, adapter):
        """Test scraping a single URL."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "success": True,
            "data": {
                "markdown": "# Test Page\n\nThis is content.",
                "metadata": {
                    "title": "Test Page",
                    "sourceURL": "https://example.com/page",
                },
                "links": ["https://example.com/link1", "https://example.com/link2"],
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.scrape("https://example.com/page")
            
            assert result.title == "Test Page"
            assert "# Test Page" in result.content
            assert result.content_type == "text/markdown"
    
    @pytest.mark.asyncio
    async def test_scrape_requires_api_key(self, adapter_no_key):
        """Test that scrape raises error without API key."""
        with pytest.raises(ProviderError) as exc_info:
            await adapter_no_key.scrape("https://example.com")
        
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_map_site(self, adapter):
        """Test site mapping to discover URLs."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "success": True,
            "links": [
                "https://example.com/page1",
                "https://example.com/page2",
                "https://example.com/page3",
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.map_site("https://example.com")
            
            assert result["success"] is True
            assert len(result["links"]) == 3
            assert result["count"] == 3
    
    @pytest.mark.asyncio
    async def test_crawl_start(self, adapter):
        """Test starting an async crawl job."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "success": True,
            "id": "job_123456",
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            job_id = await adapter.crawl_start("https://example.com")
            
            assert job_id == "job_123456"
    
    @pytest.mark.asyncio
    async def test_crawl_status(self, adapter):
        """Test checking crawl job status."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": "completed",
            "data": [
                {"url": "https://example.com/page1", "markdown": "Content 1"},
                {"url": "https://example.com/page2", "markdown": "Content 2"},
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            status = await adapter.crawl_status("job_123456")
            
            assert status["status"] == "completed"
            assert len(status["data"]) == 2
    
    @pytest.mark.asyncio
    async def test_scrape_handles_failure(self, adapter):
        """Test that scrape handles API failures correctly."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "success": False,
            "error": "Failed to fetch page",
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            with pytest.raises(ProviderError) as exc_info:
                await adapter.scrape("https://example.com")
            
            assert "Failed to fetch page" in str(exc_info.value)
