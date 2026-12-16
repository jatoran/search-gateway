from fastapi.testclient import TestClient


def test_missing_client_id_returns_400():
    from gateway.app import create_app
    app = create_app()
    client = TestClient(app)
    r = client.get("/v1/providers")
    # providers is public; auth required on core endpoints
    assert r.status_code == 200
    r2 = client.post("/v1/search", json={"provider": "brave", "query": "hello"})
    assert r2.status_code == 400
    assert "X-Client-Id" in r2.text
