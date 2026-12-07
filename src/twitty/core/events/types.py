"""Event types emitted on the internal EventBus."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..tweety.models import Tweet


@dataclass(slots=True)
class Event:
    """Base event."""


@dataclass(slots=True)
class NewTweets(Event):
    """Deduplicated, time-sorted tweets discovered for a tracked target."""

    target: str
    account_name: str
    tweets: list[Tweet] = field(default_factory=list)
