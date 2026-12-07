"""Minimal asyncio publish/subscribe event bus."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable

from .types import Event

Handler = Callable[[Event], Awaitable[None]]

log = logging.getLogger(__name__)


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[type[Event], list[Handler]] = defaultdict(list)
        self._tasks: set[asyncio.Task] = set()

    def subscribe(
        self, event_type: type[Event], handler: Handler
    ) -> Callable[[], None]:
        self._handlers[event_type].append(handler)

        def unsubscribe() -> None:
            try:
                self._handlers[event_type].remove(handler)
            except ValueError:
                pass

        return unsubscribe

    async def publish(self, event: Event) -> None:
        for handler in list(self._handlers[type(event)]):
            try:
                await handler(event)
            except Exception:
                # handlers are isolated; one failing sink must not break others
                log.exception(
                    "event handler %r failed for %s", handler, type(event).__name__
                )

    def publish_nowait(self, event: Event) -> None:
        task = asyncio.get_running_loop().create_task(
            self.publish(event), name=f"emit:{type(event).__name__}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
