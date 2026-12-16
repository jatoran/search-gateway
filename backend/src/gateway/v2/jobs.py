"""v2 background jobs: large extract, monitor, search and discover batches the gateway runs while the app waits or
comes back later (docs/design/11_V2_JOBS.md).

A job is one app request too large to wait on: up to ``V2_JOBS_MAX_ITEMS`` URLs to extract or monitor, or as many
search or discover requests. The gateway does the work only because it was asked to, keeps the results for
``V2_JOBS_RETENTION_S`` after the job finishes, and then forgets the job. Nothing recurs: an app that wants the
same work again submits it again, on its own schedule.

Execution:
- Items run in batches through ``ops.py``, the code behind the endpoints: up to ``V2_JOBS_BATCH_URLS`` URLs per
  extract or monitor batch, one request per search or discover batch. Each batch is billed, logged and recorded as a
  usage row under request id ``<job id>:<batch>``, so budgets, quotas and the usage log see a job as the calls it
  replaces.
- ``V2_JOBS_WORKERS`` batches run at once across all clients, and one client at most
  ``V2_JOBS_PER_CLIENT_WORKERS`` of them (default: one fewer than the workers), so another app's new job starts at
  once instead of waiting for a batch to finish. The next batch goes to the client with the fewest batches running
  (ties: the one served longest ago), and within that client to its oldest job.
- A client whose budget is spent has its jobs paused until the budget resets.
- Search answers 429 or 502 and discover 502 are retried later, up to ``V2_JOBS_ITEM_ATTEMPTS`` attempts; an
  unanswerable query or a page that is not a listing is final.
- A restart puts running items back to pending (an item interrupted on its last attempt fails); the page cache makes
  redoing them cheap.
- A job not finished ``V2_JOBS_MAX_RUNTIME_S`` after submission fails with ``deadline_exceeded`` and its remaining
  items are skipped.

Storage: a SQLite file of its own (``v2_jobs.db`` beside the gateway database, or ``V2_JOBS_DB_PATH``) in WAL mode,
results compressed. New jobs are refused while stored results exceed ``V2_JOBS_MAX_BYTES``.

Caller's provider key: a job submitted with ``X-Provider-Api-Key`` bills its model calls to that key. The key is
held in this process's memory only (the database keeps its non-secret label), so after a restart the job pauses with
``provider_key_unavailable`` rather than bill the gateway's key, and resumes when the caller next sends the same key
(any jobs request: the client library sends it with every poll). The key is dropped when the job ends.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from gateway.metrics.metrics import V2_JOB_ITEMS_PENDING, V2_JOBS
from gateway.v2.llm import key_label
from gateway.v2.settings import get_settings
from gateway.v2.sidedb import SideDb, beside_main_db

logger = logging.getLogger("gateway.v2.jobs")

ACTIVE = ("queued", "running", "paused")
FINAL = ("done", "cancelled", "failed")
POLL_S = 2.0            # how often the runner looks for work it was not woken for (retries, paused jobs)
MAINTAIN_EVERY_S = 60.0
RETRY_DELAYS_S = (60, 120, 240)


def db_path() -> str:
    return beside_main_db("v2_jobs.db", get_settings().jobs_db_path)


def _init(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS v2_jobs(
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            project_id TEXT,
            kind TEXT NOT NULL,
            label TEXT,
            status TEXT NOT NULL,
            params_json TEXT NOT NULL,
            total INTEGER NOT NULL,
            usd REAL NOT NULL DEFAULT 0,
            summary_json TEXT NOT NULL DEFAULT '{}',
            batches INTEGER NOT NULL DEFAULT 0,
            result_bytes INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            resume_at INTEGER,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            finished_at INTEGER,
            deadline_at INTEGER NOT NULL,
            expires_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_v2_jobs_client ON v2_jobs(client_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_v2_jobs_status ON v2_jobs(status);
        CREATE TABLE IF NOT EXISTS v2_job_items(
            job_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            input_json TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            not_before INTEGER NOT NULL DEFAULT 0,
            http_status INTEGER,
            result BLOB,
            error TEXT,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (job_id, idx)
        );
        CREATE INDEX IF NOT EXISTS idx_v2_job_items_status ON v2_job_items(job_id, status, idx);
        """
    )
    have = {r[1] for r in conn.execute("PRAGMA table_info(v2_jobs)").fetchall()}
    if "provider_key_label" not in have:
        conn.execute("ALTER TABLE v2_jobs ADD COLUMN provider_key_label TEXT")


