import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, Optional, Tuple


logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("GATEWAY_DB_PATH", "gateway.db")


def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS web_cache(
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            content_type TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            ttl_sec INTEGER NOT NULL,
            last_accessed_at INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL,
            is_stale INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS usage_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            project_id TEXT,
            provider TEXT NOT NULL,
            action TEXT NOT NULL,
            request_json TEXT,
            response_meta TEXT,
            units_used REAL,
            usd_estimate REAL,
            latency_ms REAL,
            http_status INTEGER,
            error_code TEXT
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency(
            client_id TEXT NOT NULL,
            key TEXT NOT NULL,
            method TEXT NOT NULL,
            path TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            ttl_sec INTEGER NOT NULL,
            PRIMARY KEY (client_id, key, method, path)
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS budgets(
            client_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            daily_usd_limit REAL,
            monthly_units_limit REAL,
            PRIMARY KEY (client_id, provider)
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS egress_usage(
            day TEXT NOT NULL,
            egress TEXT NOT NULL,
            provider TEXT NOT NULL,
            target TEXT NOT NULL,
            bytes INTEGER NOT NULL DEFAULT 0,
            requests INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            blocked INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, egress, provider, target)
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS pricing_refresh_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            provider TEXT,
            status TEXT,
            source_urls TEXT,
            changes_json TEXT,
            error TEXT
        );
        """
    )
    conn.commit()
    return conn


db_conn = init_db()


def cache_get(cache_key: str) -> Optional[Dict[str, Any]]:
    cur = db_conn.cursor()
    cur.execute(
        "SELECT payload_json, content_type, created_at, ttl_sec, is_stale FROM web_cache WHERE cache_key=?",
        (cache_key,),
    )
    row = cur.fetchone()
    if not row:
        return None
    payload_json, content_type, created_at, ttl_sec, is_stale = row
    now = int(time.time())
    if created_at + ttl_sec < now:
        is_stale = 1
    cur.execute(
        "UPDATE web_cache SET last_accessed_at=?, is_stale=? WHERE cache_key=?",
        (now, is_stale, cache_key),
    )
    db_conn.commit()
    return {
        "payload": json.loads(payload_json),
        "content_type": content_type,
        "created_at": created_at,
        "ttl_sec": ttl_sec,
        "stale": bool(is_stale),
    }


def cache_put(cache_key: str, payload: Dict[str, Any], content_type: str, ttl_sec: int):
    now = int(time.time())
    data = json.dumps(payload)
    size = len(data.encode("utf-8"))
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO web_cache(cache_key, payload_json, content_type, created_at, ttl_sec, last_accessed_at, size_bytes, is_stale)
        VALUES(?,?,?,?,?,?,?,0)
        ON CONFLICT(cache_key) DO UPDATE SET
            payload_json=excluded.payload_json,
            content_type=excluded.content_type,
            created_at=excluded.created_at,
            ttl_sec=excluded.ttl_sec,
            last_accessed_at=excluded.last_accessed_at,
            size_bytes=excluded.size_bytes,
            is_stale=0
        ;
        """,
        (cache_key, data, content_type, now, ttl_sec, now, size),
    )
    db_conn.commit()
    _enforce_cache_size_cap()


def record_usage(evt: Dict[str, Any]):
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO usage_events(ts, request_id, client_id, project_id, provider, action, request_json, response_meta, units_used, usd_estimate, latency_ms, http_status, error_code)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            int(time.time()),
            evt.get("request_id"),
            evt.get("client_id"),
            evt.get("project_id"),
            evt.get("provider"),
            evt.get("action"),
            json.dumps(evt.get("request_json")),
            json.dumps(evt.get("response_meta")),
            evt.get("units_used"),
            evt.get("usd_estimate"),
            evt.get("latency_ms"),
            evt.get("http_status"),
            evt.get("error_code"),
        ),
    )
    db_conn.commit()


# --------------------------------------------------------------- egress usage
# Daily-aggregate rows of traffic that left through a proxy/VPN, keyed by
# (day, egress, provider, target). The VPN route counts requests, not bytes.

