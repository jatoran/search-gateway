"""
Unit tests for Lobste.rs adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.adapters.lobsters import LobstersAdapter
from gateway.adapters.base import ProviderError


@pytest.fixture
def adapter():
    return LobstersAdapter()


class TestLobstersAdapter:
    """Tests for LobstersAdapter."""
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "fetch:hottest" in caps["ops"]
        assert "fetch:newest" in caps["ops"]
        assert "fetch:active" in caps["ops"]
    
    @pytest.mark.asyncio
    async def test_fetch_hottest(self, adapter):
        """Test fetching hottest stories."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {
                "short_id": "abc123",
                "title": "Test Story",
                "url": "https://example.com/article",
                "score": 42,
                "comment_count": 15,
                "created_at": "2025-12-14T08:00:00Z",
                "submitter_user": "testuser",
                "tags": ["python", "programming"],
            },
            {
                "short_id": "def456",
                "title": "Another Story",
                "url": "",  # No external URL
                "score": 30,
                "comment_count": 8,
                "created_at": "2025-12-14T07:00:00Z",
                "submitter_user": {"username": "user2"},
                "tags": ["rust"],
            },
        ]
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            results = await adapter.fetch_hottest()
            
            assert len(results) == 2
            assert results[0].title == "Test Story"
            assert results[0].url == "https://example.com/article"
            assert results[0].provider_meta["raw"]["score"] == 42
            assert results[0].provider_meta["tags"] == ["python", "programming"]
    
    @pytest.mark.asyncio
    async def test_fetch_newest(self, adapter):
        """Test fetching newest stories."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {
                "short_id": "xyz789",
                "title": "New Story",
                "url": "https://example.com/new",
                "score": 5,
                "comment_count": 0,
                "created_at": "2025-12-14T12:00:00Z",
                "submitter_user": "newuser",
                "tags": ["go"],
            },
        ]
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            results = await adapter.fetch_newest()
            
            assert len(results) == 1
            assert results[0].title == "New Story"
    
    @pytest.mark.asyncio
    async def test_fetch_with_tag_filter(self, adapter):
        """Test fetching stories by tag."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = []
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            await adapter.fetch_hottest(tag="python")
            
            # Verify the URL includes the tag
            call_args = mock_req.call_args
            assert "/t/python" in call_args[0][1]
    
    @pytest.mark.asyncio
    async def test_fetch_handles_errors(self, adapter):
        """Test that fetch raises ProviderError on failure."""
        mock_response = MagicMock()
        mock_response.status_code = 503
        mock_response.text = "Service Unavailable"
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            with pytest.raises(ProviderError) as exc_info:
                await adapter.fetch_hottest()
            
            assert exc_info.value.status_code == 503
            assert "lobsters" in exc_info.value.provider