_DB = SideDb(db_path, _init)
_tx = _DB.tx

KEY_UNAVAILABLE = "provider_key_unavailable"
# Job id -> the caller's provider key, for jobs submitted with one. Memory only: never written to the database.
_KEYS: Dict[str, str] = {}


class ProviderKeyUnavailable(RuntimeError):
    """A job submitted with the caller's provider key has lost it (a restart) and must not bill the gateway's key."""


def provider_key_for(job_id: str) -> Optional[str]:
    return _KEYS.get(job_id)


def attach_key(client_id: str, key: str) -> int:
    """Give ``key`` back to the client's unfinished jobs submitted with it; jobs paused for want of it resume now.
    Returns how many jobs resumed."""
    label, now = key_label(key), int(time.time())
    with _tx() as conn:
        rows = conn.execute("SELECT id, status, error FROM v2_jobs WHERE client_id=? AND provider_key_label=? "
                            "AND status IN ('queued','running','paused')", (client_id, label)).fetchall()
        resumed = [r["id"] for r in rows if r["status"] == "paused" and r["error"] == KEY_UNAVAILABLE]
        for r in rows:
            _KEYS[r["id"]] = key
        for job_id in resumed:
            conn.execute("UPDATE v2_jobs SET resume_at=? WHERE id=?", (now, job_id))
    if resumed:
        logger.info("v2 jobs resumed with the caller's key", extra={"extra_fields": {
            "component": "v2_jobs", "client_id": client_id, "jobs": resumed, "billed_to": label}})
    return len(resumed)


def _pack(value: Any) -> bytes:
    return zlib.compress(json.dumps(value, default=str, separators=(",", ":")).encode("utf-8"), 6)


def _unpack(blob: Optional[bytes]) -> Any:
    return json.loads(zlib.decompress(blob).decode("utf-8")) if blob else None


def _merge_counts(into: Dict[str, Any], other: Dict[str, Any]) -> Dict[str, Any]:
    """Add the numbers of one batch summary into the job's (nested dicts too)."""
    for k, v in (other or {}).items():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            into[k] = into.get(k, 0) + v
        elif isinstance(v, dict):
            into[k] = _merge_counts(dict(into.get(k) or {}), v)
    return into


# ------------------------------------------------------------------ jobs

def create(client_id: str, project_id: Optional[str], kind: str, label: Optional[str], params: Dict[str, Any],
           inputs: List[Any], provider_key: Optional[str] = None) -> Dict[str, Any]:
    now = int(time.time())
    job_id = "job_" + uuid.uuid4().hex[:24]
    if provider_key:
        _KEYS[job_id] = provider_key
    with _tx() as conn:
        conn.execute("INSERT INTO v2_jobs(id, client_id, project_id, kind, label, status, params_json, total, created_at, "
                     "deadline_at, provider_key_label) VALUES (?,?,?,?,?,'queued',?,?,?,?,?)",
                     (job_id, client_id, project_id, kind, label, json.dumps(params), len(inputs), now,
                      now + get_settings().jobs_max_runtime_s, key_label(provider_key) if provider_key else None))
        conn.executemany("INSERT INTO v2_job_items(job_id, idx, input_json, status, updated_at) VALUES (?,?,?,'pending',?)",
                         ((job_id, i, json.dumps(x), now) for i, x in enumerate(inputs)))
    return get(client_id, job_id)  # type: ignore[return-value]


def _counts(conn: sqlite3.Connection, job_id: str) -> Dict[str, int]:
    return {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM v2_job_items WHERE job_id=? GROUP BY status",
                                             (job_id,))}


