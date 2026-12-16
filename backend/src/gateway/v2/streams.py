"""Seen streams: which URLs a client has already been shown in a named stream, so each result can say whether it is
new.

A caller names a stream (``tx-bond-news``) on ``/v2/search`` or ``/v2/discover``. Every URL returned in it gets a
``first_seen_at``; ``new`` means first seen after the caller's ``since`` cursor, or, without one, first seen in
this call. The response's ``stream.cursor`` is the time of this call. A caller that saves the cursor only after it
has processed the results, and passes the saved one next time, never loses an item to a crash: an unprocessed call
is simply asked again with the old cursor and the same items come back as new.

Identity is the URL with scheme, ``www.``, trailing slash, fragment and tracking parameters removed, so one article
reached through two engines counts once. Streams nobody calls for ``V2_STREAM_IDLE_DAYS`` are deleted with their
items, and items not seen for ``V2_STREAM_ITEM_DAYS`` are pruned, so an app that stops calling leaves nothing behind.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from gateway.storage import storage
from gateway.v2.settings import get_settings
from gateway.v2.store import url_key

logger = logging.getLogger("gateway.v2.streams")

STREAM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,199}$")
_initialized_for: Any = None
_last_purge = 0.0
_PURGE_INTERVAL_S = 3600


def item_key(url: str) -> str:
    k = url_key(url)
    rest = k.partition("://")[2].removeprefix("www.")
    return rest.rstrip("/") if "?" not in rest else rest


def _conn():
    global _initialized_for
    conn = storage.db_conn
    if _initialized_for is not conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_streams(
            client_id TEXT NOT NULL, stream TEXT NOT NULL, created_ms INTEGER NOT NULL, last_used_ms INTEGER NOT NULL,
            PRIMARY KEY (client_id, stream))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_stream_items(
            client_id TEXT NOT NULL, stream TEXT NOT NULL, item_key TEXT NOT NULL, url TEXT NOT NULL,
            first_seen_ms INTEGER NOT NULL, last_seen_ms INTEGER NOT NULL,
            PRIMARY KEY (client_id, stream, item_key))""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_v2_stream_items_seen ON v2_stream_items(last_seen_ms)")
        conn.commit()
        _initialized_for = conn
    return conn


@dataclass
class StreamView:
    name: str
    cursor: int                 # unix milliseconds of this call: pass it back as ``since`` once processed
    new: int
    seen_before: int
    tracked: int

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "cursor": self.cursor, "new": self.new, "seen_before": self.seen_before,
                "tracked": self.tracked}


def valid_name(name: str) -> bool:
    return bool(STREAM_NAME_RE.match(name or ""))


def observe(client_id: str, stream: str, urls: List[str], since: Optional[int] = None,
            now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Record ``urls`` as seen in the stream; returns ``{"first_seen": {url: ms}, "new": {url: bool}, "view": StreamView}``."""
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    conn = _conn()
    keys = {u: item_key(u) for u in urls}
    uniq = list(dict.fromkeys(keys.values()))
    existing: Dict[str, int] = {}
    for i in range(0, len(uniq), 500):
        chunk = uniq[i:i + 500]
        rows = conn.execute(f"SELECT item_key, first_seen_ms FROM v2_stream_items WHERE client_id=? AND stream=? "
                            f"AND item_key IN ({','.join('?' * len(chunk))})", (client_id, stream, *chunk)).fetchall()
        existing.update({k: int(ms) for k, ms in rows})
    first_url = {}
    for u, k in keys.items():
        first_url.setdefault(k, u)
    conn.execute("INSERT INTO v2_streams(client_id, stream, created_ms, last_used_ms) VALUES(?,?,?,?) "
                 "ON CONFLICT(client_id, stream) DO UPDATE SET last_used_ms=excluded.last_used_ms",
                 (client_id, stream, now, now))
    conn.executemany("INSERT INTO v2_stream_items(client_id, stream, item_key, url, first_seen_ms, last_seen_ms) "
                     "VALUES(?,?,?,?,?,?) ON CONFLICT(client_id, stream, item_key) DO UPDATE SET "
                     "last_seen_ms=excluded.last_seen_ms",
                     [(client_id, stream, k, first_url[k], existing.get(k, now), now) for k in uniq])
    conn.commit()
    first_seen = {u: existing.get(k, now) for u, k in keys.items()}
    is_new = {u: (first_seen[u] > since) if since is not None else (k not in existing) for u, k in keys.items()}
    tracked = int(conn.execute("SELECT COUNT(*) FROM v2_stream_items WHERE client_id=? AND stream=?",
                               (client_id, stream)).fetchone()[0])
    new_count = sum(1 for k in uniq if is_new[first_url[k]])
    view = StreamView(stream, now, new_count, len(uniq) - new_count, tracked)
    _maintain()
    return {"first_seen": first_seen, "new": is_new, "view": view}


