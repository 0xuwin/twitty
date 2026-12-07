"""FeedSource protocol for polling data sources."""

from __future__ import annotations

from ..utils.log import setup_logger


class FeedSource:
    """Minimal base for feed sources managed by Supervisor."""

    name: str = "source"

    def __init__(self, poll_interval: float):
        self.poll_interval = poll_interval
        self.log = setup_logger(f"twitty.source.{self.name}")

    def start(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError
