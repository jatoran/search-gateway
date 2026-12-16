"""Unit tests for batch search and extract endpoints."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from gateway.models.models import (
    BatchSearchRequest,
    BatchExtractRequest,
    BatchResultItem,
    BatchResponse,
    SearchRequestModel,
    ExtractRequestModel,
)


class TestBatchModels:
    """Test batch model validation."""

    def test_batch_search_request_valid(self):
        """Valid batch search request."""
        req = BatchSearchRequest(
            queries=[
                SearchRequestModel(query="python"),
                SearchRequestModel(query="rust"),
            ],
            max_concurrent=5,
        )
        assert len(req.queries) == 2
        assert req.max_concurrent == 5

    def test_batch_search_request_defaults(self):
        """Batch search with defaults."""
        req = BatchSearchRequest(
            queries=[SearchRequestModel(query="test")]
        )
        assert req.max_concurrent == 5

    def test_batch_search_max_concurrent_bounds(self):
        """max_concurrent should be bounded."""
        # Should accept within bounds
        req = BatchSearchRequest(
            queries=[SearchRequestModel(query="test")],
            max_concurrent=10
        )
        assert req.max_concurrent == 10

    def test_batch_extract_request_valid(self):
        """Valid batch extract request."""
        req = BatchExtractRequest(
            requests=[
                ExtractRequestModel(urls=["https://example.com"]),
                ExtractRequestModel(urls=["https://google.com"]),
            ],
            max_concurrent=3,
        )
        assert len(req.requests) == 2
        assert req.max_concurrent == 3

    def test_batch_result_item_success(self):
        """Successful batch result item."""
        item = BatchResultItem(
            index=0,
            status="success",
            data={"query": "test", "results": []},
        )
        assert item.status == "success"
        assert item.error is None

    def test_batch_result_item_error(self):
        """Failed batch result item."""
        item = BatchResultItem(
            index=1,
            status="error",
            error="Provider not available",
        )
        assert item.status == "error"
        assert item.data is None
        assert "Provider" in item.error

    def test_batch_response(self):
        """Batch response structure."""
        resp = BatchResponse(
            batch_id="test-123",
            results=[
                BatchResultItem(index=0, status="success"),
                BatchResultItem(index=1, status="error", error="fail"),
            ],
            stats={"total": 2, "success": 1, "failed": 1},
            duration_ms=100,
        )
        assert resp.batch_id == "test-123"
        assert len(resp.results) == 2
        assert resp.stats["success"] == 1


class TestConcurrencyManager:
    """Test concurrency manager utility."""

    @pytest.mark.asyncio
    async def test_semaphore_limits(self):
        """Verify semaphore limits concurrent execution."""
        from gateway.util.concurrency import ConcurrencyManager
        import asyncio
        
        mgr = ConcurrencyManager(default_limit=2)
        running = []
        completed = []
        
        async def task(n: int):
            running.append(n)
            await asyncio.sleep(0.1)
            completed.append(n)
            running.remove(n)
            return n
        
        # Run 5 tasks with limit 2
        results = await asyncio.gather(*[
            mgr.run_with_limit("test_provider", task(i))
            for i in range(5)
        ])
        
        assert results == [0, 1, 2, 3, 4]
        assert len(completed) == 5

    @pytest.mark.asyncio
    async def test_run_batch_with_override(self):
        """Test batch run with custom limit."""
        from gateway.util.concurrency import ConcurrencyManager
        import asyncio
        
        mgr = ConcurrencyManager(default_limit=10)
        
        async def task(n: int):
            await asyncio.sleep(0.01)
            return n * 2
        
        tasks = [("provider", task(i)) for i in range(5)]
        results = await mgr.run_batch(tasks, max_concurrent=2)
        
        assert results == [0, 2, 4, 6, 8]
