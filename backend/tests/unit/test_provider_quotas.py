import concurrent.futures
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest
import respx
import yaml
from fastapi.testclient import TestClient

from gateway.config.config import ClientOverrides, ProviderCatalog
from gateway.storage.quotas import ProviderQuotas, ProviderQuotaExceeded, quota_window
from gateway.util.cost import estimate_cost


def make_quotas(tmp_path, cap=2, monthly=10, zone="America/Los_Angeles"):
    cat = tmp_path / "catalog.yaml"
    cat.write_text(yaml.safe_dump({"providers": {
        "google_cse": {"display_name": "Google", "ops": ["search:web"], "priority": {"search:web": 1},
                       "quota_timezone": zone, "limits": {"daily_cap": cap, "monthly_cap": monthly}},
        "wikipedia": {"display_name": "Wikipedia", "ops": ["search:web"], "priority": {"search:web": 2}},
    }, "fallbacks": {"defaults": {"max_hops": 3}}}))
    ovr = tmp_path / "overrides.yaml"
    ovr.write_text("clients: {}")
    db = tmp_path / "quota.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE usage_events (provider TEXT, ts INTEGER, response_meta TEXT, error_code TEXT)")
    conn.close()
    return ProviderQuotas(ProviderCatalog(str(cat)), ClientOverrides(str(ovr)), str(db))


def test_cross_client_persistence_and_atomic_windows(tmp_path):
    q = make_quotas(tmp_path, cap=2, monthly=1)
    assert q.reserve("google_cse", "a")[0]["used"] == 1
    restarted = ProviderQuotas(q.catalog, q.overrides, q.db_path)
    with pytest.raises(ProviderQuotaExceeded) as exc:
        restarted.reserve("google_cse", "b")
    assert exc.value.detail["period"] == "monthly"
    assert restarted.snapshot("google_cse")[0]["used"] == 1


def reserve_worker(args):
    cat, ovr, db = args
    q = ProviderQuotas(ProviderCatalog(cat), ClientOverrides(ovr), db)
    try:
        q.reserve("google_cse", "worker")
        return True
    except ProviderQuotaExceeded:
        return False


def test_concurrent_process_reservations_do_not_overshoot(tmp_path):
    q = make_quotas(tmp_path, cap=7, monthly=50)
    args = (q.catalog.path, q.overrides.path, q.db_path)
    with concurrent.futures.ProcessPoolExecutor(max_workers=4) as pool:
        allowed = list(pool.map(reserve_worker, [args] * 32))
    assert sum(allowed) == 7
    assert q.snapshot("google_cse")[0]["used"] == 7


@pytest.mark.parametrize("date, hours", [("2026-03-08T08:00:00+00:00", 23), ("2026-11-01T07:00:00+00:00", 25)])
def test_pacific_dst_days(date, hours):
    start, end = quota_window("daily", "America/Los_Angeles", datetime.fromisoformat(date).timestamp())
    assert end - start == hours * 3600


def test_reset_uses_pacific_midnight_not_utc(tmp_path):
    q = make_quotas(tmp_path, cap=1)
    before = datetime(2026, 10, 16, 6, 59, 59, tzinfo=timezone.utc).timestamp()
    q.reserve("google_cse", now=before)
    with pytest.raises(ProviderQuotaExceeded) as exc:
        q.reserve("google_cse", now=before)
    assert exc.value.retry_after == 1
    assert q.reserve("google_cse", now=before + 1)[0]["used"] == 1


def test_month_rollover_and_plan_override(tmp_path):
    q = make_quotas(tmp_path, cap=100, monthly=1, zone="UTC")
    cfg = q.catalog.data["providers"]["google_cse"]
    cfg.update(active_plan="paid", plans={"paid": {"limits": {"daily_cap": None, "monthly_cap": 2}}})
    q.overrides.data = {"clients": {"strict": {"provider_overrides": {"google_cse": {"monthly_cap": 1}}}}}
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp()
    q.reserve("google_cse", now=now)
    with pytest.raises(ProviderQuotaExceeded):
        q.reserve("google_cse", "strict", now=now)
    q.reserve("google_cse", "normal", now=now)
    assert q.reserve("google_cse", now=now + 1)[1]["used"] == 1


def test_bootstrap_excludes_cache_and_response_summaries(tmp_path):
    q = make_quotas(tmp_path, cap=5)
    now = datetime.now(timezone.utc).timestamp()
    with sqlite3.connect(q.db_path) as conn:
        conn.executemany("INSERT INTO usage_events VALUES(?,?,?,?)", [
            ("google_cse", now, "{}", None),
            ("google_cse", now, '{"cache_hit":true}', None),
            ("google_cse", now, '{"quota_summary":true}', None),
            ("google_cse", now, "{}", "provider_quota_exhausted"),
        ])
    assert q.reserve("google_cse")[0]["used"] == 2


