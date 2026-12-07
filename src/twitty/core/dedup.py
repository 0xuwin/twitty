"""Two-level dedup: tweet-id set (recent window) + per-target watermark timestamp."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime

from .tweety.models import Tweet


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


class Deduplicator:
    def __init__(self, seen_window: int = 5000):
        self._seen: deque[str] = deque(maxlen=seen_window)
        self._seen_set: set[str] = set()

    def _remember(self, tweet_id: str) -> None:
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(tweet_id)
        self._seen_set.add(tweet_id)

    def filter_new(self, tweets: list[Tweet], watermark: str | None) -> list[Tweet]:
        """Return tweets strictly newer than watermark and never seen, sorted by time."""
        wm = parse_iso(watermark).astimezone(UTC) if watermark else None
        fresh = []
        for t in tweets:
            if t.id in self._seen_set:
                continue
            self._remember(t.id)
            if wm is not None and parse_iso(t.created_on) <= wm:
                continue
            fresh.append(t)
        fresh.sort(key=lambda t: parse_iso(t.created_on).astimezone(UTC))
        return fresh
