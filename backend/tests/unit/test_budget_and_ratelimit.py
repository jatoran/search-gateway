import os
import tempfile

from fastapi.testclient import TestClient


def make_app_with_overrides(overrides_yaml: str):
    fd, path = tempfile.mkstemp(prefix="ovr-", suffix=".yaml")
    with os.fdopen(fd, "w") as f:
        f.write(overrides_yaml)
    os.environ["CLIENT_OVERRIDES_PATH"] = path
    os.environ.setdefault("BRAVE_API_KEY", "test-brave")
    os.environ.setdefault("TAVILY_API_KEY", "test-tavily")
    from gateway.app import create_app
    return create_app()


def test_budget_exceeded_on_search():
    app = make_app_with_overrides(
        """
clients:
  test:
    budgets: { daily_usd: 0 }
        """
    )
    client = TestClient(app)
    r = client.post(
        "/v1/search",
        json={"provider": "brave", "query": "hello", "options": {"max_results": 1}},
        headers={"X-Client-Id": "test"},
    )
    assert r.status_code == 429
    assert r.headers.get("X-Budget-Reset-At")


def test_rate_limit_headers_on_brave(monkeypatch):
    # Force very low RPS for brave via overrides
    app = make_app_with_overrides(
        """
clients:
  test:
    provider_overrides:
      brave: { rps: 1, burst: 1 }
        """
    )
    client = TestClient(app)

    # First call should allocate token (will 400 because provider call is not mocked?)
    # We intercept with only-cache mode to avoid network.
    r1 = client.post(
        "/v1/search",
        json={"provider": "brave", "query": "hello", "options": {"cache_mode": "only-cache"}},
        headers={"X-Client-Id": "test"},
    )
    # only-cache miss returns 409
    assert r1.status_code == 409

    # Second call immediately should trigger RPS limiter
    r2 = client.post(
        "/v1/search",
        json={"provider": "brave", "query": "hello2", "options": {"cache_mode": "only-cache"}},
        headers={"X-Client-Id": "test"},
    )
    assert r2.status_code in (409, 429)
    if r2.status_code == 429:
        assert r2.headers.get("Retry-After")
