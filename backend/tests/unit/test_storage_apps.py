import json

import pytest


def _seed(db_conn, *, ts: int, client_id: str, provider: str, action: str = "search",
          usd: float = 0.0, units: float = 1.0, latency_ms: float = 100.0,
          cache_hit: bool = False, http_status: int = 200):
    db_conn.execute(
        """
        INSERT INTO usage_events(ts, request_id, client_id, project_id, provider, action,
            request_json, response_meta, units_used, usd_estimate, latency_ms, http_status, error_code)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            ts, f"req-{ts}-{client_id}", client_id, None, provider, action,
            json.dumps({}), json.dumps({"cache_hit": cache_hit}),
            units, usd, latency_ms, http_status, None,
        ),
    )
    db_conn.commit()


def test_list_apps_groups_sorts_and_dedupes():
    from gateway.storage.storage import db_conn, list_apps
    db_conn.execute("DELETE FROM usage_events")
    db_conn.commit()

    # app-a: two providers, two events
    _seed(db_conn, ts=1000, client_id="app-a", provider="brave", usd=0.10, cache_hit=False)
    _seed(db_conn, ts=2000, client_id="app-a", provider="tavily", usd=0.20, cache_hit=True)
    # app-b: one provider, most recent event
    _seed(db_conn, ts=3000, client_id="app-b", provider="brave", usd=0.05, cache_hit=False)
    # empty client_id should be excluded
    _seed(db_conn, ts=2500, client_id="", provider="brave")

    apps = list_apps(0, 10_000)

    assert [a["client_id"] for a in apps] == ["app-b", "app-a"], "sorted by last_ts desc"

    by_id = {a["client_id"]: a for a in apps}
    assert by_id["app-a"]["request_count"] == 2
    assert by_id["app-a"]["last_ts"] == 2000
    assert by_id["app-a"]["first_ts"] == 1000
    assert by_id["app-a"]["providers"] == ["brave", "tavily"]
    assert by_id["app-a"]["total_cost"] == pytest.approx(0.30)
    assert by_id["app-a"]["cache_hits"] == 1

    assert by_id["app-b"]["request_count"] == 1
    assert by_id["app-b"]["providers"] == ["brave"]


def test_list_apps_respects_time_range():
    from gateway.storage.storage import db_conn, list_apps
    db_conn.execute("DELETE FROM usage_events")
    db_conn.commit()

    _seed(db_conn, ts=100, client_id="app-old", provider="brave")
    _seed(db_conn, ts=500, client_id="app-new", provider="brave")

    apps = list_apps(200, 1000)
    assert [a["client_id"] for a in apps] == ["app-new"]


def test_list_apps_empty_range_returns_empty():
    from gateway.storage.storage import db_conn, list_apps
    db_conn.execute("DELETE FROM usage_events")
    db_conn.commit()

    assert list_apps(0, 10) == []


def test_idempotency_expired_rows_are_purged():
    import time
    from gateway.storage import storage
    storage.db_conn.execute("DELETE FROM idempotency")
    storage.db_conn.commit()
    now = int(time.time())
    storage.db_conn.execute(
        "INSERT INTO idempotency VALUES(?,?,?,?,?,?,?,?)",
        ("c", "old", "POST", "/v1/x", "h", "{}", now - 7200, 3600),
    )
    storage.db_conn.commit()
    storage._last_idem_purge = 0.0  # earlier tests may have purged recently
    storage.idem_put("c", "fresh", "POST", "/v1/x", "h", {"ok": True}, ttl_sec=3600)
    storage.idem_put("c", "fresh2", "POST", "/v1/x", "h", {"ok": True}, ttl_sec=3600)

    keys = {r[0] for r in storage.db_conn.execute("SELECT key FROM idempotency")}
    assert keys == {"fresh", "fresh2"}
    assert storage.idem_get("c", "fresh", "POST", "/v1/x") is not None


def test_usage_purge_deletes_only_rows_past_retention_in_batches():
    import time
    from gateway.storage import storage
    storage.db_conn.execute("DELETE FROM usage_events")
    storage.db_conn.commit()
    now = int(time.time())
    for i in range(5):
        _seed(storage.db_conn, ts=now - 100 * 86400 + i, client_id="old", provider="brave")
    _seed(storage.db_conn, ts=now - 89 * 86400, client_id="kept", provider="brave")
    _seed(storage.db_conn, ts=now, client_id="kept", provider="brave")

    assert storage.usage_purge_step(retention_days=90, batch=2) == 2
    assert storage.usage_purge_step(retention_days=90, batch=2) == 2
    assert storage.usage_purge_step(retention_days=90, batch=2) == 1
    assert storage.usage_purge_step(retention_days=90, batch=2) == 0

    clients = [r[0] for r in storage.db_conn.execute("SELECT client_id FROM usage_events")]
    assert clients == ["kept", "kept"]
    assert storage.usage_purge_step(retention_days=0) == 0  # 0 disables retention
