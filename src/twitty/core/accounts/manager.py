"""AccountManager: the only owner of tweety sessions (shared by bot / sources / mcp)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ...db.database import Database
from ...utils.log import setup_logger
from ..tweety.wrapper import TwitterError
from .session import TwitterSession

log = setup_logger("twitty.accounts")


class AccountManager:
    def __init__(self, db: Database, data_dir: Path):
        self.db = db
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._sessions: dict[str, TwitterSession] = {}
        self._lock = asyncio.Lock()

    async def load_all(self) -> list[str]:
        """Create and connect sessions for all enabled accounts. Returns working names.

        A failing account is logged and skipped; it never crashes the serve.
        """
        rows = await self.db.execute_fetchall(
            "SELECT name, auth_token, ct0 FROM account WHERE enabled = 1"
        )
        for row in rows:
            try:
                await self.add_session(row["name"], row["auth_token"], row["ct0"] or "")
            except Exception:
                log.exception("account '%s' failed to load, skipping", row["name"])
        return list(self._sessions)

    async def add_session(
        self, name: str, auth_token: str, ct0: str = ""
    ) -> TwitterSession:
        async with self._lock:
            if name in self._sessions:
                return self._sessions[name]
            session = TwitterSession(
                name, auth_token, self.data_dir / "sessions", ct0=ct0
            )
            await session.connect()
            self._sessions[name] = session
            return session

    async def replace_session(
        self, name: str, auth_token: str, ct0: str = ""
    ) -> TwitterSession:
        async with self._lock:
            self._sessions.pop(name, None)
            sess_file = self.data_dir / "sessions" / f"{name}.tw_session"
            if sess_file.exists():
                sess_file.unlink()
            session = TwitterSession(
                name, auth_token, self.data_dir / "sessions", ct0=ct0
            )
            await session.connect()
            self._sessions[name] = session
            return session

    async def remove_session(self, name: str, *, purge_file: bool = False) -> None:
        async with self._lock:
            self._sessions.pop(name, None)
            if purge_file:
                sess_file = self.data_dir / "sessions" / f"{name}.tw_session"
                if sess_file.exists():
                    sess_file.unlink()

    def get(self, name: str) -> TwitterSession:
        session = self._sessions.get(name)
        if session is None:
            raise TwitterError(
                f"account '{name}' has no active session (is it logged in / enabled?)"
            )
        return session

    @property
    def names(self) -> list[str]:
        return list(self._sessions)
