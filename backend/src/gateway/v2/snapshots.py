"""v2 snapshots: a client's history of the pages it asked to archive, one version per content change, citable by
id (docs/design/12_V2_SNAPSHOTS.md).

``archive: true`` on ``/v2/extract`` or ``/v2/monitor`` (and their jobs) archives each ``ok`` page the gateway itself
fetched: the stored copy is what the page cache holds (HTML, PDF text, a document's Markdown, a feed), so it can be
rendered again later in any mode. A page whose visible text matches the client's latest snapshot of that URL reuses
that snapshot and extends its life; a change makes a new one, linked to the one before it. Snapshots are memory of
calls the app made: each lives ``archive_days`` past the last request that saw its content, and nothing is fetched
to keep them current.

Storage: a SQLite file of its own (``v2_snapshots.db`` beside the gateway database, or ``V2_SNAPSHOTS_DB_PATH``).
Bodies are stored once per distinct content, compressed, and shared by every snapshot (of any client) that holds
them; a body nobody references is deleted. New snapshots are refused while stored bodies exceed
``V2_SNAPSHOTS_MAX_BYTES`` or the disk has less than ``V2_SNAPSHOTS_MIN_FREE_BYTES`` free, so an archive never
fills the server and never evicts a snapshot an app may be citing.
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import os
import shutil
import sqlite3
import time
import uuid
import zlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from gateway.v2.settings import get_settings
from gateway.v2.sidedb import SideDb, beside_main_db
from gateway.v2.store import url_key

logger = logging.getLogger("gateway.v2.snapshots")

MAINTAIN_EVERY_S = 3600.0
DIFF_MAX_LINES = 2000
_last_maintain = 0.0


class ArchiveFull(Exception):
    """The archive is at its size cap or the disk is nearly full; nothing is evicted to make room."""


def db_path() -> str:
    return beside_main_db("v2_snapshots.db", get_settings().snapshots_db_path)


def _init(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS v2_snapshot_bodies(
            body_hash TEXT PRIMARY KEY,
            payload BLOB NOT NULL,
            raw_bytes INTEGER NOT NULL,
            stored_bytes INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS v2_snapshots(
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            url_key TEXT NOT NULL,
            url TEXT NOT NULL,
            final_url TEXT,
            content_hash TEXT NOT NULL,
            body_hash TEXT NOT NULL,
            previous_id TEXT,
            kind TEXT,
            content_type TEXT,
            http_status INTEGER,
            tier TEXT,
            title TEXT,
            published_at TEXT,
            fetched_at INTEGER NOT NULL,
            taken_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_v2_snapshots_url ON v2_snapshots(client_id, url_key, taken_at);
        CREATE INDEX IF NOT EXISTS idx_v2_snapshots_client ON v2_snapshots(client_id, taken_at);
        CREATE INDEX IF NOT EXISTS idx_v2_snapshots_expires ON v2_snapshots(expires_at);
        CREATE INDEX IF NOT EXISTS idx_v2_snapshots_body ON v2_snapshots(body_hash);
        """
    )


_DB = SideDb(db_path, _init)


def pack(body: str) -> Tuple[str, bytes, int]:
    """(body hash, compressed body, raw size); CPU-bound, so callers run it off the event loop."""
    raw = (body or "").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:40], zlib.compress(raw, 6), len(raw)


def _iso(ts: Optional[int]) -> Optional[str]:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z") if ts else None


def _view(row: sqlite3.Row) -> Dict[str, Any]:
    out = {k: row[k] for k in ("id", "url", "final_url", "content_hash", "previous_id", "kind", "content_type",
                               "http_status", "tier", "title", "published_at", "fetched_at", "taken_at",
                               "last_seen_at", "expires_at")}
    out["fetched_at_iso"] = _iso(row["fetched_at"])
    return {k: v for k, v in out.items() if v is not None}


def _latest(conn: sqlite3.Connection, client_id: str, key: str, now: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM v2_snapshots WHERE client_id=? AND url_key=? AND expires_at>? "
                        "ORDER BY taken_at DESC, rowid DESC LIMIT 1", (client_id, key, now)).fetchone()


def _ref(row: sqlite3.Row, new: bool) -> Dict[str, Any]:
    ref = {"id": row["id"], "taken_at": row["taken_at"], "new": new, "expires_at": row["expires_at"]}
    if row["previous_id"]:
        ref["previous_id"] = row["previous_id"]
    return ref


