"""Thin thread-safe SQLite wrapper shared by the hub and the phone."""

from __future__ import annotations

import sqlite3
import threading
from typing import Any, Iterable, List, Optional


class Database:
    def __init__(self, path: str, schema: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(schema)
            self._conn.commit()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur.rowcount

    def all(self, sql: str, params: Iterable[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def copy_to(self, path: str) -> None:
        """A consistent copy of the whole database in a new file, even while others write."""
        dest = sqlite3.connect(path)
        try:
            with self._lock:
                self._conn.backup(dest)
        finally:
            dest.close()

    def replace_from(self, path: str, tables: List[str]) -> int:
        """Swap these tables' rows for another database's, in one go: all of them or none. Columns only one side has
        are left at their defaults. Returns the rows copied."""
        src = sqlite3.connect(path)
        src.row_factory = sqlite3.Row
        copied = 0
        try:
            with self._lock:
                try:
                    self._conn.execute("BEGIN")
                    for table in tables:
                        mine = [r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")]
                        theirs = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
                        self._conn.execute(f"DELETE FROM {table}")
                        cols = [c for c in theirs if c in mine]
                        if not cols:
                            continue
                        names = ", ".join(cols)
                        rows = src.execute(f"SELECT {names} FROM {table}").fetchall()
                        self._conn.executemany(f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' * len(cols))})",
                                               [tuple(r) for r in rows])
                        copied += len(rows)
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
        finally:
            src.close()
        return copied
