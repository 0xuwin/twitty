"""Subservice protocol for managed long-running components of `twitty serve`."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Subservice(Protocol):
    """Managed long-running component owned by the runtime Registry."""

    name: str

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def status(self) -> dict: ...