def touch(client_id: str, url: str, content_hash: str, days: int) -> Optional[Dict[str, Any]]:
    """Extend the client's current snapshot of ``url`` when its content is unchanged; None when there is none."""
    now = int(time.time())
    with _DB.tx() as conn:
        row = _latest(conn, client_id, url_key(url), now)
        if row is None or row["content_hash"] != content_hash:
            return None
        conn.execute("UPDATE v2_snapshots SET last_seen_at=?, expires_at=MAX(expires_at, ?) WHERE id=?",
                     (now, now + days * 86400, row["id"]))
        row = conn.execute("SELECT * FROM v2_snapshots WHERE id=?", (row["id"],)).fetchone()
    return _ref(row, False)


def stored_bytes() -> int:
    return int(_DB.get().execute("SELECT COALESCE(SUM(stored_bytes),0) FROM v2_snapshot_bodies").fetchone()[0])


def _room_for(conn: sqlite3.Connection, size: int) -> None:
    s = get_settings()
    used = int(conn.execute("SELECT COALESCE(SUM(stored_bytes),0) FROM v2_snapshot_bodies").fetchone()[0])
    if used + size > s.snapshots_max_bytes:
        raise ArchiveFull("archive_full")
    if shutil.disk_usage(os.path.dirname(os.path.abspath(db_path()))).free < s.snapshots_min_free_bytes:
        raise ArchiveFull("disk_low")


def save(client_id: str, *, url: str, final_url: Optional[str], kind: Optional[str], content_type: Optional[str],
         http_status: Optional[int], tier: Optional[str], title: Optional[str], published_at: Optional[str],
         fetched_at: int, content_hash: str, body_hash: str, packed: bytes, raw_bytes: int, days: int) -> Dict[str, Any]:
    """Archive one page version for ``client_id``: a new snapshot, or the current one extended when the content
    matches it (rechecked inside the transaction, so two concurrent requests never make twin snapshots)."""
    now = int(time.time())
    key = url_key(url)
    with _DB.tx() as conn:
        latest = _latest(conn, client_id, key, now)
        if latest is not None and latest["content_hash"] == content_hash:
            conn.execute("UPDATE v2_snapshots SET last_seen_at=?, expires_at=MAX(expires_at, ?) WHERE id=?",
                         (now, now + days * 86400, latest["id"]))
            row = conn.execute("SELECT * FROM v2_snapshots WHERE id=?", (latest["id"],)).fetchone()
            return _ref(row, False)
        have_body = conn.execute("SELECT 1 FROM v2_snapshot_bodies WHERE body_hash=?", (body_hash,)).fetchone()
        if not have_body:
            _room_for(conn, len(packed))
            conn.execute("INSERT INTO v2_snapshot_bodies(body_hash, payload, raw_bytes, stored_bytes, created_at) "
                         "VALUES (?,?,?,?,?)", (body_hash, packed, raw_bytes, len(packed), now))
        snap_id = "snap_" + uuid.uuid4().hex[:24]
        conn.execute("INSERT INTO v2_snapshots(id, client_id, url_key, url, final_url, content_hash, body_hash, "
                     "previous_id, kind, content_type, http_status, tier, title, published_at, fetched_at, taken_at, "
                     "last_seen_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (snap_id, client_id, key, url, final_url, content_hash, body_hash,
                      latest["id"] if latest is not None else None, kind, content_type, http_status, tier,
                      (title or "")[:500] or None, published_at, fetched_at, now, now, now + days * 86400))
        row = conn.execute("SELECT * FROM v2_snapshots WHERE id=?", (snap_id,)).fetchone()
    logger.info("v2 snapshot", extra={"extra_fields": {
        "component": "v2_snapshots", "client_id": client_id, "snapshot_id": snap_id, "url": url[:300],
        "kind": kind, "raw_bytes": raw_bytes, "stored_bytes": 0 if have_body else len(packed),
        "previous_id": row["previous_id"]}})
    return _ref(row, True)


def get(client_id: str, snapshot_id: str) -> Optional[Tuple[Dict[str, Any], str]]:
    """(metadata, stored body) of one of the client's snapshots."""
    conn = _DB.get()
    row = conn.execute("SELECT s.*, b.payload FROM v2_snapshots s JOIN v2_snapshot_bodies b ON b.body_hash=s.body_hash "
                       "WHERE s.id=? AND s.client_id=? AND s.expires_at>?",
                       (snapshot_id, client_id, int(time.time()))).fetchone()
    if row is None:
        return None
    return _view(row), zlib.decompress(row["payload"]).decode("utf-8")


