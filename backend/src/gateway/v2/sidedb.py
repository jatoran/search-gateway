"""SQLite files of their own for v2 data that is large or short-lived (background jobs, snapshots), beside the
gateway's main database so its tables stay small and deleted rows give their space back.

Each file is opened once per path in WAL mode with incremental auto-vacuum, and reopened when its path changes
(tests point the gateway at a new database). Every caller runs on the event loop thread, as for the main database;
``tx()`` is an immediate transaction, so a second process using the same file could never interleave a claim.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from gateway.storage import storage


def beside_main_db(name: str, override: str = "") -> str:
    """``override`` when set, else ``name`` in the directory of the gateway's database."""
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(storage.DB_PATH)), name)


class SideDb:
    def __init__(self, path: Callable[[], str], init: Callable[[sqlite3.Connection], None]) -> None:
        self._path_fn = path
        self._init = init
        self.conn: Optional[sqlite3.Connection] = None
        self.path: Optional[str] = None

    def get(self) -> sqlite3.Connection:
        path = self._path_fn()
        if self.conn is None or self.path != path:
            self.close()
            conn = sqlite3.connect(path, check_same_thread=False, timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")   # effective when the file is new
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._init(conn)
            self.conn, self.path = conn, path
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn, self.path = None, None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.get()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def vacuum(self) -> None:
        """Return the pages of deleted rows to the file system."""
        self.get().execute("PRAGMA incremental_vacuum").fetchall()
