"""Core engine: logger, EventBus, Deduplicator, Core facade, and NotificationsFeed."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .db import Store, Subscription, norm_target
from .twitter import AccountManager, Tweet, TwitterClient, TwitterError


def setup_logger(name: str = "twitty", level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(h)
        logger.setLevel(level)
        logger.propagate = False
    return logger


log = setup_logger("twitty.engine")


@dataclass(slots=True)
class NewTweets:
    target: str
    account_name: str
    tweets: list[Tweet] = field(default_factory=list)


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[type, list[Callable[[Any], Awaitable[None]]]] = defaultdict(list)
        self._tasks: set[asyncio.Task] = set()

    def subscribe(self, event_type: type, handler: Callable[[Any], Awaitable[None]]) -> Callable[[], None]:
        self._subs[event_type].append(handler)
        return lambda: self._subs[event_type].remove(handler) if handler in self._subs[event_type] else None

    async def publish(self, event: Any) -> None:
        if not (handlers := list(self._subs.get(type(event), ()))):
            return
        for h, res in zip(handlers, await asyncio.gather(*(h(event) for h in handlers), return_exceptions=True), strict=True):
            if isinstance(res, Exception):
                log.error("event handler %r failed on %s: %s", h, type(event).__name__, res, exc_info=res)

    def publish_nowait(self, event: Any) -> None:
        t = asyncio.create_task(self.publish(event))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)


def _iso_ts(s: str) -> float:
    dt = datetime.fromisoformat(s)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


class Deduplicator:
    """O(1) sliding tweet-id window + epoch-second watermark filter."""

    def __init__(self, seen_window: int = 5000):
        self._seen: deque[str] = deque(maxlen=seen_window)
        self._seen_set: set[str] = set()

    def filter_new(self, tweets: list[Tweet], watermark: str | None) -> list[Tweet]:
        wm_ts = _iso_ts(watermark) if watermark else None
        seen, seen_set, maxlen = self._seen, self._seen_set, self._seen.maxlen
        fresh: list[Tweet] = []
        for t in tweets:
            if t.id in seen_set:
                continue
            if len(seen) == maxlen:
                seen_set.discard(seen[0])
            seen.append(t.id)
            seen_set.add(t.id)
            ts = t.created_ts if t.created_ts is not None else _iso_ts(t.created_on)
            if wm_ts is None or ts > wm_ts:
                fresh.append(t)
        if len(fresh) > 1:
            fresh.sort(key=lambda t: t.created_ts or 0.0)
        return fresh


@dataclass(slots=True)
class Core:
    store: Store
    accounts: AccountManager
    events: EventBus

    async def twitter_client(self, account_name: str) -> TwitterClient:
        c = self.accounts.get(account_name)
        await c.connect()
        return c

    def list_subscriptions(self, channel_name: str | None = None, *, enabled_only: bool = False) -> list[Subscription]:
        return self.store.sub_list(channel_name=channel_name, enabled_only=enabled_only)

    async def add_subscription(self, *, target: str, account_name: str | None = None, channel_name: str, dest: dict) -> int:
        acct = account_name or self.default_account()
        client = await self.twitter_client(acct)
        user = await client.get_user(target)
        await client.call("follow_user", user.id)
        await client.call("enable_user_notification", user.id)
        return self.store.sub_add(target=user.username, account_name=acct, channel_name=channel_name, dest=dest)

    async def remove_subscription(self, *, target: str, channel_name: str, channel_id: str | None = None) -> int:
        clean = norm_target(target)
        affected = {
            s.account_name for s in self.store.sub_list(channel_name=channel_name)
            if s.target == clean and (channel_id is None or s.dest.get("channel_id") == str(channel_id))
        }
        removed = self.store.sub_remove_by(target=clean, channel_name=channel_name, channel_id=channel_id)
        if removed:
            remaining = self.store.sub_list(enabled_only=True)
            for acct in affected:
                if not any(s.target == clean and s.account_name == acct for s in remaining):
                    try:
                        c = await self.twitter_client(acct)
                        await c.call("disable_user_notification", (await c.get_user(clean)).id)
                    except TwitterError:
                        pass
        return removed

    def default_account(self) -> str:
        if not self.accounts.names:
            raise TwitterError("no logged-in twitter account; run `twitty login` first")
        return self.accounts.names[0]

    def account_label(self, account_name: str) -> str:
        try:
            u = self.accounts.get(account_name).username
        except TwitterError:
            u = None
        return f"{account_name} (@{u})" if u else account_name


class NotificationsFeed:
    def __init__(self, core: Core, poll_interval: float = 60.0):
        self.core, self.poll_interval, self.dedup = core, poll_interval, Deduplicator()
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self) -> None:
        for acct in self.core.accounts.names:
            self.start_account(acct)
        if self._tasks:
            log.info("notifications feed started for accounts: %s (interval=%ss)", list(self._tasks), self.poll_interval)

    def start_account(self, account_name: str) -> None:
        if not ((t := self._tasks.get(account_name)) and not t.done()):
            self._tasks[account_name] = asyncio.create_task(self._poll(account_name), name=f"notif:{account_name}")

    async def stop_account(self, account_name: str) -> None:
        if (t := self._tasks.pop(account_name, None)) and not t.done():
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

    async def stop(self) -> None:
        await asyncio.gather(*(self.stop_account(n) for n in list(self._tasks)))

    async def _poll(self, account_name: str) -> None:
        client = self.core.accounts.get(account_name)
        while True:
            try:
                targets = {
                    s.target for s in self.core.list_subscriptions(enabled_only=True)
                    if s.source_type == "notifications" and s.account_name == account_name
                }
                if targets:
                    by_author: dict[str, list[Tweet]] = {}
                    for tw in await client.get_tweet_notifications():
                        by_author.setdefault(tw.author.username.lower(), []).append(tw)
                    wm_updates, events = [], []
                    for tgt in targets:
                        if (cands := by_author.get(tgt)) and (fresh := self.dedup.filter_new(cands, self.core.store.get_watermark(tgt, account_name))):
                            wm_updates.append((tgt, account_name, fresh[-1].created_on))
                            events.append(NewTweets(target=tgt, account_name=account_name, tweets=fresh))
                    if wm_updates:
                        self.core.store.set_watermarks(wm_updates)
                        for ev in events:
                            log.info("found %d new tweet(s) for @%s", len(ev.tweets), ev.target)
                            self.core.events.publish_nowait(ev)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("notifications poll failed for account '%s'", account_name)
            await asyncio.sleep(self.poll_interval)
