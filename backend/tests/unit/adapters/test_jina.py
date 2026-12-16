"""
Unit tests for Jina AI adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.adapters.jina import JinaAdapter
from gateway.adapters.base import ProviderError
from gateway.models.models import SearchRequestModel, ExtractRequestModel


@pytest.fixture
def adapter():
    return JinaAdapter(api_key="test_key")


@pytest.fixture
def adapter_no_key():
    return JinaAdapter()


class TestJinaAdapter:
    """Tests for JinaAdapter."""

    @pytest.mark.asyncio
    async def test_gateway_extract_request_uses_each_url(self, adapter):
        response = MagicMock(status_code=200, text="Extracted content")
        adapter._request_with_retry = AsyncMock(return_value=response)
        request = ExtractRequestModel(urls=["https://example.com", "https://example.org"])
        results = await adapter.extract(request)
        assert [result.url for result in results] == request.urls
        assert [call.args[1] for call in adapter._request_with_retry.call_args_list] == [
            "https://r.jina.ai/https://example.com", "https://r.jina.ai/https://example.org",
        ]
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "extract:web" in caps["ops"]
        assert "search:web" in caps["ops"]
        assert "ai:grounding" in caps["ops"]
        assert "ai:segment" in caps["ops"]
        assert "ai:embed" in caps["ops"]
    
    @pytest.mark.asyncio
    async def test_extract_markdown(self, adapter):
        """Test extracting URL content as markdown."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = "# Test Article\n\nThis is the content."
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.extract("https://example.com/article")
            
            assert result.content == "# Test Article\n\nThis is the content."
            assert result.content_type == "text/markdown"
    
    @pytest.mark.asyncio
    async def test_extract_json(self, adapter):
        """Test extracting URL content as JSON."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 200,
            "status": 200,
            "data": {
                "url": "https://example.com/article",
                "title": "Test Article",
                "content": "This is the content.",
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.extract("https://example.com/article", format="json")
            
            assert result.title == "Test Article"
            assert "content" in result.content
    
    @pytest.mark.asyncio
    async def test_search(self, adapter):
        """Test search with full content extraction."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 200,
            "data": [
                {
                    "url": "https://example.com/1",
                    "title": "Result 1",
                    "content": "Full content from page 1...",
                },
                {
                    "url": "https://example.com/2",
                    "title": "Result 2",
                    "content": "Full content from page 2...",
                },
            ]
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="test query")
            results = await adapter.search(req)
            
            assert len(results) == 2
            assert results[0].title == "Result 1"
            assert results[0].provider_meta["full_content"] == "Full content from page 1..."
    
    @pytest.mark.asyncio
    async def test_search_requires_api_key(self, adapter_no_key):
        """Test that search raises error without API key."""
        req = SearchRequestModel(query="test")
        
        with pytest.raises(ProviderError) as exc_info:
            await adapter_no_key.search(req)
        
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_segment(self, adapter):
        """Test text segmentation."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "num_chunks": 3,
            "chunks": ["Chunk 1.", "Chunk 2.", "Chunk 3."],
            "num_tokens": 15,
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.segment("Long text to segment...")
            
            assert result["num_chunks"] == 3
    
    @pytest.mark.asyncio
    async def test_extract_handles_errors(self, adapter):
        """Test that extract raises ProviderError on failure."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            with pytest.raises(ProviderError) as exc_info:
                await adapter.extract("https://example.com")
            
            assert exc_info.value.status_code == 500