def previous_of(client_id: str, snapshot_id: str) -> Optional[str]:
    """The snapshot of the same URL taken just before ``snapshot_id`` that still exists."""
    conn = _DB.get()
    row = conn.execute("SELECT url_key, taken_at, rowid FROM v2_snapshots WHERE id=? AND client_id=?",
                       (snapshot_id, client_id)).fetchone()
    if row is None:
        return None
    prev = conn.execute("SELECT id FROM v2_snapshots WHERE client_id=? AND url_key=? AND expires_at>? "
                        "AND (taken_at<? OR (taken_at=? AND rowid<?)) ORDER BY taken_at DESC, rowid DESC LIMIT 1",
                        (client_id, row["url_key"], int(time.time()), row["taken_at"], row["taken_at"],
                         row["rowid"])).fetchone()
    return prev["id"] if prev else None


def list_snapshots(client_id: str, url: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    conn = _DB.get()
    now = int(time.time())
    if url:
        rows = conn.execute("SELECT * FROM v2_snapshots WHERE client_id=? AND url_key=? AND expires_at>? "
                            "ORDER BY taken_at DESC, rowid DESC LIMIT ?", (client_id, url_key(url), now, limit))
    else:
        rows = conn.execute("SELECT * FROM v2_snapshots WHERE client_id=? AND expires_at>? "
                            "ORDER BY taken_at DESC, rowid DESC LIMIT ?", (client_id, now, limit))
    return [_view(r) for r in rows]


def delete(client_id: str, snapshot_id: str) -> bool:
    """Delete one snapshot; its body goes too when no other snapshot holds it. Later snapshots of the URL keep
    pointing at it as ``previous_id`` (the history records that a version existed)."""
    with _DB.tx() as conn:
        row = conn.execute("SELECT body_hash FROM v2_snapshots WHERE id=? AND client_id=?",
                           (snapshot_id, client_id)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM v2_snapshots WHERE id=?", (snapshot_id,))
        conn.execute("DELETE FROM v2_snapshot_bodies WHERE body_hash=? AND NOT EXISTS "
                     "(SELECT 1 FROM v2_snapshots WHERE body_hash=?)", (row["body_hash"], row["body_hash"]))
    return True


def diff(old_text: str, new_text: str, old_label: str, new_label: str) -> Dict[str, Any]:
    """A unified diff of two renderings, line by line, cut at ``DIFF_MAX_LINES``."""
    lines = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), fromfile=old_label,
                                      tofile=new_label, lineterm="", n=2))
    added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    out: Dict[str, Any] = {"added_lines": added, "removed_lines": removed, "changed": bool(added or removed),
                           "diff": "\n".join(lines[:DIFF_MAX_LINES])}
    if len(lines) > DIFF_MAX_LINES:
        out["truncated"] = True
    return out


def maintain(now: Optional[int] = None, force: bool = False) -> Dict[str, int]:
    """Hourly: delete expired snapshots and the bodies no snapshot holds, then give the space back."""
    global _last_maintain
    if not force and time.monotonic() - _last_maintain < MAINTAIN_EVERY_S:
        return {"expired": 0, "bodies": 0}
    _last_maintain = time.monotonic()
    now = int(time.time()) if now is None else now
    with _DB.tx() as conn:
        expired = conn.execute("DELETE FROM v2_snapshots WHERE expires_at<=?", (now,)).rowcount
        bodies = conn.execute("DELETE FROM v2_snapshot_bodies WHERE NOT EXISTS (SELECT 1 FROM v2_snapshots s "
                              "WHERE s.body_hash=v2_snapshot_bodies.body_hash)").rowcount
    if expired or bodies:
        _DB.vacuum()
        logger.info("v2 snapshots maintenance", extra={"extra_fields": {
            "component": "v2_snapshots", "expired": expired, "bodies_deleted": bodies}})
    return {"expired": expired, "bodies": bodies}


def stats() -> Dict[str, Any]:
    conn = _DB.get()
    n = conn.execute("SELECT COUNT(*) FROM v2_snapshots").fetchone()[0]
    bodies, raw, stored = conn.execute("SELECT COUNT(*), COALESCE(SUM(raw_bytes),0), COALESCE(SUM(stored_bytes),0) "
                                       "FROM v2_snapshot_bodies").fetchone()
    return {"snapshots": int(n), "bodies": int(bodies), "raw_bytes": int(raw), "stored_bytes": int(stored)}
