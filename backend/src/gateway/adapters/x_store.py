"""``x.db``: the X API spending ledger and the account-id map of the ``x`` provider.

Spending cap
    Every X API call the gateway makes, for every client, is reserved here before it is sent and settled
    after it returns. The cap (``daily_budget_usd``, UTC day) bounds only what the gateway itself spends:
    other users of the same X developer account neither count against it nor
    are limited by it. A reservation holds the call's worst case (``max_results`` posts, or one user), so
    the cap holds even when every returned post is new; settling replaces it with the actual charge.
    X bills a resource once per UTC day however often it is returned (docs.x.com, pricing,
    "Deduplication"), so the actual charge counts only post and user ids not yet billed to the gateway
    that day (``api_billed``). Money is kept in integer micro-dollars. A reservation left by a crash
    stays counted at its worst case. All of it runs inside ``BEGIN IMMEDIATE`` transactions, so two
    processes on one file cannot both spend the last cent.

Account ids
    The API addresses timelines by numeric account id. Every logged-out page read records
    handle -> id for free, so the paid ``users/by/username`` lookup ($0.010) is only needed for an account
    the gateway has never read while x.com's page was working.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional

from gateway.v2.sidedb import SideDb, beside_main_db

logger = logging.getLogger(__name__)

MICROS = 1_000_000
BILLED_RETENTION_DAYS = 3
CALL_RETENTION_DAYS = 180
STALE_RESERVATION_SEC = 600


def db_path() -> str:
    return beside_main_db("x.db", os.environ.get("X_DB_PATH", ""))


def _init_db(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS api_calls(
        id INTEGER PRIMARY KEY, ts REAL NOT NULL, day TEXT NOT NULL, endpoint TEXT NOT NULL,
        handle TEXT, reason TEXT, request_id TEXT, client_id TEXT,
        status TEXT NOT NULL,                 -- reserved | done | failed | abandoned
        reserved_micros INTEGER NOT NULL, actual_micros INTEGER,
        http_status INTEGER, returned INTEGER, billed_posts INTEGER, billed_users INTEGER, error TEXT,
        settled_ts REAL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS api_calls_day ON api_calls(day)")
    conn.execute("""CREATE TABLE IF NOT EXISTS api_billed(
        day TEXT NOT NULL, kind TEXT NOT NULL, resource_id TEXT NOT NULL,
        PRIMARY KEY(day, kind, resource_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS users(
        handle_lc TEXT PRIMARY KEY, user_id TEXT NOT NULL, handle TEXT, name TEXT, protected INTEGER,
        source TEXT, updated_at REAL NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS users_id ON users(user_id)")


def _log(level: int, msg: str, **fields: Any) -> None:
    logger.log(level, msg, extra={"extra_fields": {"component": "x_budget", **fields}})


def utc_day(now: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc).strftime("%Y-%m-%d")


def next_utc_midnight(now: Optional[float] = None) -> float:
    d = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    return (d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()


class BudgetRefused(Exception):
    def __init__(self, needed_micros: int, spent_micros: int, budget_micros: int, resets_at: float):
        super().__init__("x API daily budget exhausted")
        self.needed_usd = needed_micros / MICROS
        self.spent_usd = spent_micros / MICROS
        self.budget_usd = budget_micros / MICROS
        self.resets_at_epoch = resets_at
        self.resets_at = datetime.fromtimestamp(resets_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Reservation:
    row_id: int
    day: str
    posts: int
    users: int
    reserved_micros: int


class XStore:
    def __init__(self, *, budget_usd: float, post_usd: float, user_usd: float) -> None:
        self.budget_micros = int(round(budget_usd * MICROS))
        self.post_micros = int(round(post_usd * MICROS))
        self.user_micros = int(round(user_usd * MICROS))
        self._db = SideDb(db_path, _init_db)
        self._last_refusal_log = 0.0
        self._suppressed_refusals = 0
        self._pruned_day: Optional[str] = None

    # -------------------------------------------------------------- budget
    @staticmethod
    def _spent(conn, day: str) -> int:
        row = conn.execute("""SELECT COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_micros
                                                     ELSE COALESCE(actual_micros, 0) END), 0)
                              FROM api_calls WHERE day=?""", (day,)).fetchone()
        return int(row[0])

    def _housekeep(self, conn, now: float) -> None:
        day = utc_day(now)
        if self._pruned_day == day:
            return
        self._pruned_day = day
        stale = conn.execute("""UPDATE api_calls SET status='abandoned', actual_micros=reserved_micros,
                                settled_ts=? WHERE status='reserved' AND ts<?""", (now, now - STALE_RESERVATION_SEC)).rowcount
        cutoff_day = utc_day(now - BILLED_RETENTION_DAYS * 86400)
        conn.execute("DELETE FROM api_billed WHERE day<?", (cutoff_day,))
        conn.execute("DELETE FROM api_calls WHERE ts<?", (now - CALL_RETENTION_DAYS * 86400,))
        if stale:
            _log(logging.WARNING, "x api reservations abandoned (counted at their worst case)", count=stale)

    def reserve(self, endpoint: str, *, max_posts: int = 0, min_posts: int = 0, users: int = 0,
                handle: Optional[str] = None, reason: str = "", request_id: str = "", client_id: str = "",
                now: Optional[float] = None) -> Reservation:
        """Hold the worst case of one call: up to ``max_posts`` posts (at least ``min_posts``) and ``users``
        users. Raises ``BudgetRefused`` when today's remaining budget cannot cover it."""
        now = time.time() if now is None else now
        day = utc_day(now)
        refused: Optional[BudgetRefused] = None
        res: Optional[Reservation] = None
        with self._db.tx() as conn:
            self._housekeep(conn, now)
            spent = self._spent(conn, day)
            remaining = self.budget_micros - spent
            posts = 0
            if max_posts:
                affordable = (remaining - users * self.user_micros) // self.post_micros if self.post_micros else max_posts
                posts = max(0, min(max_posts, affordable))
            floor_posts = max(min_posts, 1) if max_posts else 0
            needed = posts * self.post_micros + users * self.user_micros
            if posts < floor_posts or needed > remaining:
                refused = BudgetRefused(floor_posts * self.post_micros + users * self.user_micros, spent,
                                        self.budget_micros, next_utc_midnight(now))
            else:
                cur = conn.execute("""INSERT INTO api_calls(ts, day, endpoint, handle, reason, request_id, client_id,
                                      status, reserved_micros) VALUES(?,?,?,?,?,?,?,'reserved',?)""",
                                   (now, day, endpoint, handle, reason, request_id, client_id, needed))
                res = Reservation(int(cur.lastrowid or 0), day, posts, users, needed)
        if refused is not None or res is None:
            refused = refused or BudgetRefused(0, spent, self.budget_micros, next_utc_midnight(now))
            self._log_refusal(endpoint, handle, reason, request_id, refused)
            raise refused
        _log(logging.INFO, "x api budget reserved", endpoint=endpoint, handle=handle, reason=reason,
             request_id=request_id, client_id=client_id, reserved_usd=needed / MICROS, max_posts=posts,
             users=users, spent_usd=spent / MICROS, budget_usd=self.budget_micros / MICROS)
        return res

    def _log_refusal(self, endpoint, handle, reason, request_id, refused: BudgetRefused) -> None:
        now = time.time()
        if now - self._last_refusal_log >= 60:
            _log(logging.WARNING, "x api budget refused a call", endpoint=endpoint, handle=handle, reason=reason,
                 request_id=request_id, needed_usd=refused.needed_usd, spent_usd=refused.spent_usd,
                 budget_usd=refused.budget_usd, resets_at=refused.resets_at, suppressed=self._suppressed_refusals)
            self._last_refusal_log = now
            self._suppressed_refusals = 0
        else:
            self._suppressed_refusals += 1

    def settle(self, res: Reservation, *, http_status: Optional[int], post_ids: Iterable[str] = (),
               user_ids: Iterable[str] = (), error: Optional[str] = None) -> float:
        """Replace the reservation with what X bills: ids not yet billed to the gateway on that UTC day.
        Returns the charge in USD."""
        post_ids, user_ids = [str(i) for i in post_ids], [str(i) for i in user_ids]
        with self._db.tx() as conn:
            new_posts = sum(conn.execute("INSERT OR IGNORE INTO api_billed(day, kind, resource_id) VALUES(?,?,?)",
                                         (res.day, "post", pid)).rowcount for pid in post_ids)
            new_users = sum(conn.execute("INSERT OR IGNORE INTO api_billed(day, kind, resource_id) VALUES(?,?,?)",
                                         (res.day, "user", uid)).rowcount for uid in user_ids)
            actual = new_posts * self.post_micros + new_users * self.user_micros
            conn.execute("""UPDATE api_calls SET status=?, actual_micros=?, http_status=?, returned=?,
                            billed_posts=?, billed_users=?, error=?, settled_ts=? WHERE id=?""",
                         ("failed" if error else "done", actual, http_status, len(post_ids) + len(user_ids),
                          new_posts, new_users, (error or None) and error[:300], time.time(), res.row_id))
            spent = self._spent(conn, res.day)
        _log(logging.INFO if not error else logging.WARNING, "x api call settled", row_id=res.row_id,
             http_status=http_status, returned_posts=len(post_ids), returned_users=len(user_ids),
             billed_posts=new_posts, billed_users=new_users, charged_usd=actual / MICROS,
             spent_today_usd=spent / MICROS, budget_usd=self.budget_micros / MICROS, error=error)
        return actual / MICROS

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        day = utc_day(now)
        conn = self._db.get()
        spent = self._spent(conn, day)
        month = day[:7]
        month_spent = conn.execute("""SELECT COALESCE(SUM(COALESCE(actual_micros, reserved_micros)), 0)
                                      FROM api_calls WHERE substr(day,1,7)=?""", (month,)).fetchone()[0]
        calls_today = conn.execute("""SELECT status, COUNT(*), COALESCE(SUM(billed_posts),0), COALESCE(SUM(billed_users),0)
                                      FROM api_calls WHERE day=? GROUP BY status""", (day,)).fetchall()
        last = conn.execute("""SELECT ts, endpoint, handle, reason, status, http_status, returned, billed_posts,
                                      billed_users, actual_micros, error FROM api_calls ORDER BY id DESC LIMIT 10""").fetchall()
        return {
            "day": day,
            "budget_usd": self.budget_micros / MICROS,
            "spent_today_usd": spent / MICROS,
            "remaining_today_usd": max(0, self.budget_micros - spent) / MICROS,
            "resets_at": datetime.fromtimestamp(next_utc_midnight(now), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "spent_this_month_usd": month_spent / MICROS,
            "prices_usd": {"post_read": self.post_micros / MICROS, "user_read": self.user_micros / MICROS},
            "calls_today": {r[0]: {"calls": r[1], "billed_posts": r[2], "billed_users": r[3]} for r in calls_today},
            "recent_calls": [
                {"at": datetime.fromtimestamp(r[0], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "endpoint": r[1], "handle": r[2], "reason": r[3], "status": r[4], "http_status": r[5],
                 "returned": r[6], "billed_posts": r[7], "billed_users": r[8],
                 "charged_usd": (r[9] or 0) / MICROS, "error": r[10]} for r in last],
        }

    # -------------------------------------------------------------- account ids
    def remember_user(self, user: Optional[Dict[str, Any]], source: str) -> None:
        if not user or not user.get("id") or not user.get("handle"):
            return
        protected = user.get("protected")
        with self._db.tx() as conn:
            conn.execute("""INSERT INTO users(handle_lc, user_id, handle, name, protected, source, updated_at)
                            VALUES(?,?,?,?,?,?,?) ON CONFLICT(handle_lc) DO UPDATE SET
                            user_id=excluded.user_id, handle=excluded.handle,
                            name=COALESCE(excluded.name, users.name),
                            protected=COALESCE(excluded.protected, users.protected),
                            source=excluded.source, updated_at=excluded.updated_at""",
                         (str(user["handle"]).lower(), str(user["id"]), user["handle"], user.get("name"),
                          None if protected is None else int(bool(protected)), source, time.time()))

    def user(self, handle: str) -> Optional[Dict[str, Any]]:
        row = self._db.get().execute("SELECT user_id, handle, name, protected FROM users WHERE handle_lc=?",
                                     (handle.lower(),)).fetchone()
        if row is None:
            return None
        return {"id": row[0], "handle": row[1], "name": row[2],
                "protected": None if row[3] is None else bool(row[3])}

    def user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._db.get().execute("SELECT user_id, handle, name, protected FROM users WHERE user_id=? "
                                     "ORDER BY updated_at DESC LIMIT 1", (str(user_id),)).fetchone()
        if row is None:
            return None
        return {"id": row[0], "handle": row[1], "name": row[2],
                "protected": None if row[3] is None else bool(row[3])}

    def users_known(self) -> int:
        return int(self._db.get().execute("SELECT COUNT(*) FROM users").fetchone()[0])