def annotate(client_id: str, stream: str, results: List[Dict[str, Any]], since: Optional[int],
             only_new: bool) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Mark ``results`` (dicts with ``url``) with ``first_seen_at`` and ``new``; drop seen ones when ``only_new``."""
    seen = observe(client_id, stream, [r["url"] for r in results], since)
    for r in results:
        ms = seen["first_seen"][r["url"]]
        r["first_seen_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + f".{ms % 1000:03d}Z"
        r["new"] = seen["new"][r["url"]]
    if only_new:
        results = [r for r in results if r["new"]]
    logger.info("v2 stream observed", extra={"extra_fields": {"component": "v2_streams", "client_id": client_id,
                                                              "stream": stream, **seen["view"].as_dict()}})
    return results, seen["view"].as_dict()


def list_streams(client_id: str) -> List[Dict[str, Any]]:
    conn = _conn()
    rows = conn.execute("SELECT s.stream, s.created_ms, s.last_used_ms, COUNT(i.item_key) FROM v2_streams s "
                        "LEFT JOIN v2_stream_items i ON i.client_id=s.client_id AND i.stream=s.stream "
                        "WHERE s.client_id=? GROUP BY s.stream ORDER BY s.last_used_ms DESC", (client_id,)).fetchall()
    return [{"name": r[0], "created_ms": int(r[1]), "last_used_ms": int(r[2]), "tracked": int(r[3])} for r in rows]


def delete_stream(client_id: str, stream: str) -> int:
    conn = _conn()
    n = conn.execute("DELETE FROM v2_stream_items WHERE client_id=? AND stream=?", (client_id, stream)).rowcount
    found = conn.execute("DELETE FROM v2_streams WHERE client_id=? AND stream=?", (client_id, stream)).rowcount
    conn.commit()
    logger.info("v2 stream deleted", extra={"extra_fields": {"component": "v2_streams", "client_id": client_id,
                                                             "stream": stream, "items": n}})
    return n if found else -1


def _maintain(force: bool = False) -> Dict[str, int]:
    global _last_purge
    now = time.time()
    if not force and now - _last_purge < _PURGE_INTERVAL_S:
        return {}
    _last_purge = now
    s = get_settings()
    conn = _conn()
    idle_cut = int((now - s.stream_idle_days * 86400) * 1000)
    item_cut = int((now - s.stream_item_days * 86400) * 1000)
    stale = conn.execute("SELECT client_id, stream FROM v2_streams WHERE last_used_ms < ?", (idle_cut,)).fetchall()
    for cid, name in stale:
        conn.execute("DELETE FROM v2_stream_items WHERE client_id=? AND stream=?", (cid, name))
    conn.execute("DELETE FROM v2_streams WHERE last_used_ms < ?", (idle_cut,))
    pruned = conn.execute("DELETE FROM v2_stream_items WHERE last_seen_ms < ?", (item_cut,)).rowcount
    conn.commit()
    out = {"streams_expired": len(stale), "items_pruned": pruned}
    if len(stale) or pruned:
        logger.info("v2 stream maintenance", extra={"extra_fields": {"component": "v2_streams", **out}})
    return out
