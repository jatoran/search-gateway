"""Response-cache correctness for /v1/extract and the shared cache-key rules.

The cache must only replay complete successes: content-stripped, failed, or empty
items are never written, legacy entries of that shape are rejected on read, and
keys ignore `cache_mode` but distinguish operation and provider routing.
"""

import pytest
from fastapi.testclient import TestClient

from gateway.config.registry import ProviderRegistry
from gateway.models.models import (
    ExtractOptions,
    ExtractRequestModel,
    ExtractResult,
    SearchOptions,
    SearchRequestModel,
)
from gateway.storage import storage
from gateway.util import cache_policy


class FakeExtractAdapter:
    """Stands in for one extract provider and counts upstream calls."""

    def __init__(self, name, make_result):
        self.name = name
        self._make_result = make_result
        self.calls = 0

    def capabilities(self):
        return {"ops": ["extract:web"]}

    async def extract(self, req):
        self.calls += 1
        return [self._make_result(url, self.calls) for url in req.urls]


def _local_fetch_result(url, n):
    # Shape produced by the headless fetchers: content present, storage refused.
    return ExtractResult(url=url, title="t", content=f"local body {n}", content_type="text/markdown",
                         rights={"cache_ok": False, "display_ok": True})


def _credit_failure_result(url, n):
    # Shape produced by the Firecrawl adapter when the upstream refuses a URL.
    return ExtractResult(url=url, title=None, content="", content_type="text/plain",
                         provider_meta={"error": "Firecrawl scrape failed: Insufficient credits"})


def _cacheable_result(url, n):
    return ExtractResult(url=url, title="t", content=f"reader body {n}", content_type="text/markdown",
                         rights={"cache_ok": True, "display_ok": True})


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    db_path = str(tmp_path / "gateway.db")
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setattr(storage, "db_conn", storage.init_db())

    fakes = {
        "headless": FakeExtractAdapter("headless", _local_fetch_result),
        "firecrawl": FakeExtractAdapter("firecrawl", _credit_failure_result),
        "jina": FakeExtractAdapter("jina", _cacheable_result),
    }
    real_get = ProviderRegistry.get
    monkeypatch.setattr(ProviderRegistry, "get", lambda self, name: fakes.get(name) or real_get(self, name))

    from gateway.routers.api import create_app
    client = TestClient(create_app())
    yield client, fakes
    storage.db_conn.close()


def _extract(client, provider, cache_mode="prefer-cache", url="https://example.com/page"):
    resp = client.post(
        "/v1/extract",
        headers={"X-Client-Id": "cache-test"},
        json={"urls": [url], "provider": provider, "options": {"format": "markdown", "cache_mode": cache_mode}},
    )
    assert resp.status_code == 200, resp.text
    return resp


def test_rights_restricted_result_is_never_cached(gateway):
    client, fakes = gateway
    first = _extract(client, "headless")
    second = _extract(client, "headless")
    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "MISS"
    assert second.json()["items"][0]["content"] == "local body 2"
    assert fakes["headless"].calls == 2


def test_per_item_provider_failure_is_never_cached(gateway):
    client, fakes = gateway
    _extract(client, "firecrawl")
    second = _extract(client, "firecrawl")
    assert second.headers["X-Cache"] == "MISS"
    assert fakes["firecrawl"].calls == 2


def test_complete_success_is_cached_and_replayed(gateway):
    client, fakes = gateway
    _extract(client, "jina")
    second = _extract(client, "jina")
    assert second.headers["X-Cache"] == "HIT"
    assert second.json()["items"][0]["content"] == "reader body 1"
    assert fakes["jina"].calls == 1


def test_bypass_write_is_visible_to_prefer_cache_reader(gateway):
    client, fakes = gateway
    _extract(client, "jina", cache_mode="bypass")
    hit = _extract(client, "jina", cache_mode="prefer-cache")
    assert hit.headers["X-Cache"] == "HIT"
    assert fakes["jina"].calls == 1


