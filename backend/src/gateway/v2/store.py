"""v2 persistence: the URL-level page cache and per-client monitor state, in the gateway's SQLite database.

Page cache (E11): one row per normalized URL holding what the fetch tiers produced (HTML, PDF text, or a
provider's Markdown), compressed. Each request says how old a page it accepts (``max_age_s``, default
``V2_CACHE_TTL_S``), so one fetch serves every caller inside its window. A row past that age is revalidated with a
conditional request when the origin gave an ``ETag`` or ``Last-Modified``; a 304 makes it current again.

Derived results that cost a model call (page-state verdict, completeness probability, compact output, extracted
fields) live with the page. They survive a 304 and a refetch whose content hash is unchanged, and are dropped when
the content changes. ``content_since`` records when the current content was first fetched. Rows are kept for
``cache_retention_s`` and evicted least-recently-used above ``cache_max_bytes``. A page the cache does not keep
(Keenable's copies) has its derived results in ``v2_derived_cache`` instead, keyed by a hash of the text they were
read from, without the copy.

Monitor state: the last fingerprint and fields per (client, URL), so ``/v2/monitor`` can report new, changed,
unchanged and gone.

Every function reads ``storage.db_conn`` at call time so tests can swap the database.
"""
from __future__ import annotations

import json
import logging
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlunsplit

from gateway.storage import storage
from gateway.v2 import urls
from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.store")

TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "_ga", "igshid", "yclid", "ref_src"}
_initialized_for: Any = None  # the connection the tables were created on (tests swap storage.db_conn)
_PURGE_INTERVAL_S = 3600
_last_purge = 0.0


def url_key(url: str) -> str:
    """Cache identity for a URL: lowercase scheme and host, no default port, no fragment, no tracking parameters."""
    raw = (url or "").strip()
    p = urls.split(raw)
    if p is None:   # not a parseable URL: its own text is its identity, and fetching it fails as an item, not the batch
        return raw
    scheme = (p.scheme or "http").lower()
    host = (p.hostname or "").lower()
    port = p.port
    netloc = host if port is None or (scheme, port) in (("http", 80), ("https", 443)) else f"{host}:{port}"
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    return urlunsplit((scheme, netloc, p.path or "/", urlencode(query, doseq=True), ""))


def _conn():
    global _initialized_for
    conn = storage.db_conn
    if _initialized_for is not conn:
        _init(conn)
        _initialized_for = conn
    return conn


def _init(conn) -> None:
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS v2_page_cache(
            url_key TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            final_url TEXT,
            status INTEGER,
            tier TEXT NOT NULL,
            kind TEXT NOT NULL,
            content_type TEXT,
            payload BLOB NOT NULL,
            meta_json TEXT NOT NULL,
            derived_json TEXT NOT NULL DEFAULT '{}',
            fetched_at INTEGER NOT NULL,
            last_accessed_at INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL
        );
        """
    )
    _add_columns(cur, "v2_page_cache", {"content_hash": "TEXT", "content_since": "INTEGER"})
    cur.execute("CREATE INDEX IF NOT EXISTS idx_v2_page_cache_access ON v2_page_cache(last_accessed_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_v2_page_cache_fetched ON v2_page_cache(fetched_at)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS v2_monitor_state(
            client_id TEXT NOT NULL,
            url_key TEXT NOT NULL,
            url TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,
            http_status INTEGER,
            fields_json TEXT NOT NULL,
            first_seen INTEGER NOT NULL,
            last_checked INTEGER NOT NULL,
            last_changed INTEGER NOT NULL,
            PRIMARY KEY (client_id, url_key)
        );
        """
    )
    _add_columns(cur, "v2_monitor_state", {"fields_version": "TEXT", "tier": "TEXT", "readings_json": "TEXT"})
    # Model results for pages the page cache may not keep (Keenable's copies): keyed by a hash of the text they were
    # read from, so an unchanged copy is answered again without a model call. Only the gateway's own answer is
    # stored, never the copy; a row expires the page cache's retention after it was last used, as a cached page
    # that keeps being refetched unchanged keeps its derived results.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS v2_derived_cache(
            url_key TEXT NOT NULL,
            name TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            value_json TEXT NOT NULL,
            used_at INTEGER NOT NULL,
            PRIMARY KEY (url_key, name, text_hash)
        );
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_v2_derived_cache_used ON v2_derived_cache(used_at)")
    conn.commit()