def record_egress(egress: str, provider: str, target: str, n_bytes: int,
                  requests: int = 1, attempts: int = 1, blocked: int = 0,
                  errors: int = 0, day: Optional[str] = None):
    if day is None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO egress_usage(day, egress, provider, target, bytes, requests, attempts, blocked, errors)
        VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(day, egress, provider, target) DO UPDATE SET
            bytes=bytes+excluded.bytes,
            requests=requests+excluded.requests,
            attempts=attempts+excluded.attempts,
            blocked=blocked+excluded.blocked,
            errors=errors+excluded.errors
        """,
        (day, egress, provider, target, int(n_bytes or 0), int(requests),
         int(attempts), int(blocked), int(errors)),
    )
    db_conn.commit()


def egress_totals(egress: Optional[str] = None, since_day: Optional[str] = None) -> Dict[str, int]:
    q = ("SELECT COALESCE(SUM(bytes),0), COALESCE(SUM(requests),0), "
         "COALESCE(SUM(attempts),0), COALESCE(SUM(blocked),0), COALESCE(SUM(errors),0) "
         "FROM egress_usage WHERE 1=1")
    args: list = []
    if egress:
        q += " AND egress=?"; args.append(egress)
    if since_day:
        q += " AND day>=?"; args.append(since_day)
    row = db_conn.cursor().execute(q, args).fetchone()
    return {"bytes": row[0], "requests": row[1], "attempts": row[2],
            "blocked": row[3], "errors": row[4]}


def egress_by_target(egress: str, since_day: Optional[str] = None, limit: int = 50):
    q = ("SELECT target, SUM(bytes), SUM(requests), SUM(attempts), SUM(blocked) "
         "FROM egress_usage WHERE egress=?")
    args: list = [egress]
    if since_day:
        q += " AND day>=?"; args.append(since_day)
    q += " GROUP BY target ORDER BY SUM(bytes) DESC, SUM(requests) DESC LIMIT ?"
    args.append(limit)
    return [{"target": r[0], "bytes": r[1], "requests": r[2], "attempts": r[3], "blocked": r[4]}
            for r in db_conn.cursor().execute(q, args).fetchall()]


def idem_get(client_id: str, key: str, method: str, path: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    cur = db_conn.cursor()
    cur.execute(
        "SELECT request_hash, response_json, created_at, ttl_sec FROM idempotency WHERE client_id=? AND key=? AND method=? AND path=?",
        (client_id, key, method, path),
    )
    row = cur.fetchone()
    if not row:
        return None
    req_hash, resp_json, created_at, ttl = row
    if int(time.time()) > created_at + ttl:
        return None
    return req_hash, json.loads(resp_json)


IDEM_PURGE_INTERVAL_SEC = 3600
_last_idem_purge = 0.0


def idem_purge_expired() -> int:
    """Delete idempotency rows past their TTL. idem_get already ignores them,
    so they are pure dead weight; without this the table grew forever."""
    global _last_idem_purge
    _last_idem_purge = time.time()
    cur = db_conn.cursor()
    cur.execute("DELETE FROM idempotency WHERE created_at + ttl_sec < ?", (int(time.time()),))
    db_conn.commit()
    deleted = cur.rowcount
    if deleted:
        logger.info("idempotency purge: deleted %d expired rows", deleted)
    return deleted


def idem_put(client_id: str, key: str, method: str, path: str, request_hash: str, response_payload: Dict[str, Any], ttl_sec: int = 86400):
    if time.time() - _last_idem_purge >= IDEM_PURGE_INTERVAL_SEC:
        try:
            idem_purge_expired()
        except Exception as e:
            logger.warning("idempotency purge failed: %r", e)
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT OR REPLACE INTO idempotency(client_id, key, method, path, request_hash, response_json, created_at, ttl_sec)
        VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            client_id,
            key,
            method,
            path,
            request_hash,
            json.dumps(response_payload),
            int(time.time()),
            ttl_sec,
        ),
    )
    db_conn.commit()


# --------------------------------------------------------------- usage retention
# usage_events keeps one row per request (incl. request JSON) and was never
# pruned: 1.06M rows by 2026-10. Rows older than USAGE_RETENTION_DAYS are
# deleted in small batches by the background loop in routers/api.py, so
# per-request writes never wait behind a large DELETE. Lifetime aggregates
# (get_provider_stats, get_usage_cost_summary) therefore cover the retention
# window. 0 disables retention.

USAGE_RETENTION_DAYS = int(os.environ.get("USAGE_RETENTION_DAYS", "90") or 0)
USAGE_PURGE_BATCH = 2000


def usage_purge_step(retention_days: Optional[int] = None, batch: int = USAGE_PURGE_BATCH) -> int:
    """Delete up to `batch` usage_events rows older than the retention window.

    Returns the number deleted; callers loop until it is < batch. Relies on
    ids being insert-ordered (AUTOINCREMENT, ts = insert time), so the oldest
    rows are the lowest ids: the cheap oldest-row probe ends the pass without
    a table scan once nothing is expired.
    """
    days = USAGE_RETENTION_DAYS if retention_days is None else retention_days
    if days <= 0:
        return 0
    cutoff = int(time.time()) - days * 86400
    cur = db_conn.cursor()
    oldest = cur.execute("SELECT ts FROM usage_events ORDER BY id LIMIT 1").fetchone()
    if not oldest or oldest[0] >= cutoff:
        return 0
    cur.execute(
        "DELETE FROM usage_events WHERE id IN "
        "(SELECT id FROM usage_events WHERE ts < ? ORDER BY id LIMIT ?)",
        (cutoff, batch),
    )
    db_conn.commit()
    return cur.rowcount


def _enforce_cache_size_cap():
    max_bytes = int(os.environ.get("CACHE_MAX_BYTES", "0") or 0)
    if max_bytes <= 0:
        return
    cur = db_conn.cursor()
    cur.execute("SELECT COALESCE(SUM(size_bytes),0) FROM web_cache")
    total = int(cur.fetchone()[0] or 0)
    if total <= max_bytes:
        return
    while total > max_bytes:
        cur.execute("SELECT cache_key, size_bytes FROM web_cache ORDER BY last_accessed_at ASC LIMIT 1")
        row = cur.fetchone()
        if not row:
            break
        key, sz = row
        cur.execute("DELETE FROM web_cache WHERE cache_key=?", (key,))
        db_conn.commit()
        total -= int(sz or 0)


def cache_delete(cache_key: str) -> None:
    cur = db_conn.cursor()
    cur.execute("DELETE FROM web_cache WHERE cache_key=?", (cache_key,))
    db_conn.commit()


def cache_evict_all():
    cur = db_conn.cursor()
    cur.execute("DELETE FROM web_cache")
    db_conn.commit()


def cache_evict_stale():
    cur = db_conn.cursor()
    now = int(time.time())
    cur.execute("DELETE FROM web_cache WHERE created_at + ttl_sec < ?", (now,))
    db_conn.commit()


def cache_evict_by_substring(substring: str) -> int:
    cur = db_conn.cursor()
    cur.execute("SELECT cache_key FROM web_cache WHERE instr(payload_json, ?) > 0", (substring,))
    keys = [row[0] for row in cur.fetchall()]
    for k in keys:
        cur.execute("DELETE FROM web_cache WHERE cache_key=?", (k,))
    db_conn.commit()
    return len(keys)

def cache_evict_by_regex(pattern: str) -> int:
    import re
    cur = db_conn.cursor()
    cur.execute("SELECT cache_key, payload_json FROM web_cache")
    rows = cur.fetchall()
    keys = []
    for k, payload in rows:
        try:
            if re.search(pattern, payload or ""):
                keys.append(k)
        except re.error:
            continue
    for k in keys:
        cur.execute("DELETE FROM web_cache WHERE cache_key=?", (k,))
    db_conn.commit()
    return len(keys)


def budgets_list() -> list:
    cur = db_conn.cursor()
    cur.execute("SELECT client_id, provider, daily_usd_limit, monthly_units_limit FROM budgets")
    rows = cur.fetchall()
    return [
        {
            "client_id": r[0],
            "provider": r[1],
            "daily_usd_limit": r[2],
            "monthly_units_limit": r[3],
        }
        for r in rows
    ]


def budgets_upsert(client_id: str, provider: str, daily_usd_limit: float | None, monthly_units_limit: float | None):
    cur = db_conn.cursor()
    cur.execute(
        "INSERT INTO budgets(client_id, provider, daily_usd_limit, monthly_units_limit) VALUES(?,?,?,?) ON CONFLICT(client_id, provider) DO UPDATE SET daily_usd_limit=excluded.daily_usd_limit, monthly_units_limit=excluded.monthly_units_limit",
        (client_id, provider, daily_usd_limit, monthly_units_limit),
    )
    db_conn.commit()


def budgets_delete(client_id: str, provider: str):
    cur = db_conn.cursor()
    cur.execute("DELETE FROM budgets WHERE client_id=? AND provider=?", (client_id, provider))
    db_conn.commit()


def log_pricing_refresh(provider: str | None, status: str, source_urls: list[str] | None, changes: Optional[Dict[str, Any]] = None, error: Optional[str] = None):
    cur = db_conn.cursor()
    cur.execute(
        """
        INSERT INTO pricing_refresh_log(ts, provider, status, source_urls, changes_json, error)
        VALUES(?,?,?,?,?,?)
        """,
        (
            int(time.time()),
            provider or "__all__",
            status,
            json.dumps(source_urls or []),
            json.dumps(changes or {}),
            error,
        ),
    )
    db_conn.commit()


def fix_historical_costs(brave_free_tier: bool = True, tavily_free_credits: bool = True) -> Dict[str, int]:
    """Fix historical usage data by zeroing out costs that should be free.
    
    Args:
        brave_free_tier: If True, set usd_estimate=0 for all Brave records 
                         (assuming free tier was used historically)
        tavily_free_credits: If True, set usd_estimate=0 for all Tavily records
                             (assuming free credits without pay-as-you-go)
    
    Returns:
        Dict with count of records fixed for each provider
    """
    cur = db_conn.cursor()
    results = {}
    
    if brave_free_tier:
        # Fix Brave - set all historical Brave costs to 0 (free tier)
        cur.execute(
            "UPDATE usage_events SET usd_estimate = 0 WHERE provider = 'brave' AND usd_estimate > 0"
        )
        results["brave"] = cur.rowcount
        db_conn.commit()
    
    if tavily_free_credits:
        # Fix Tavily - set all historical Tavily costs to 0 (free credits, no PAYG)
        cur.execute(
            "UPDATE usage_events SET usd_estimate = 0 WHERE provider = 'tavily' AND usd_estimate > 0"
        )
        results["tavily"] = cur.rowcount
        db_conn.commit()
    
    return results


def get_usage_cost_summary() -> Dict[str, Any]:
    """Get a summary of usage costs by provider for verification."""
    cur = db_conn.cursor()
    cur.execute(
        """
        SELECT provider, COUNT(*) as requests, SUM(usd_estimate) as total_usd
        FROM usage_events
        GROUP BY provider
        """
    )
    rows = cur.fetchall()
    return {
        row[0]: {"requests": row[1], "total_usd": float(row[2] or 0)}
        for row in rows
    }


def list_apps(start_ts: int, end_ts: int) -> list[Dict[str, Any]]:
    """Per-app (client_id) aggregates within [start_ts, end_ts], sorted by last_ts desc."""
    cur = db_conn.cursor()
    cur.execute(
        """
        SELECT
            client_id,
            MAX(ts)                                                                            AS last_ts,
            MIN(ts)                                                                            AS first_ts,
            COUNT(*)                                                                           AS request_count,
            COALESCE(SUM(usd_estimate), 0)                                                     AS total_cost,
            COALESCE(SUM(units_used), 0)                                                       AS total_units,
            AVG(latency_ms)                                                                    AS avg_latency_ms,
            SUM(CASE WHEN json_extract(response_meta, '$.cache_hit') = 1 THEN 1 ELSE 0 END)    AS cache_hits,
            GROUP_CONCAT(DISTINCT provider)                                                    AS providers
        FROM usage_events
        WHERE ts BETWEEN ? AND ?
          AND client_id != ''
        GROUP BY client_id
        ORDER BY last_ts DESC
        """,
        (start_ts, end_ts),
    )
    rows = cur.fetchall()
    out: list[Dict[str, Any]] = []
    for r in rows:
        providers_raw = r[8] or ""
        providers = sorted({p for p in providers_raw.split(",") if p}) if providers_raw else []
        out.append({
            "client_id": r[0],
            "last_ts": int(r[1]) if r[1] is not None else None,
            "first_ts": int(r[2]) if r[2] is not None else None,
            "request_count": int(r[3] or 0),
            "total_cost": float(r[4] or 0),
            "total_units": float(r[5] or 0),
            "avg_latency_ms": float(r[6] or 0),
            "cache_hits": int(r[7] or 0),
            "providers": providers,
        })
    return out


def get_provider_stats(provider: str | None = None) -> Dict[str, Any]:
    """Get provider usage statistics including cached vs actual breakdown.
    
    Args:
        provider: Optional provider name to filter by
        
    Returns:
        Dict with per-provider stats: total_requests, actual_requests, cached_requests, cost
    """
    cur = db_conn.cursor()
    
    # Query for total and cached counts
    # response_meta contains {"cache_hit": true/false}
    if provider:
        cur.execute(
            """
            SELECT 
                provider,
                COUNT(*) as total,
                SUM(CASE WHEN json_extract(response_meta, '$.cache_hit') = 1 THEN 1 ELSE 0 END) as cached,
                SUM(usd_estimate) as cost
            FROM usage_events
            WHERE provider = ?
            GROUP BY provider
            """,
            (provider,)
        )
    else:
        cur.execute(
            """
            SELECT 
                provider,
                COUNT(*) as total,
                SUM(CASE WHEN json_extract(response_meta, '$.cache_hit') = 1 THEN 1 ELSE 0 END) as cached,
                SUM(usd_estimate) as cost
            FROM usage_events
            GROUP BY provider
            """
        )
    
    rows = cur.fetchall()
    return {
        row[0]: {
            "total_requests": row[1],
            "actual_requests": row[1] - (row[2] or 0),
            "cached_requests": row[2] or 0,
            "cost": float(row[3] or 0)
        }
        for row in rows
    }
