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
def test_search_brave_success():
    # Mock Brave API
    respx.get("https://api.search.brave.com/res/v1/web/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {"url": "https://example.com/a", "title": "A", "description": "desc A"},
                        {"url": "https://example.com/b", "title": "B", "description": "desc B"},
                    ]
                }
            },
        )
    )

    app = make_app()
    client = TestClient(app)
    r = client.post(
        "/v1/search",
        json={"provider": "brave", "query": "hello", "options": {"max_results": 2}},
        headers={"X-Client-Id": "test"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["provider"] == "brave"
    assert data["items_count"] == 2
    assert data["results"][0]["url"] == "https://example.com/a"