def _add_columns(cur, table: str, columns: Dict[str, str]) -> None:
    """Add columns missing from a table created by an earlier release (SQLite has no ADD COLUMN IF NOT EXISTS)."""
    have = {r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, decl in columns.items():
        if name not in have:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


@dataclass
class CachedPage:
    url: str
    final_url: Optional[str]
    status: Optional[int]
    tier: str                   # static | browser | keenable_index | keenable_live | jina | tavily
    kind: str                   # html | pdf | markdown
    content_type: Optional[str]
    body: str                   # HTML, PDF text, or provider Markdown
    meta: Dict[str, Any] = field(default_factory=dict)     # gate verdict, validators, PDF page info, provider metadata
    derived: Dict[str, Any] = field(default_factory=dict)  # completeness probability, compact outputs, fields
    fetched_at: int = 0         # when this copy was last fetched or revalidated
    content_hash: Optional[str] = None
    content_since: int = 0      # when the current content was first fetched

    @property
    def age_s(self) -> int:
        return max(0, int(time.time()) - self.fetched_at)


_ROW = ("url, final_url, status, tier, kind, content_type, payload, meta_json, derived_json, fetched_at, content_hash, "
        "content_since")


def page_lookup(url: str) -> Optional[CachedPage]:
    """The cached page at any age (the caller decides whether it is fresh enough), or None."""
    key = url_key(url)
    row = _conn().execute(f"SELECT {_ROW} FROM v2_page_cache WHERE url_key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        body = zlib.decompress(row[6]).decode("utf-8")
        meta, derived = json.loads(row[7] or "{}"), json.loads(row[8] or "{}")
    except Exception as e:  # a corrupt row is a miss, never an error
        logger.warning("v2 cache row unreadable", extra={"extra_fields": {"component": "v2_store", "url_key": key,
                                                                         "error": repr(e)[:200]}})
        return None
    return CachedPage(url=row[0], final_url=row[1], status=row[2], tier=row[3], kind=row[4], content_type=row[5],
                      body=body, meta=meta, derived=derived, fetched_at=int(row[9]), content_hash=row[10],
                      content_since=int(row[11] or row[9]))


def page_touch(url: str) -> None:
    """Record a read for least-recently-used eviction."""
    conn = _conn()
    conn.execute("UPDATE v2_page_cache SET last_accessed_at=? WHERE url_key=?", (int(time.time()), url_key(url)))
    conn.commit()


def page_get(url: str, max_age_s: int) -> Optional[CachedPage]:
    """The cached page when it is at most ``max_age_s`` old."""
    if max_age_s <= 0:
        return None
    page = page_lookup(url)
    if page is None or page.age_s > max_age_s:
        return None
    page_touch(url)
    return page


def page_revalidated(url: str, fetched_at: int, meta: Dict[str, Any]) -> Optional[int]:
    """The origin answered 304 for the copy fetched at ``fetched_at``: make it current, keeping its derived results.
    Returns the new ``fetched_at``, or None when the row changed underneath (another request refetched it)."""
    now = int(time.time())
    conn = _conn()
    cur = conn.execute("UPDATE v2_page_cache SET fetched_at=?, last_accessed_at=?, meta_json=? WHERE url_key=? AND fetched_at=?",
                       (now, now, json.dumps(meta or {}), url_key(url), fetched_at))
    conn.commit()
    return now if cur.rowcount else None


def page_put(page: CachedPage) -> None:
    """Store a fetched page. When the content hash matches the stored copy, the stored derived results and
    ``content_since`` carry over: the model results were computed from the same content."""
    key = url_key(page.url)
    now = int(time.time())
    conn = _conn()
    derived = dict(page.derived or {})
    content_since = page.fetched_at or now
    if page.content_hash:
        prev = conn.execute("SELECT content_hash, derived_json, content_since, fetched_at FROM v2_page_cache WHERE url_key=?",
                            (key,)).fetchone()
        if prev and prev[0] == page.content_hash:
            try:
                derived = {**json.loads(prev[1] or "{}"), **derived}
            except ValueError:
                pass
            content_since = int(prev[2] or prev[3] or content_since)
    payload = zlib.compress((page.body or "").encode("utf-8"), 6)
    meta_json, derived_json = json.dumps(page.meta or {}), json.dumps(derived)
    size = len(payload) + len(meta_json) + len(derived_json)
    conn.execute(
        """
        INSERT INTO v2_page_cache(url_key, url, final_url, status, tier, kind, content_type, payload, meta_json, derived_json,
                                  fetched_at, last_accessed_at, size_bytes, content_hash, content_since)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(url_key) DO UPDATE SET
            url=excluded.url, final_url=excluded.final_url, status=excluded.status, tier=excluded.tier, kind=excluded.kind,
            content_type=excluded.content_type, payload=excluded.payload, meta_json=excluded.meta_json,
            derived_json=excluded.derived_json, fetched_at=excluded.fetched_at,
            last_accessed_at=excluded.last_accessed_at, size_bytes=excluded.size_bytes,
            content_hash=excluded.content_hash, content_since=excluded.content_since
        """,
        (key, page.url, page.final_url, page.status, page.tier, page.kind, page.content_type, payload, meta_json,
         derived_json, page.fetched_at or now, now, size, page.content_hash, content_since),
    )
    conn.commit()
    page.fetched_at = page.fetched_at or now
    page.derived = derived
    page.content_since = content_since
    maintain()


def page_set_derived(url: str, fetched_at: int, name: str, value: Any) -> None:
    """Attach a model-derived result to the cached page it was computed from (no-op if the page was refetched)."""
    key = url_key(url)
    conn = _conn()
    row = conn.execute("SELECT derived_json FROM v2_page_cache WHERE url_key=? AND fetched_at=?", (key, fetched_at)).fetchone()
    if not row:
        return
    derived = json.loads(row[0] or "{}")
    derived[name] = value
    data = json.dumps(derived)
    conn.execute("UPDATE v2_page_cache SET derived_json=?, size_bytes=size_bytes+? WHERE url_key=? AND fetched_at=?",
                 (data, len(data) - len(row[0] or ""), key, fetched_at))
    conn.commit()


def derived_get(url: str, name: str, text_hash: str) -> Optional[Any]:
    """A model result stored for this page's text (``derived_put``), or None. A hit counts as a use."""
    key = url_key(url)
    conn = _conn()
    row = conn.execute("SELECT value_json, used_at FROM v2_derived_cache WHERE url_key=? AND name=? AND text_hash=?",
                       (key, name, text_hash)).fetchone()
    if not row:
        return None
    now = int(time.time())
    if now - int(row[1]) > 3600:  # at most one write an hour per row
        conn.execute("UPDATE v2_derived_cache SET used_at=? WHERE url_key=? AND name=? AND text_hash=?",
                     (now, key, name, text_hash))
        conn.commit()
    return json.loads(row[0])


def derived_put(url: str, name: str, text_hash: str, value: Any) -> None:
    """Store a model result for a page whose copy is not cached, keyed by a hash of the text it was read from."""
    conn = _conn()
    conn.execute("INSERT OR REPLACE INTO v2_derived_cache(url_key, name, text_hash, value_json, used_at) "
                 "VALUES(?,?,?,?,?)", (url_key(url), name, text_hash, json.dumps(value), int(time.time())))
    conn.commit()


def maintain(force: bool = False) -> Dict[str, int]:
    """Drop rows past retention (hourly) and evict least-recently-used rows above the size cap."""
    global _last_purge
    s = get_settings()
    conn = _conn()
    out = {"expired": 0, "evicted": 0}
    now = time.time()
    if force or now - _last_purge > _PURGE_INTERVAL_S:
        _last_purge = now
        cur = conn.execute("DELETE FROM v2_page_cache WHERE fetched_at < ?", (int(now) - s.cache_retention_s,))
        out["expired"] = cur.rowcount
        conn.execute("DELETE FROM v2_derived_cache WHERE used_at < ?", (int(now) - s.cache_retention_s,))
        conn.commit()
    total = int(conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM v2_page_cache").fetchone()[0] or 0)
    if total > s.cache_max_bytes:
        # Evict down to 90% of the cap in one pass, oldest access first.
        target = int(s.cache_max_bytes * 0.9)
        rows = conn.execute("SELECT url_key, size_bytes FROM v2_page_cache ORDER BY last_accessed_at ASC").fetchall()
        doomed = []
        for k, sz in rows:
            if total <= target:
                break
            doomed.append((k,))
            total -= int(sz or 0)
        conn.executemany("DELETE FROM v2_page_cache WHERE url_key=?", doomed)
        conn.commit()
        out["evicted"] = len(doomed)
    if out["expired"] or out["evicted"]:
        logger.info("v2 cache maintenance", extra={"extra_fields": {"component": "v2_store", **out}})
    return out


def cache_stats() -> Dict[str, Any]:
    conn = _conn()
    n, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size_bytes),0) FROM v2_page_cache").fetchone()
    by_tier = dict(conn.execute("SELECT tier, COUNT(*) FROM v2_page_cache GROUP BY tier").fetchall())
    return {"pages": int(n), "bytes": int(size), "by_tier": by_tier, "max_bytes": get_settings().cache_max_bytes}


# ---------------------------------------------------------------- monitor state

@dataclass
class MonitorState:
    fingerprint: str
    status: str
    http_status: Optional[int]
    fields: Dict[str, Any]
    first_seen: int
    last_checked: int
    last_changed: int
    fields_version: Optional[str] = None    # the fields version of schema fields; None for page fields and older rows
    tier: Optional[str] = None              # the fetch tier the observation was read from; None for older rows
    # The last observation of each rendering of the page (its HTML, Keenable's copy): {reading: {fingerprint, fields,
    # checked}}, so a page read one way and then another is compared with its own rendering.
    readings: Dict[str, Any] = field(default_factory=dict)


def monitor_get(client_id: str, url: str) -> Optional[MonitorState]:
    row = _conn().execute("SELECT fingerprint, status, http_status, fields_json, first_seen, last_checked, last_changed, "
                          "fields_version, tier, readings_json FROM v2_monitor_state WHERE client_id=? AND url_key=?",
                          (client_id, url_key(url))).fetchone()
    if not row:
        return None
    return MonitorState(row[0], row[1], row[2], json.loads(row[3] or "{}"), int(row[4]), int(row[5]), int(row[6]), row[7],
                        row[8], json.loads(row[9] or "{}"))


def monitor_put(client_id: str, url: str, fingerprint: str, status: str, http_status: Optional[int],
                fields: Dict[str, Any], changed: bool, fields_version: Optional[str] = None,
                tier: Optional[str] = None, readings: Optional[Dict[str, Any]] = None) -> MonitorState:
    now = int(time.time())
    conn = _conn()
    prev = monitor_get(client_id, url)
    first_seen = prev.first_seen if prev else now
    last_changed = now if (changed or prev is None) else prev.last_changed
    conn.execute(
        """
        INSERT INTO v2_monitor_state(client_id, url_key, url, fingerprint, status, http_status, fields_json, first_seen,
                                     last_checked, last_changed, fields_version, tier, readings_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(client_id, url_key) DO UPDATE SET
            url=excluded.url, fingerprint=excluded.fingerprint, status=excluded.status, http_status=excluded.http_status,
            fields_json=excluded.fields_json, last_checked=excluded.last_checked, last_changed=excluded.last_changed,
            fields_version=excluded.fields_version, tier=excluded.tier, readings_json=excluded.readings_json
        """,
        (client_id, url_key(url), url, fingerprint, status, http_status, json.dumps(fields), first_seen, now, last_changed,
         fields_version, tier, json.dumps(readings or {})),
    )
    conn.commit()
    return MonitorState(fingerprint, status, http_status, fields, first_seen, now, last_changed, fields_version, tier,
                        readings or {})
