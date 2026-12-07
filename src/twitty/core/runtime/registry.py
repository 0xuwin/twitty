"""Subservice registry: lifecycle tracking and crash restart with backoff."""

from __future__ import annotations

import asyncio
import time

from ...utils.log import setup_logger
from .subservice import Subservice

log = setup_logger("twitty.registry")

HEALTHY_UPTIME = 60.0
MAX_CONSECUTIVE_FAILURES = 5
BASE_BACKOFF = 30.0
MAX_BACKOFF = 300.0


class Registry:
    def __init__(self) -> None:
        self._available: dict[str, Subservice] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._started_at: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._next_retry: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    def register(self, service: Subservice) -> None:
        self._available[service.name] = service

    def get(self, name: str) -> Subservice | None:
        return self._available.get(name)

    def unregister(self, name: str) -> None:
        self._available.pop(name, None)
        self._started_at.pop(name, None)
        self._failures.pop(name, None)
        self._next_retry.pop(name, None)

    def running(self) -> list[str]:
        return [n for n, t in self._tasks.items() if not t.done()]

    async def start(self, name: str, *, _reset_failures: bool = True) -> None:
        service = self._available.get(name)
        if service is None:
            raise KeyError(f"unknown subservice '{name}'")
        if name in self._tasks and not self._tasks[name].done():
            return

        if _reset_failures:
            self._failures.pop(name, None)
            self._next_retry.pop(name, None)

        self._started_at[name] = time.monotonic()

        async def _runner() -> None:
            log.info("subservice '%s' starting", name)
            try:
                await service.start()
                log.info("subservice '%s' exited", name)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("subservice '%s' crashed", name)
                raise

        self._tasks[name] = asyncio.create_task(_runner(), name=f"subservice:{name}")

    async def stop(self, name: str) -> None:
        service = self._available.get(name)
        task = self._tasks.get(name)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError, Exception:
                pass
        elif task and task.done() and not task.cancelled():
            task.exception()
        if service:
            try:
                await service.stop()
            except Exception:
                log.exception("subservice '%s' raised during stop", name)
        self._tasks.pop(name, None)
        self._started_at.pop(name, None)
        self._failures.pop(name, None)
        self._next_retry.pop(name, None)
        log.info("subservice '%s' stopped", name)

    async def stop_all(self) -> None:
        for name in list(self._tasks):
            await self.stop(name)
        for bg in list(self._bg_tasks):
            bg.cancel()
        self._bg_tasks.clear()

    def check_and_restart(self) -> list[str]:
        """Restart unexpectedly exited subservices with exponential backoff."""
        now = time.monotonic()
        restarted: list[str] = []
        for name, task in list(self._tasks.items()):
            if not (task.done() and not task.cancelled()):
                continue

            if name not in self._next_retry:
                task.exception()
                uptime = now - self._started_at.get(name, now)
                count = (
                    1 if uptime >= HEALTHY_UPTIME else self._failures.get(name, 0) + 1
                )
                self._failures[name] = count
                if count > MAX_CONSECUTIVE_FAILURES:
                    log.error(
                        "subservice '%s' failed %d times consecutively; giving up auto-restart",
                        name,
                        count,
                    )
                    self._tasks.pop(name, None)
                    continue
                delay = min(BASE_BACKOFF * (2 ** (count - 1)), MAX_BACKOFF)
                self._next_retry[name] = now + delay
                log.warning(
                    "subservice '%s' died (attempt %d/%d), retrying in %.0fs",
                    name,
                    count,
                    MAX_CONSECUTIVE_FAILURES,
                    delay,
                )
                continue

            if now < self._next_retry[name]:
                continue

            self._next_retry.pop(name, None)
            self._tasks.pop(name, None)
            restarted.append(name)
            bg = asyncio.get_running_loop().create_task(
                self.start(name, _reset_failures=False),
                name=f"restart:{name}",
            )
            self._bg_tasks.add(bg)
            bg.add_done_callback(self._bg_tasks.discard)
        return restarted
