from __future__ import annotations

import os
import threading
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
URL_FILE = PROJECT_ROOT / "runtime" / "database_url"

_local = threading.local()


def database_url() -> str:
    configured = os.environ.get("POD_SYNC_DATABASE_URL", "").strip()
    if configured:
        return configured
    if URL_FILE.is_file():
        stored = URL_FILE.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    raise RuntimeError(
        "未配置 PostgreSQL。设置 POD_SYNC_DATABASE_URL，或把连接串写入 runtime/database_url。"
    )


def _thread_connection() -> psycopg.Connection:
    """Return this thread's reusable connection, reconnecting when broken.

    Every earlier caller opened a new PostgreSQL connection for a single
    query. SCRAM authentication (PBKDF2) made each page request and each of the
    history imports pay tens of milliseconds; reusing one connection per thread
    removes that overhead without changing transaction semantics.
    """

    conn = getattr(_local, "connection", None)
    if conn is not None:
        try:
            if not conn.closed and not conn.broken:
                return conn
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
    conn = psycopg.connect(database_url(), row_factory=dict_row)
    _local.connection = conn
    return conn


def reset_connection() -> None:
    """Close and forget the current thread's connection."""

    conn = getattr(_local, "connection", None)
    _local.connection = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


class _ConnectionScope:
    """psycopg transaction scope (commit / rollback) around a pooled connection."""

    _conn: psycopg.Connection | None = None

    def __enter__(self) -> psycopg.Connection:
        self._conn = _thread_connection()
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        conn = self._conn
        self._conn = None
        if conn is None:
            return False
        try:
            if exc_type is None:
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            reset_connection()
        return False


def connect() -> _ConnectionScope:
    return _ConnectionScope()


def init_db() -> None:
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    with connect() as conn:
        conn.execute(schema)
        conn.commit()
