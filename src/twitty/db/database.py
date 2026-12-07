"""Async SQLite wrapper with serialized single-writer queue and WAL mode."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import aiosqlite

_SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
_WriteItem = tuple[str, tuple, asyncio.Future[None]]


class Database:
    """Serialize writes through one worker task while permitting concurrent reads."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._write_queue: asyncio.Queue[_WriteItem] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        if self.path != ":memory:":
            db_path = Path(self.path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(db_path.parent, 0o700)
            except OSError:
                pass
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.executescript(_SCHEMA)
        await self._ensure_columns()
        await self._conn.commit()
        if self.path != ":memory:" and Path(self.path).exists():
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self._worker = asyncio.create_task(self._write_loop(), name="DBWriter")

    async def _ensure_columns(self) -> None:
        assert self._conn is not None
        async with self._conn.execute("PRAGMA table_info(account)") as cursor:
            cols = {row["name"] for row in await cursor.fetchall()}
        if "ct0" not in cols:
            await self._conn.execute(
                "ALTER TABLE account ADD COLUMN ct0 TEXT NOT NULL DEFAULT ''"
            )

    async def close(self) -> None:
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None
        while not self._write_queue.empty():
            _, _, fut = self._write_queue.get_nowait()
            if not fut.done():
                fut.set_exception(RuntimeError("database closed"))
            self._write_queue.task_done()
        if self._conn:
            await self._conn.close()
            self._conn = None

    async def _write_loop(self) -> None:
        assert self._conn is not None
        while True:
            sql, params, fut = await self._write_queue.get()
            try:
                async with self._conn.cursor() as cursor:
                    await cursor.execute(sql, params)
                    await self._conn.commit()
            except Exception as exc:
                try:
                    await self._conn.rollback()
                except Exception:
                    pass
                if not fut.done():
                    fut.set_exception(exc)
            else:
                if not fut.done():
                    fut.set_result(None)
            finally:
                self._write_queue.task_done()

    async def write(self, sql: str, params: tuple = ()) -> None:
        """Enqueue a write statement and propagate any SQL error to the caller."""
        if self._worker is None or self._worker.done():
            raise RuntimeError("db writer is not running")
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        await self._write_queue.put((sql, params, fut))
        await fut

    async def execute_fetchall(
        self, sql: str, params: tuple = ()
    ) -> list[aiosqlite.Row]:
        assert self._conn is not None
        async with self._conn.execute(sql, params) as cursor:
            return list(await cursor.fetchall())

    async def execute_fetchone(
        self, sql: str, params: tuple = ()
    ) -> aiosqlite.Row | None:
        assert self._conn is not None
        async with self._conn.execute(sql, params) as cursor:
            return await cursor.fetchone()
