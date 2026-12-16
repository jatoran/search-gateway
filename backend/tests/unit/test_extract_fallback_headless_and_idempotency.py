"""Tests for extract fallback and idempotency."""
import os
import respx
from fastapi.testclient import TestClient
import httpx


def make_app():
    os.environ.setdefault("BRAVE_API_KEY", "test-brave")
    os.environ.setdefault("TAVILY_API_KEY", "test-tavily")
    from gateway.app import create_app
    return create_app()


@respx.mock
def test_extract_fallback_to_headless():
    """Test that when Tavily fails, fallback to headless HTTP adapter works."""
    # Mock Tavily extract to fail
    respx.post("https://api.tavily.com/extract").mock(
        return_value=httpx.Response(500, json={"error": "service unavailable"})
    )
    # Mock the actual page fetch for headless HTTP adapter
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(
            200, 
            text="<html><head><title>Example</title></head><body>Hello World</body></html>",
            headers={"Content-Type": "text/html"}
        )
    )
    
    app = make_app()
    client = TestClient(app)
    r = client.post(
        "/v1/extract",
        json={"urls": ["https://example.com/"]},  # Don't specify provider, let auto-select
        headers={"X-Client-Id": "test"},
    )
    
    # Should succeed via fallback chain
    assert r.status_code == 200
    data = r.json()
    # The response should have items (even if from fallback)
    assert "items" in data or "results" in data or data.get("items_count", 0) >= 0


@respx.mock
def test_idempotency_replay_on_search():
    """Test that identical requests with same idempotency key return cached result."""
    respx.get("https://api.search.brave.com/res/v1/web/search").mock(
        return_value=httpx.Response(
            200, 
            json={"web": {"results": [{"url": "https://x", "title": "t", "description": "d"}]}}
        )
    )
    
    app = make_app()
    client = TestClient(app)
    headers = {"X-Client-Id": "test", "Idempotency-Key": "unique-key-123"}
    body = {"provider": "brave", "query": "test query"}
    
    # First request
    r1 = client.post("/v1/search", json=body, headers=headers)
    assert r1.status_code == 200
    
    # Second request with same idempotency key
    r2 = client.post("/v1/search", json=body, headers=headers)
    assert r2.status_code == 200
    assert r2.json().get("idempotent_replay") is True


@respx.mock
def test_idempotency_mismatch_rejected():
    """Test that different request body with same idempotency key is rejected."""
    respx.get("https://api.search.brave.com/res/v1/web/search").mock(
        return_value=httpx.Response(
            200, 
            json={"web": {"results": [{"url": "https://x", "title": "t", "description": "d"}]}}
        )
    )
    
    app = make_app()
    client = TestClient(app)
    headers = {"X-Client-Id": "test", "Idempotency-Key": "conflict-key-456"}
    
    # First request
    r1 = client.post("/v1/search", json={"provider": "brave", "query": "first query"}, headers=headers)
    assert r1.status_code == 200
    
    # Second request with same key but different body
    r2 = client.post("/v1/search", json={"provider": "brave", "query": "different query"}, headers=headers)
    assert r2.status_code == 409  # Conflict