@pytest.fixture
def quota_api(tmp_path, monkeypatch):
    q = make_quotas(tmp_path, cap=2)
    from gateway.storage import storage
    from gateway.routers import api
    monkeypatch.setenv("PROVIDER_CATALOG_PATH", q.catalog.path)
    monkeypatch.setenv("CLIENT_OVERRIDES_PATH", q.overrides.path)
    monkeypatch.setenv("GOOGLE_SEARCH_API_KEY", "fake")
    monkeypatch.setenv("GOOGLE_SEARCH_ENGINE_ID", "fake")
    monkeypatch.setattr(api, "ProviderQuotas", lambda *args: q)
    monkeypatch.setattr(api, "budget_remaining_usd", lambda *args: (None, None))
    monkeypatch.setattr(api, "monthly_units_remaining", lambda *args, **kwargs: None)
    monkeypatch.setattr(api, "cache_get", lambda key: cache.get(key))
    monkeypatch.setattr(api, "cache_put", lambda key, payload, *args: cache.update({key: {"payload": payload, "stale": False}}))
    monkeypatch.setattr(api, "record_usage", lambda evt: events.append(evt))
    monkeypatch.setattr(storage, "record_usage", lambda evt: events.append(evt))
    events, cache = [], {}
    with respx.mock as mock:
        google = mock.get("https://www.googleapis.com/customsearch/v1").mock(return_value=httpx.Response(200, json={"items": [{"link": "https://example.org", "title": "Example"}]}))
        wiki = mock.get("https://en.wikipedia.org/w/api.php").mock(return_value=httpx.Response(200, json={"query": {"search": [{"title": "Example", "pageid": 1, "snippet": "Example"}]}}))
        yield TestClient(api.create_app()), q, google, wiki, events


def search(client, provider="google_cse", query="test", **kwargs):
    return client.post("/v1/search", headers={"X-Client-Id": "quota-test"},
                       json={"query": query, "provider": provider, **kwargs})


def test_explicit_429_retry_after_and_cache_hits(quota_api):
    client, q, google, wiki, events = quota_api
    first = search(client)
    assert first.status_code == 200
    assert first.json()["success"], first.json()["routing"]
    assert search(client).headers["X-Cache"] == "HIT"
    assert q.snapshot("google_cse")[0]["used"] == 1
    assert search(client, query="two").status_code == 200
    response = search(client, query="three")
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert response.json()["success"] is False
    assert response.json()["error"] == {
        "code": "provider_quota_exhausted", "message": "provider request quota exhausted",
        "provider": "google_cse", "period": "daily", "cap": 2, "used": 2,
        "timezone": "America/Los_Angeles", "reset_at": q.snapshot("google_cse")[0]["reset_at"],
    }
    assert google.call_count == 2
    assert not wiki.called
    assert search(client).status_code == 200  # Cache still works at the cap.


def test_auto_falls_through_and_all_exhausted_is_429(quota_api):
    client, q, google, wiki, events = quota_api
    q.reserve("google_cse")
    q.reserve("google_cse")
    response = search(client, provider="auto")
    assert response.status_code == 200
    assert response.json()["provider"] == "wikipedia"
    assert not google.called
    assert wiki.called
    q.catalog.data["providers"]["wikipedia"]["limits"] = {"daily_cap": 0}
    response = search(client, provider="auto", query="both exhausted")
    assert response.status_code == 429


def test_retry_reserves_each_attempt_and_counts_error(quota_api):
    client, q, google, wiki, events = quota_api
    google.mock(return_value=httpx.Response(503))
    response = search(client)
    assert response.status_code == 429
    assert google.call_count == 2
    assert q.snapshot("google_cse")[0]["used"] == 2
    assert len([e for e in events if e.get("response_meta", {}).get("upstream_attempt")]) == 2


def test_google_cost_beyond_free_tier_is_recorded_once(quota_api):
    client, q, google, wiki, events = quota_api
    q.catalog.data["providers"]["google_cse"]["limits"] = {"daily_cap": 110}
    for _ in range(100):
        q.reserve("google_cse")
    assert estimate_cost(q.catalog, "google_cse", "search", {}, daily_used=100)[2] == 0
    assert estimate_cost(q.catalog, "google_cse", "search", {}, daily_used=101)[2] == .005
    response = search(client)
    assert response.json()["cost"]["usd_estimate"] == .005
    assert sum(e.get("usd_estimate", 0) for e in events) == .005


def test_batch_obeys_shared_cap(quota_api):
    client, q, google, wiki, events = quota_api
    response = client.post("/v1/search/batch", headers={"X-Client-Id": "quota-test"}, json={
        "queries": [{"provider": "google_cse", "query": str(i)} for i in range(8)], "max_concurrent": 8})
    assert response.status_code == 200
    assert response.json()["stats"] == {"total": 8, "success": 2, "failed": 6}
    assert google.call_count == 2


