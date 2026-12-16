import os
import importlib

from fastapi.testclient import TestClient


def make_app():
    os.environ.setdefault("BRAVE_API_KEY", "test-brave")
    os.environ.setdefault("TAVILY_API_KEY", "test-tavily")
    from gateway.app import create_app
    return create_app()


def test_list_providers():
    app = make_app()
    client = TestClient(app)
    r = client.get("/v1/providers")
    assert r.status_code == 200
    data = r.json()
    names = {p["name"] for p in data["providers"]}
    assert "brave" in names
    assert "tavily" in names
    brave = [p for p in data["providers"] if p["name"] == "brave"][0]
    assert brave["limits"]["rps"] == 1
    tavily = [p for p in data["providers"] if p["name"] == "tavily"][0]
    assert tavily["limits"]["rpm"] == 100
