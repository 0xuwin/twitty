"""Single logged-in twitter session (one tweety Twitter instance)."""

from __future__ import annotations

import os
from pathlib import Path

from tweety import TwitterAsync

from ..tweety.compat import apply_tweety_patches
from ..tweety.wrapper import TweetyWrapper, TwitterError


class TwitterSession:
    def __init__(self, name: str, auth_token: str, data_dir: Path, ct0: str = ""):
        apply_tweety_patches()
        self.name = name
        self.auth_token = auth_token.strip()
        self.ct0 = ct0.strip()
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(data_dir, 0o700)
        except OSError:
            pass
        # tweety FileSession: directory is derived from the session name path
        self._session_path = data_dir / f"{name}.tw_session"
        self._app = TwitterAsync(str(self._session_path), timeout=10.0)
        self._app.request._retries = 3
        self.wrapper = TweetyWrapper(self._app)
        self.connected = False

    def _restrict_session_file(self) -> None:
        if self._session_path.exists():
            try:
                os.chmod(self._session_path, 0o600)
            except OSError:
                pass

    async def connect(self) -> None:
        """Load existing session cookies, else authenticate with stored cookies/token."""
        if self.connected:
            return
        try:
            if await self._app.connect():
                self.connected = True
                self._restrict_session_file()
                return
        except Exception:
            pass  # fall through to cookie/token auth
        try:
            if self.ct0:
                await self._app.load_cookies(
                    {"auth_token": self.auth_token, "ct0": self.ct0}
                )
            else:
                await self._app.load_auth_token(self.auth_token)
            self.connected = True
            self._restrict_session_file()
        except Exception as e:
            raise TwitterError(
                f"account '{self.name}' failed to authenticate: {e}"
            ) from e

    async def ensure_connected(self) -> None:
        if not self.connected:
            await self.connect()

    @property
    def username(self) -> str | None:
        me = getattr(self._app, "me", None) or getattr(self._app, "user", None)
        return getattr(me, "username", None) if me is not None else None
