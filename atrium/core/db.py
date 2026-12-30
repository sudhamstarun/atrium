"""Embedded SQLite persistence (WAL mode + versioned SQL migrations)."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d+)_(.+)\.sql$")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    """Generate a unique string identifier."""
    return str(uuid4())


class Database:
    """Thin async wrapper around a single WAL-mode SQLite database."""

    def __init__(self, path: Path, migrations_dir: Path = MIGRATIONS_DIR) -> None:
        self.path = Path(path)
        self.migrations_dir = migrations_dir
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected.")
        return self._conn

    async def connect(self) -> None:
        """Open the SQLite database, enable WAL/FK pragmas, and apply pending migrations."""
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.commit()
        await self.migrate()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def migrate(self) -> list[str]:
        """Apply any unapplied NNN_*.sql migration files in numeric order."""
        await self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        await self.conn.commit()

        rows = await self.fetchall("SELECT version FROM schema_migrations")
        applied_versions = {int(row["version"]) for row in rows}

        candidates: list[tuple[int, str, Path]] = []
        if self.migrations_dir.exists():
            for sql_file in self.migrations_dir.iterdir():
                match = _MIGRATION_RE.match(sql_file.name)
                if match:
                    candidates.append((int(match.group(1)), match.group(2), sql_file))
        candidates.sort(key=lambda item: item[0])

        applied_now: list[str] = []
        for version, name, sql_file in candidates:
            if version in applied_versions:
                continue
            script = sql_file.read_text(encoding="utf-8")
            logger.info("Applying migration %03d_%s", version, name)
            await self.conn.executescript(script)
            await self.conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, utc_now_iso()),
            )
            await self.conn.commit()
            applied_now.append(f"{version:03d}_{name}")
        return applied_now

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Cursor:
        cursor = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cursor

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        cursor = await self.conn.execute(sql, params)
        try:
            row = await cursor.fetchone()
            return dict(row) if row is not None else None
        finally:
            await cursor.close()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(sql, params)
        try:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            await cursor.close()
