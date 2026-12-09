"""Thin database wrapper so the same Ledger code runs on SQLite (mode A) and PostgreSQL (mode B).

    db = Db("sqlite:///tmp/biohive.db")         # or "sqlite://:memory:"
    db = Db("postgresql://biohive:biohive@localhost:5432/biohive")   # needs psycopg 3

SQL is written with '?' placeholders; for PostgreSQL they are rewritten to '%s'.
Rows come back as dicts. `with db.tx():` opens one transaction (re-entrant: nested blocks
join the outer transaction), commits on success and rolls back on any exception.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

SCHEMA = Path(__file__).resolve().parent.parent / "schema.sql"

# Columns added to a table after it was first created. `CREATE TABLE IF NOT EXISTS` leaves an existing
# table as it is, so load_schema adds these to a database kept from an older version (D27).
ADDED_COLUMNS = (("ledger_commands", "task_id", "TEXT"), ("ledger_commands", "worker_id", "TEXT"))


class Db:
    def __init__(self, url: str):
        self.url = url
        self._depth = 0
        if url.startswith("sqlite://"):
            self.kind = "sqlite"
            # sqlite://:memory:  |  sqlite:///relative.db  |  sqlite:////absolute/path.db
            path = ":memory:" if url == "sqlite://:memory:" else url[len("sqlite:///"):]
            self.path = path
            self.con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            self.con.row_factory = sqlite3.Row
            self.con.execute("PRAGMA foreign_keys = ON")
            self.con.execute("PRAGMA busy_timeout = 5000")
        elif url.startswith("postgresql://"):
            import psycopg  # type: ignore  (optional dependency, mode B)
            from psycopg.rows import dict_row  # type: ignore
            self.kind = "postgres"
            self.con = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        else:
            raise ValueError(f"unsupported database url: {url}")

    @classmethod
    def sqlite(cls, path: str | Path) -> "Db":
        return cls(f"sqlite:///{Path(path).resolve()}" if str(path) != ":memory:" else "sqlite://:memory:")

    # ------------------------------------------------------------------ sql
    def _sql(self, sql: str) -> str:
        if self.kind != "postgres":
            return sql
        return sql.replace("%", "%%").replace("?", "%s")     # psycopg uses %s; a literal % must be doubled

    def execute(self, sql: str, params: tuple | list = ()) -> Any:
        if self.kind == "postgres" and not params:
            return self.con.execute(sql.replace("?", "%s") if "?" in sql else sql)
        return self.con.execute(self._sql(sql), tuple(params))

    @property
    def IntegrityError(self) -> type:
        if self.kind == "sqlite":
            return sqlite3.IntegrityError
        import psycopg  # type: ignore
        return psycopg.errors.IntegrityError

    def reset_postgres(self) -> None:
        """Drop and recreate the public schema (tests only)."""
        self.con.execute("DROP SCHEMA public CASCADE")
        self.con.execute("CREATE SCHEMA public")

    def one(self, sql: str, params: tuple | list = ()) -> Optional[dict]:
        r = self.execute(sql, params).fetchone()
        return dict(r) if r is not None else None

    def all(self, sql: str, params: tuple | list = ()) -> list[dict]:
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        r = self.execute(sql, params).fetchone()
        if r is None:
            return None
        return r[0] if self.kind == "sqlite" else next(iter(r.values()))

    def rowcount(self, sql: str, params: tuple | list = ()) -> int:
        return self.execute(sql, params).rowcount

    @contextmanager
    def tx(self) -> Iterator["Db"]:
        outer = self._depth == 0
        if outer:
            self.con.execute("BEGIN IMMEDIATE" if self.kind == "sqlite" else "BEGIN")
        self._depth += 1
        try:
            yield self
        except BaseException:
            self._depth -= 1
            if outer:
                self.con.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if outer:
                self.con.execute("COMMIT")

    def load_schema(self, path: Path = SCHEMA) -> None:
        text = path.read_text()
        if self.kind == "sqlite":
            self.con.executescript(text)
        else:
            self.con.execute(text)
        for table, column, sql_type in ADDED_COLUMNS:
            if column not in self.columns(table):
                self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")

    def columns(self, table: str) -> set[str]:
        if self.kind == "sqlite":
            return {r["name"] for r in self.all(f"PRAGMA table_info({table})")}
        return {r["column_name"] for r in self.all(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ? AND table_schema = current_schema()",
            (table,))}

    def close(self) -> None:
        self.con.close()