def _view(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    counts = _counts(conn, row["id"])
    out: Dict[str, Any] = {
        "id": row["id"], "kind": row["kind"], "label": row["label"], "status": row["status"], "total": row["total"],
        "done": counts.get("done", 0), "failed": counts.get("failed", 0), "skipped": counts.get("skipped", 0),
        "pending": counts.get("pending", 0) + counts.get("running", 0), "running": counts.get("running", 0),
        "summary": json.loads(row["summary_json"] or "{}"), "cost": {"usd": round(row["usd"] or 0.0, 6)},
        "batches": row["batches"], "params": json.loads(row["params_json"] or "{}"),
        "created_at": row["created_at"], "started_at": row["started_at"], "finished_at": row["finished_at"],
        "deadline_at": row["deadline_at"], "expires_at": row["expires_at"],
        "model_billing": row["provider_key_label"] or "gateway",
    }
    if row["status"] == "paused":
        out["resume_at"] = row["resume_at"]
    if row["error"]:
        out["error"] = row["error"]
    return out


def get(client_id: str, job_id: str) -> Optional[Dict[str, Any]]:
    conn = _DB.get()
    row = conn.execute("SELECT * FROM v2_jobs WHERE id=? AND client_id=?", (job_id, client_id)).fetchone()
    return _view(conn, row) if row else None


def list_jobs(client_id: str, *, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    conn = _DB.get()
    sql, args = "SELECT * FROM v2_jobs WHERE client_id=?", [client_id]
    if status:
        sql, args = sql + " AND status=?", args + [status]
    rows = conn.execute(sql + " ORDER BY created_at DESC, id LIMIT ?", (*args, limit)).fetchall()
    return [_view(conn, r) for r in rows]


def active_count(client_id: str) -> int:
    return int(_DB.get().execute("SELECT COUNT(*) FROM v2_jobs WHERE client_id=? AND status IN ('queued','running','paused')",
                                 (client_id,)).fetchone()[0])


def total_bytes() -> int:
    return int(_DB.get().execute("SELECT COALESCE(SUM(result_bytes),0) FROM v2_jobs").fetchone()[0])


def results(client_id: str, job_id: str, offset: int, limit: int) -> Optional[List[Dict[str, Any]]]:
    """Items ``offset`` .. ``offset + limit - 1`` in input order, finished or not; None when the job is unknown."""
    conn = _DB.get()
    if conn.execute("SELECT 1 FROM v2_jobs WHERE id=? AND client_id=?", (job_id, client_id)).fetchone() is None:
        return None
    rows = conn.execute("SELECT idx, input_json, status, attempts, http_status, result, error FROM v2_job_items "
                        "WHERE job_id=? AND idx>=? ORDER BY idx LIMIT ?", (job_id, offset, limit)).fetchall()
    out = []
    for r in rows:
        item: Dict[str, Any] = {"index": r["idx"], "input": json.loads(r["input_json"]), "status": r["status"],
                                "attempts": r["attempts"]}
        if r["http_status"] is not None:
            item["http_status"] = r["http_status"]
        if r["result"] is not None:
            item["result"] = _unpack(r["result"])
        if r["error"]:
            item["error"] = r["error"]
        out.append(item)
    return out


def _finish(conn: sqlite3.Connection, job_id: str, status: str, now: int, error: Optional[str] = None) -> None:
    conn.execute("UPDATE v2_jobs SET status=?, finished_at=?, expires_at=?, resume_at=NULL, error=COALESCE(?, error) "
                 "WHERE id=?", (status, now, now + get_settings().jobs_retention_s, error, job_id))
    _KEYS.pop(job_id, None)


def cancel(client_id: str, job_id: str) -> Optional[Dict[str, Any]]:
    """Stop starting new work: pending items are skipped; batches already running finish and keep their results."""
    now = int(time.time())
    with _tx() as conn:
        row = conn.execute("SELECT status FROM v2_jobs WHERE id=? AND client_id=?", (job_id, client_id)).fetchone()
        if row is None:
            return None
        if row["status"] in ACTIVE:
            conn.execute("UPDATE v2_job_items SET status='skipped', updated_at=? WHERE job_id=? AND status='pending'",
                         (now, job_id))
            _finish(conn, job_id, "cancelled", now)
    view = get(client_id, job_id)
    if view and row["status"] in ACTIVE:
        V2_JOBS.labels(kind=view["kind"], status="cancelled").inc()
    return view


def delete(client_id: str, job_id: str) -> Optional[str]:
    """Cancel the job if it is still running and delete it with its results; returns its last status."""
    with _tx() as conn:
        row = conn.execute("SELECT status, kind FROM v2_jobs WHERE id=? AND client_id=?", (job_id, client_id)).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM v2_job_items WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM v2_jobs WHERE id=?", (job_id,))
    _KEYS.pop(job_id, None)
    if row["status"] in ACTIVE:
        V2_JOBS.labels(kind=row["kind"], status="cancelled").inc()
    return row["status"]


# ------------------------------------------------------------------ runner side

def claimable(now: int) -> List[Dict[str, Any]]:
    """Jobs with an item ready to run, oldest first (paused jobs once their resume time has come)."""
    rows = _DB.get().execute(
        "SELECT j.id, j.client_id, j.project_id, j.kind, j.params_json, j.created_at, j.deadline_at, "
        "j.provider_key_label FROM v2_jobs j "
        "WHERE j.status IN ('queued','running','paused') AND (j.resume_at IS NULL OR j.resume_at<=?) "
        "AND EXISTS (SELECT 1 FROM v2_job_items i WHERE i.job_id=j.id AND i.status='pending' AND i.not_before<=?) "
        "ORDER BY j.created_at, j.id", (now, now)).fetchall()
    return [{"id": r["id"], "client_id": r["client_id"], "project_id": r["project_id"], "kind": r["kind"],
             "params": json.loads(r["params_json"] or "{}"), "created_at": r["created_at"],
             "deadline_at": r["deadline_at"], "provider_key_label": r["provider_key_label"]} for r in rows]


def claim(job_id: str, n: int, now: int) -> Optional[Tuple[int, List[Tuple[int, Any, int]]]]:
    """Mark up to ``n`` ready items running; (batch number, [(index, input, attempt)]) or None when none is ready."""
    with _tx() as conn:
        rows = conn.execute("SELECT idx, input_json, attempts FROM v2_job_items WHERE job_id=? AND status='pending' "
                            "AND not_before<=? ORDER BY idx LIMIT ?", (job_id, now, n)).fetchall()
        if not rows:
            return None
        conn.executemany("UPDATE v2_job_items SET status='running', attempts=attempts+1, updated_at=? WHERE job_id=? AND idx=?",
                         [(now, job_id, r["idx"]) for r in rows])
        conn.execute("UPDATE v2_jobs SET status='running', started_at=COALESCE(started_at, ?), resume_at=NULL, "
                     "error=CASE WHEN status='paused' THEN NULL ELSE error END, batches=batches+1 "
                     "WHERE id=? AND status IN ('queued','running','paused')", (now, job_id))
        batch = conn.execute("SELECT batches FROM v2_jobs WHERE id=?", (job_id,)).fetchone()[0]
    return int(batch), [(r["idx"], json.loads(r["input_json"]), r["attempts"] + 1) for r in rows]


@dataclass
class ItemOutcome:
    idx: int
    status: str                       # done | failed | retry
    http_status: Optional[int] = None
    result: Any = None
    error: Optional[str] = None
    retry_in_s: int = 0


def complete(job_id: str, outcomes: List[ItemOutcome], usd: float, summary: Dict[str, Any]) -> Optional[str]:
    """Store a batch's outcomes; returns the job's final status when this batch finished it."""
    now = int(time.time())
    added = 0
    with _tx() as conn:
        job = conn.execute("SELECT status, summary_json FROM v2_jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:  # deleted while the batch ran
            return None
        for o in outcomes:
            if o.status == "retry":
                conn.execute("UPDATE v2_job_items SET status='pending', not_before=?, http_status=?, error=?, updated_at=? "
                             "WHERE job_id=? AND idx=? AND status='running'",
                             (now + o.retry_in_s, o.http_status, o.error, now, job_id, o.idx))
                continue
            blob = _pack(o.result) if o.result is not None else None
            cur = conn.execute("UPDATE v2_job_items SET status=?, http_status=?, result=?, error=?, updated_at=? "
                               "WHERE job_id=? AND idx=? AND status='running'",
                               (o.status, o.http_status, blob, o.error, now, job_id, o.idx))
            if cur.rowcount and blob:
                added += len(blob)
        merged = _merge_counts(json.loads(job["summary_json"] or "{}"), summary)
        conn.execute("UPDATE v2_jobs SET usd=usd+?, result_bytes=result_bytes+?, summary_json=? WHERE id=?",
                     (usd, added, json.dumps(merged), job_id))
        if job["status"] not in ACTIVE:
            return None
        left = conn.execute("SELECT COUNT(*) FROM v2_job_items WHERE job_id=? AND status IN ('pending','running')",
                            (job_id,)).fetchone()[0]
        if left:
            return None
        _finish(conn, job_id, "done", now)
    return "done"


def pause(job_id: str, resume_at: int, error: str) -> None:
    """Pause a job until ``resume_at`` (a paused job whose time came and is paused again just gets the new time)."""
    with _tx() as conn:
        conn.execute("UPDATE v2_jobs SET status='paused', resume_at=?, error=? WHERE id=? "
                     "AND status IN ('queued','running','paused')", (resume_at, error, job_id))


def reset_running() -> int:
    """After a restart: running items go back to pending, or fail when that was their last attempt."""
    now = int(time.time())
    attempts = get_settings().jobs_item_attempts
    with _tx() as conn:
        failed = conn.execute("UPDATE v2_job_items SET status='failed', error='interrupted', updated_at=? "
                              "WHERE status='running' AND attempts>=?", (now, attempts)).rowcount
        reset = conn.execute("UPDATE v2_job_items SET status='pending', updated_at=? WHERE status='running'",
                             (now,)).rowcount
        conn.execute("UPDATE v2_jobs SET status='queued' WHERE status='running'")
        finished = [r["id"] for r in conn.execute(
            "SELECT id FROM v2_jobs j WHERE status IN ('queued','paused') AND NOT EXISTS (SELECT 1 FROM v2_job_items i "
            "WHERE i.job_id=j.id AND i.status IN ('pending','running'))")]
        for job_id in finished:
            _finish(conn, job_id, "done", now)
    if reset or failed:
        logger.info("v2 jobs resumed after restart", extra={"extra_fields": {
            "component": "v2_jobs", "items_reset": reset, "items_failed": failed}})
    return reset


def maintain(now: int) -> Dict[str, Any]:
    """Fail jobs past their deadline, delete jobs past retention, return freed pages, refresh the pending gauge."""
    out: Dict[str, Any] = {"deadline_failed": [], "expired": 0}
    with _tx() as conn:
        late = conn.execute("SELECT id, kind FROM v2_jobs WHERE status IN ('queued','running','paused') AND deadline_at<=?",
                            (now,)).fetchall()
        for r in late:
            conn.execute("UPDATE v2_job_items SET status='skipped', updated_at=? WHERE job_id=? AND status IN ('pending','running')",
                         (now, r["id"]))
            _finish(conn, r["id"], "failed", now, "deadline_exceeded")
            out["deadline_failed"].append((r["id"], r["kind"]))
        expired = [r["id"] for r in conn.execute("SELECT id FROM v2_jobs WHERE expires_at IS NOT NULL AND expires_at<=?",
                                                 (now,))]
        for job_id in expired:
            conn.execute("DELETE FROM v2_job_items WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM v2_jobs WHERE id=?", (job_id,))
            _KEYS.pop(job_id, None)
        out["expired"] = len(expired)
    if out["expired"]:
        _DB.vacuum()
    conn = _DB.get()
    pending = conn.execute("SELECT COUNT(*) FROM v2_job_items WHERE status IN ('pending','running')").fetchone()[0]
    V2_JOB_ITEMS_PENDING.set(pending)
    for _, kind in out["deadline_failed"]:
        V2_JOBS.labels(kind=kind, status="failed").inc()
    if out["deadline_failed"] or out["expired"]:
        logger.info("v2 jobs maintenance", extra={"extra_fields": {
            "component": "v2_jobs", "deadline_failed": [j for j, _ in out["deadline_failed"]], "expired": out["expired"]}})
    return out


def stats() -> Dict[str, Any]:
    conn = _DB.get()
    by_status = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM v2_jobs GROUP BY status")}
    pending = conn.execute("SELECT COUNT(*) FROM v2_job_items WHERE status IN ('pending','running')").fetchone()[0]
    return {"jobs": by_status, "pending_items": int(pending), "bytes": total_bytes()}


# ------------------------------------------------------------------ runner

# (job, [(index, input, attempt)], request id) -> (outcomes, usd, summary to add to the job's)
Executor = Callable[[Dict[str, Any], List[Tuple[int, Any, int]], str],
                    Awaitable[Tuple[List[ItemOutcome], float, Dict[str, Any]]]]
BudgetCheck = Callable[[str], Tuple[Optional[float], Optional[str]]]


def retry_delay(attempt: int) -> int:
    return RETRY_DELAYS_S[min(attempt, len(RETRY_DELAYS_S)) - 1]


def batch_size(kind: str) -> int:
    return max(1, get_settings().jobs_batch_urls) if kind in ("extract", "monitor") else 1


def per_client_workers() -> int:
    s = get_settings()
    workers = max(1, s.jobs_workers)
    return min(workers, s.jobs_per_client_workers) if s.jobs_per_client_workers > 0 else max(1, workers - 1)


def _resume_at(reset_at: Optional[str], now: int) -> int:
    try:
        return int(datetime.fromisoformat(reset_at).timestamp()) if reset_at else now + 600
    except ValueError:
        return now + 600


@dataclass
class JobRunner:
    """The worker pool, one per process, running on the app's event loop. Its loop also runs other v2 housekeeping
    (``maintenance``: callables run every ``MAINTAIN_EVERY_S``, each throttling itself)."""
    execute: Executor
    budget: BudgetCheck
    maintenance: List[Callable[[], Any]] = field(default_factory=list)
    inflight: Dict["asyncio.Task[None]", str] = field(default_factory=dict)
    last_served: Dict[str, float] = field(default_factory=dict)
    _task: Optional["asyncio.Task[None]"] = None
    _loop: Optional[asyncio.AbstractEventLoop] = None
    _wake: Optional[asyncio.Event] = None
    _last_maintain: float = 0.0

    def running(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        return self._task is not None and not self._task.done() and self._loop is loop

    def start(self) -> None:
        """Start on the running loop (idempotent); work left by a previous process resumes."""
        if self.running():
            return
        loop = asyncio.get_running_loop()
        # Batches still running on this loop keep their items; tasks of a loop that is gone are dropped.
        self.inflight = {t: c for t, c in self.inflight.items() if t.get_loop() is loop and not t.done()}
        if not self.inflight:
            reset_running()
        self._loop = loop
        self._wake = asyncio.Event()
        self._task = loop.create_task(self._run_loop(), name="v2-jobs")
        logger.info("v2 job runner started", extra={"extra_fields": {
            "component": "v2_jobs", "workers": get_settings().jobs_workers, "db": db_path()}})

    def wake(self) -> None:
        if self._wake is not None and self.running():
            self._wake.set()

    async def stop(self) -> None:
        """Cancel the loop and the running batches; their items stay running and are reset at the next start."""
        loop = asyncio.get_running_loop()
        tasks = [t for t in ([self._task] if self._task is not None else []) + list(self.inflight)
                 if t.get_loop() is loop and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self.inflight.clear()

    async def _run_loop(self) -> None:
        assert self._wake is not None
        while True:
            try:
                if time.monotonic() - self._last_maintain >= MAINTAIN_EVERY_S:
                    self._last_maintain = time.monotonic()
                    maintain(int(time.time()))
                    for task in self.maintenance:
                        try:
                            task()
                        except Exception:
                            logger.exception("v2 maintenance task failed", extra={"extra_fields": {
                                "component": "v2_jobs", "task": getattr(task, "__qualname__", repr(task))}})
                self._fill()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("v2 job runner pass failed", extra={"extra_fields": {"component": "v2_jobs"}})
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def _pick(self, candidates: List[Dict[str, Any]], skip: Set[str]) -> Optional[Dict[str, Any]]:
        """Fair share: the client with the fewest batches running (ties: served longest ago), then its oldest job.
        No client holds more than its share of workers, so a worker is always free for another app's new job."""
        running = Counter(self.inflight.values())
        cap = per_client_workers()
        oldest: Dict[str, Dict[str, Any]] = {}
        for c in candidates:
            if c["id"] not in skip and running[c["client_id"]] < cap:
                oldest.setdefault(c["client_id"], c)
        if not oldest:
            return None
        client = min(oldest, key=lambda cid: (running[cid], self.last_served.get(cid, 0.0)))
        return oldest[client]

    def _fill(self) -> None:
        workers = max(1, get_settings().jobs_workers)
        skip: Set[str] = set()
        while len(self.inflight) < workers:
            now = int(time.time())
            job = self._pick(claimable(now), skip)
            if job is None:
                return
            remaining, reset_at = self.budget(job["client_id"])
            if remaining is not None and remaining <= 0:
                resume = _resume_at(reset_at, now)
                pause(job["id"], resume, "budget_exceeded")
                logger.info("v2 job paused", extra={"extra_fields": {
                    "component": "v2_jobs", "job_id": job["id"], "client_id": job["client_id"], "resume_at": resume}})
                skip.add(job["id"])
                continue
            if job.get("provider_key_label") and job["id"] not in _KEYS:
                # Its caller's key was lost with the previous process: wait for the caller to send it again (until
                # the job's deadline) instead of billing the gateway's key.
                pause(job["id"], int(job.get("deadline_at") or now + 3600), KEY_UNAVAILABLE)
                logger.warning("v2 job paused: caller's provider key unavailable", extra={"extra_fields": {
                    "component": "v2_jobs", "job_id": job["id"], "client_id": job["client_id"],
                    "billed_to": job["provider_key_label"]}})
                skip.add(job["id"])
                continue
            claimed = claim(job["id"], batch_size(job["kind"]), now)
            if claimed is None:
                skip.add(job["id"])
                continue
            batch_no, items = claimed
            task = asyncio.get_running_loop().create_task(self._run_batch(job, batch_no, items))
            self.inflight[task] = job["client_id"]
            self.last_served[job["client_id"]] = time.monotonic()
            task.add_done_callback(self._batch_done)

    def _batch_done(self, task: "asyncio.Task[None]") -> None:
        self.inflight.pop(task, None)
        if self._wake is not None:
            self._wake.set()

    async def _run_batch(self, job: Dict[str, Any], batch_no: int, items: List[Tuple[int, Any, int]]) -> None:
        request_id = f"{job['id']}:{batch_no}"
        started = time.perf_counter()
        try:
            outcomes, usd, summary = await self.execute(job, items, request_id)
        except asyncio.CancelledError:
            raise  # shutdown: the items stay running and are reset when the gateway starts again
        except ProviderKeyUnavailable:
            # The key went between the pick and the batch: the items wait, their attempt given back, and the job
            # pauses until its caller sends the key again.
            with _tx() as conn:
                conn.executemany("UPDATE v2_job_items SET status='pending', attempts=MAX(0, attempts-1), updated_at=? "
                                 "WHERE job_id=? AND idx=? AND status='running'",
                                 [(int(time.time()), job["id"], idx) for idx, _, _ in items])
            pause(job["id"], int(job.get("deadline_at") or time.time() + 3600), KEY_UNAVAILABLE)
            logger.warning("v2 job paused: caller's provider key unavailable", extra={"extra_fields": {
                "component": "v2_jobs", "job_id": job["id"], "request_id": request_id}})
            return
        except Exception as e:
            logger.exception("v2 job batch failed", extra={"extra_fields": {
                "component": "v2_jobs", "job_id": job["id"], "request_id": request_id}})
            limit = get_settings().jobs_item_attempts
            outcomes = [ItemOutcome(idx, "retry" if attempt < limit else "failed", error=f"internal_error: {type(e).__name__}",
                                    retry_in_s=retry_delay(attempt)) for idx, _, attempt in items]
            usd, summary = 0.0, {}
        final = complete(job["id"], outcomes, usd, summary)
        ms = int((time.perf_counter() - started) * 1000)
        logger.info("v2 job batch", extra={"extra_fields": {
            "component": "v2_jobs", "job_id": job["id"], "client_id": job["client_id"], "kind": job["kind"],
            "request_id": request_id, "items": len(items), "ms": ms, "usd": round(usd, 6),
            "outcomes": dict(Counter(o.status for o in outcomes))}})
        if final:
            V2_JOBS.labels(kind=job["kind"], status=final).inc()
            view = get(job["client_id"], job["id"]) or {}
            logger.info("v2 job finished", extra={"extra_fields": {
                "component": "v2_jobs", "job_id": job["id"], "client_id": job["client_id"], "kind": job["kind"],
                "status": final, "total": view.get("total"), "done": view.get("done"), "failed": view.get("failed"),
                "batches": view.get("batches"), "usd": (view.get("cost") or {}).get("usd"),
                "s": (view.get("finished_at") or 0) - (view.get("created_at") or 0)}})
