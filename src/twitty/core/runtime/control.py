"""ControlServer: unix-socket JSON-lines control channel for the running serve process.

Protocol: one JSON request per line -> one JSON response per line, then the
connection may send more requests. Socket file is chmod 0600, owner-only.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from inspect import isawaitable as _isawaitable
from pathlib import Path
from typing import Any

from ...utils.log import setup_logger

log = setup_logger("twitty.control")

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class ControlServer:
    def __init__(self, sock_path: Path):
        self.sock_path = Path(sock_path)
        self._handlers: dict[str, Handler] = {}
        self._server: asyncio.Server | None = None

    def handle(self, cmd: str, fn: Handler) -> None:
        self._handlers[cmd] = fn

    async def start(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.sock_path.exists():
            self.sock_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._on_client, path=str(self.sock_path)
        )
        os.chmod(self.sock_path, 0o600)
        log.info("control socket listening at %s", self.sock_path)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self.sock_path.exists():
            self.sock_path.unlink()

    async def _on_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while line := await reader.readline():
                try:
                    req = json.loads(line)
                    cmd = req.get("cmd", "")
                    args = req.get("args", {})
                    handler = self._handlers.get(cmd)
                    if handler is None:
                        resp = {"ok": False, "error": f"unknown command '{cmd}'"}
                    else:
                        result = handler(args)
                        resp = await result if _isawaitable(result) else result
                except Exception as e:
                    resp = {"ok": False, "error": str(e)}
                writer.write(
                    (json.dumps(resp, ensure_ascii=False, default=str) + "\n").encode()
                )
                await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def send_control(
    sock_path: Path, cmd: str, args: dict[str, Any]
) -> dict[str, Any] | None:
    """Client-side helper. Returns None if the socket is unreachable (serve not running)."""
    if not sock_path.exists():
        return None
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
    except ConnectionError, FileNotFoundError:
        return None
    try:
        writer.write((json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=30)
        return json.loads(line) if line else None
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