@pytest.mark.parametrize("legacy_payload", [
    # Old slim-storage entry: content stripped, flagged rights-limited.
    {"success": True, "provider": "headless", "rights_limited_storage": True,
     "items": [{"url": "https://example.com/page", "title": "t", "rights": {"cache_ok": False}}]},
    # Old cached Firecrawl credit failure: HTTP-200 envelope around an error item.
    {"success": True, "provider": "firecrawl",
     "items": [{"url": "https://example.com/page", "content": "", "content_type": "text/plain",
                "provider_meta": {"error": "Insufficient credits"}}]},
])
def test_unreplayable_legacy_entry_is_rejected_and_dropped(gateway, legacy_payload):
    client, fakes = gateway
    req = ExtractRequestModel(urls=["https://example.com/page"], provider="jina",
                              options=ExtractOptions(format="markdown"))
    key = cache_policy.extract_cache_key(req)
    storage.cache_put(key, legacy_payload, "application/json", 3600)

    resp = _extract(client, "jina")
    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json()["items"][0]["content"] == "reader body 1"
    # The fresh success replaced the rejected entry.
    assert storage.cache_get(key)["payload"]["items"][0]["content"] == "reader body 1"


def test_only_cache_does_not_serve_unreplayable_entry(gateway):
    client, _ = gateway
    req = ExtractRequestModel(urls=["https://example.com/page"], provider="jina",
                              options=ExtractOptions(format="markdown"))
    storage.cache_put(cache_policy.extract_cache_key(req),
                      {"success": True, "rights_limited_storage": True, "items": [{"url": "https://example.com/page"}]},
                      "application/json", 3600)
    resp = client.post("/v1/extract", headers={"X-Client-Id": "cache-test"},
                       json={"urls": ["https://example.com/page"], "provider": "jina",
                             "options": {"format": "markdown", "cache_mode": "only-cache"}})
    assert resp.status_code == 409


# ---------------------------------------------------------------- key identity

def _ekey(**kw):
    kw.setdefault("urls", ["https://example.com/a"])
    return cache_policy.extract_cache_key(ExtractRequestModel(**kw))


def _skey(**kw):
    kw.setdefault("query", "standing desks")
    return cache_policy.search_cache_key(SearchRequestModel(**kw))


def test_cache_mode_is_not_part_of_the_key():
    assert _ekey(options=ExtractOptions(cache_mode="bypass")) == _ekey(options=ExtractOptions(cache_mode="prefer-cache"))
    assert _skey(options=SearchOptions(cache_mode="stale-while-revalidate")) == _skey(options=SearchOptions())


def test_missing_and_default_options_share_a_key():
    assert _ekey() == _ekey(options=ExtractOptions())
    assert _skey() == _skey(options=SearchOptions())


def test_auto_and_explicit_provider_do_not_collide():
    assert _ekey(provider="auto") != _ekey(provider="tavily")
    assert _skey(provider="auto") != _skey(provider="duckduckgo")


def test_operation_and_provider_routing_are_part_of_the_key():
    assert _skey(operation="search:news") != _skey(operation="search:web")
    assert _skey() == _skey(operation="search:web")
    assert _ekey(providers=["headless", "jina"]) != _ekey()
    assert _ekey(fallback=False) != _ekey()
    assert _ekey(urls=["https://example.com/a", "https://example.com/b"]) != _ekey(urls=["https://example.com/b", "https://example.com/a"])


# ------------------------------------------------------------ write/read gates

def test_skip_reason_covers_every_unreplayable_shape():
    ok = {"url": "u", "content": "body", "content_type": "text/markdown", "rights": {"cache_ok": True}}
    assert cache_policy.extract_cache_skip_reason([ok], {"storage": True}) is None
    assert cache_policy.extract_cache_skip_reason([ok], {"storage": False}) == "provider_storage_forbidden"
    assert cache_policy.extract_cache_skip_reason([], {}) == "no_items"
    assert cache_policy.extract_cache_skip_reason([ok, {**ok, "content": "  "}], {}) == "item_empty_content"
    assert cache_policy.extract_cache_skip_reason([{**ok, "rights": {"cache_ok": False}}], {}) == "item_cache_forbidden"
    assert cache_policy.extract_cache_skip_reason([{**ok, "content_type": "error"}], {}) == "item_error"
    assert cache_policy.extract_cache_skip_reason([{**ok, "provider_meta": {"error": "x"}}], {}) == "item_error"


def test_replay_problem_rejects_failed_envelopes():
    ok_item = {"url": "u", "content": "body", "content_type": "text/markdown"}
    assert cache_policy.cached_extract_replay_problem({"success": True, "items": [ok_item]}) is None
    assert cache_policy.cached_extract_replay_problem({"success": False, "items": [ok_item]}) == "failed_response"
    assert cache_policy.cached_extract_replay_problem({"success": True, "error": {"code": "x"}, "items": [ok_item]}) == "failed_response"
    assert cache_policy.cached_extract_replay_problem("not a dict") == "malformed_payload"