def test_status_surface_without_upstream(quota_api):
    client, q, google, wiki, events = quota_api
    q.reserve("google_cse")
    response = client.get("/v1/providers")
    assert response.json()["quotas"]["google_cse"][0]["used"] == 1
    assert not google.called


@pytest.mark.parametrize("cap", [-1, 1.5, True, "100"])
def test_invalid_caps_fail_closed(tmp_path, cap):
    with pytest.raises(ValueError):
        make_quotas(tmp_path, cap=cap)


def test_override_uses_global_count_and_effective_status(quota_api):
    client, q, google, wiki, events = quota_api
    q.overrides.data = {"clients": {"quota-test": {"provider_overrides": {"google_cse": {"daily_cap": 1}}}}}
    q.reserve("google_cse", "another-client")
    response = search(client)
    assert response.status_code == 429
    assert response.json()["error"]["used"] == 1
    assert not google.called
    status = client.get("/v1/limits/effective", params={"client_id": "quota-test"}).json()
    assert status["providers"]["google_cse"]["quotas"][0]["cap"] == 1


def test_quota_skip_does_not_consume_fallback_hop(quota_api):
    client, q, google, wiki, events = quota_api
    q.catalog.data["fallbacks"]["defaults"]["max_hops"] = 0
    q.reserve("google_cse")
    q.reserve("google_cse")
    response = search(client, provider="auto")
    assert response.json()["success"]
    assert response.json()["provider"] == "wikipedia"
    assert not google.called


def test_multi_all_exhausted_returns_429(quota_api):
    client, q, google, wiki, events = quota_api
    q.reserve("google_cse")
    q.reserve("google_cse")
    response = client.post("/v1/search/multi", headers={"X-Client-Id": "quota-test"},
                           json={"query": "multi", "providers": ["google_cse"]})
    assert response.status_code == 429
    assert response.headers["Retry-After"].isdigit()
    assert not google.called


def test_extract_falls_through_exhausted_provider_to_jina(quota_api):
    client, q, google, wiki, events = quota_api
    from gateway.routers import api
    q.catalog.data["providers"].update({
        "tavily": {"display_name": "Tavily", "ops": ["extract:web"], "limits": {"monthly_cap": 0}, "priority": {"extract:web": 1}},
        "jina": {"display_name": "Jina", "ops": ["extract:web"], "priority": {"extract:web": 2}},
    })
    q.catalog.save()
    jina = respx.get("https://r.jina.ai/https://example.com").mock(return_value=httpx.Response(200, text="Example domain content"))
    client = TestClient(api.create_app())
    response = client.post("/v1/extract", headers={"X-Client-Id": "quota-test"},
                           json={"urls": ["https://example.com"], "options": {"cache_mode": "bypass"}})
    assert response.status_code == 200
    assert response.json()["success"]
    assert response.json()["provider"] == "jina"
    assert response.json()["items"][0]["content"] == "Example domain content"
    assert jina.call_count == 1


def test_refusals_are_persisted_and_logs_throttled(tmp_path, caplog):
    q = make_quotas(tmp_path, cap=0)
    for i in range(5):
        with pytest.raises(ProviderQuotaExceeded):
            q.reserve("google_cse", request_id=f"refusal-{i}")
    messages = [r for r in caplog.records if r.getMessage() == "provider quota refused"]
    assert len(messages) == 1
    with sqlite3.connect(q.db_path) as conn:
        row = conn.execute("SELECT refusals,suppressed FROM provider_quota_usage WHERE period='daily'").fetchone()
    assert row == (5, 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google_cse", "brave", "tavily", "nitter"])
async def test_each_transport_boundary_blocks_before_upstream(tmp_path, provider):
    from unittest.mock import AsyncMock
    from gateway.util.quota import QuotaContext, quota_context
    from gateway.adapters.google_cse import GoogleCSEAdapter
    from gateway.adapters.brave import BraveAdapter
    from gateway.adapters.tavily import TavilyAdapter
    from gateway.adapters.nitter import NitterAdapter

    q = make_quotas(tmp_path, cap=0)
    q.catalog.data["providers"][provider] = {"limits": {"daily_cap": 0}}
    token = quota_context.set(QuotaContext(q, "test", "transport-check"))
    try:
        if provider == "nitter":
            adapter = NitterAdapter()
            adapter.upstreams = ["https://nitter.example"]
            upstream = AsyncMock()
            adapter.set_renderer(upstream)
            with pytest.raises(ProviderQuotaExceeded):
                await adapter._fetch_html("/test")
        else:
            adapter = {"google_cse": lambda: GoogleCSEAdapter("fake", "fake"),
                       "brave": lambda: BraveAdapter("fake"),
                       "tavily": lambda: TavilyAdapter("fake")}[provider]()
            upstream = AsyncMock()
            adapter._client = type("Client", (), {"request": upstream})()
            with pytest.raises(ProviderQuotaExceeded):
                await adapter._request_with_retry("GET", "https://example.org", headers={})
        upstream.assert_not_called()
    finally:
        quota_context.reset(token)
