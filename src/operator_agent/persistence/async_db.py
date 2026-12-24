"""Async read facade over SQLite backed by aiosqlite.

``Database`` remains the single transactional writer used by
``OperatorService``. Async HTTP read/readiness endpoints use this facade so
queries do not block the event loop.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import aiosqlite

from .db import MIGRATIONS

CURRENT_SCHEMA_VERSION = MIGRATIONS[-1][0]


class AsyncDatabase:
    """Read-only aiosqlite facade opening a short-lived connection per query."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._closed = False

    def _target(self) -> str:
        return str(self.path)

    def _ensure_available(self) -> None:
        if self._closed:
            raise RuntimeError("AsyncDatabase is closed")
        if self._target() != ":memory:" and not self.path.exists():
            raise FileNotFoundError(f"database not found: {self.path}")

    async def fetch_all(
        self, sql: str, params: tuple[Any, ...] | list[Any] = ()
    ) -> list[dict[str, Any]]:
        self._ensure_available()
        conn = await aiosqlite.connect(self._target(), timeout=30.0)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA busy_timeout=30000")
            async with conn.execute(sql, tuple(params)) as cursor:
                rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            await conn.close()

    async def fetch_one(
        self, sql: str, params: tuple[Any, ...] | list[Any] = ()
    ) -> dict[str, Any] | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def schema_version(self) -> int:
        """Return the highest applied migration version, or 0 if unmigrated."""
        self._ensure_available()
        conn = await aiosqlite.connect(self._target(), timeout=30.0)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA busy_timeout=30000")
            try:
                async with conn.execute(
                    "SELECT MAX(version) AS v FROM schema_migrations"
                ) as cursor:
                    row = await cursor.fetchone()
            except aiosqlite.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return 0
                raise
            return int(row["v"] or 0) if row is not None else 0
        finally:
            await conn.close()

    async def close(self) -> None:
        self._closed = True
