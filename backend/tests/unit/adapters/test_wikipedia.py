"""
Unit tests for Wikipedia adapter.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.adapters.wikipedia import WikipediaAdapter
from gateway.adapters.base import ProviderError
from gateway.models.models import SearchRequestModel


@pytest.fixture
def adapter():
    return WikipediaAdapter()


class TestWikipediaAdapter:
    """Tests for WikipediaAdapter."""
    
    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "search:wiki" in caps["ops"]
        assert "extract:article" in caps["ops"]
        assert "fetch:page" in caps["ops"]
    
    def test_custom_language(self):
        """Test adapter initialization with custom language."""
        adapter = WikipediaAdapter(lang="de")
        assert adapter.lang == "de"
        assert "de.wikipedia.org" in adapter.base_url
    
    @pytest.mark.asyncio
    async def test_search_returns_results(self, adapter):
        """Test that search returns SearchResult objects."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "query": {
                "search": [
                    {
                        "pageid": 12345,
                        "title": "Python (programming language)",
                        "snippet": "Python is a high-level <span class=\"searchmatch\">programming</span> language",
                        "wordcount": 5000,
                        "timestamp": "2025-12-14T10:00:00Z",
                    },
                    {
                        "pageid": 12346,
                        "title": "Pythonidae",
                        "snippet": "The Pythonidae are a family of nonvenomous snakes",
                        "wordcount": 3000,
                        "timestamp": "2025-12-13T08:00:00Z",
                    },
                ]
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="python")
            results = await adapter.search(req)
            
            assert len(results) == 2
            assert results[0].title == "Python (programming language)"
            assert "programming" in results[0].snippet
            assert "searchmatch" not in results[0].snippet  # HTML stripped
            assert results[0].result_type == "wiki"
            assert "wikipedia.org/wiki/Python_(programming_language)" in results[0].url
    
    @pytest.mark.asyncio
    async def test_search_handles_api_errors(self, adapter):
        """Test that search handles API-level errors."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "error": {
                "code": "badvalue",
                "info": "Invalid search query"
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="")
            with pytest.raises(ProviderError) as exc_info:
                await adapter.search(req)
            
            assert exc_info.value.status_code == 400
    
    @pytest.mark.asyncio
    async def test_extract_article(self, adapter):
        """Test extracting article content."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "query": {
                "pages": {
                    "12345": {
                        "pageid": 12345,
                        "title": "Python (programming language)",
                        "extract": "Python is a high-level programming language...",
                        "fullurl": "https://en.wikipedia.org/wiki/Python_(programming_language)",
                    }
                }
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            result = await adapter.extract_article("Python (programming language)")
            
            assert result.title == "Python (programming language)"
            assert "high-level programming language" in result.content
            assert result.content_type == "text/plain"
    
    @pytest.mark.asyncio
    async def test_extract_article_not_found(self, adapter):
        """Test extracting non-existent article."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "query": {
                "pages": {
                    "-1": {
                        "missing": True,
                        "title": "Nonexistent Article"
                    }
                }
            }
        }
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            with pytest.raises(ProviderError) as exc_info:
                await adapter.extract_article("Nonexistent Article")
            
            assert exc_info.value.status_code == 404
    
    @pytest.mark.asyncio
    async def test_search_handles_http_errors(self, adapter):
        """Test that search raises ProviderError on HTTP failure."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"
        
        with patch.object(adapter, '_request_with_retry', new_callable=AsyncMock) as mock_req:
            mock_req.return_value = mock_response
            
            req = SearchRequestModel(query="test")
            with pytest.raises(ProviderError) as exc_info:
                await adapter.search(req)
            
            assert exc_info.value.status_code == 500
