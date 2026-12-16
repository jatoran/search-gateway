"""Tests for the provider selection operations endpoint."""

import os
from fastapi.testclient import TestClient


def make_app():
    os.environ.setdefault("BRAVE_API_KEY", "test-brave")
    os.environ.setdefault("TAVILY_API_KEY", "test-tavily")
    from gateway.app import create_app
    return create_app()


def test_list_operations():
    """Test that the /v1/providers/operations endpoint returns operation mappings."""
    app = make_app()
    client = TestClient(app)
    
    r = client.get("/v1/providers/operations")
    assert r.status_code == 200
    
    data = r.json()
    assert "operations" in data
    assert "supported_operations" in data
    
    ops = data["operations"]
    
    # Verify search:web has duckduckgo as default (priority 1)
    assert "search:web" in ops
    assert ops["search:web"]["default"] == "duckduckgo"
    assert "duckduckgo" in ops["search:web"]["providers"]
    assert "brave" in ops["search:web"]["providers"]
    assert "tavily" in ops["search:web"]["providers"]
    
    # Verify extract:web has tavily as default (priority 1)
    assert "extract:web" in ops
    assert ops["extract:web"]["default"] == "tavily"
    assert "tavily" in ops["extract:web"]["providers"]


def test_list_operations_includes_all_operations():
    """Test that all expected operations are included."""
    app = make_app()
    client = TestClient(app)
    
    r = client.get("/v1/providers/operations")
    assert r.status_code == 200
    
    supported = r.json()["supported_operations"]
    
    # Check expected operations are present
    expected = ["search:web", "search:news", "extract:web", "map:site", "crawl:site", "ai:grounding", "suggest"]
    for op in expected:
        assert op in supported, f"Expected operation {op} not found"
