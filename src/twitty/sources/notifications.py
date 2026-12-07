"""Notifications feed: poll each logged-in account's twitter notification stream
(follow + notification bell -> notification tab), fan out new tweets per
tracked target as NewTweets events.
"""

from __future__ import annotations

import asyncio

from ..core.api import Core
from ..core.dedup import Deduplicator
from ..core.events import NewTweets
from ..utils.log import setup_logger
from .base import FeedSource

log = setup_logger("twitty.source.notifications")


class NotificationsFeed(FeedSource):
    name = "notifications"

    def __init__(self, core: Core, poll_interval: float = 60.0):
        super().__init__(poll_interval)
        self.core = core
        self.dedup = Deduplicator()
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self) -> None:
        for account_name in self.core.accounts.names:
            self.start_account(account_name)
        if self._tasks:
            log.info(
                "notifications feed started for accounts: %s (interval=%ss)",
                list(self._tasks),
                self.poll_interval,
            )

    def start_account(self, account_name: str) -> None:
        existing = self._tasks.get(account_name)
        if existing and not existing.done():
            return
        self._tasks[account_name] = asyncio.create_task(
            self._poll_account(account_name), name=f"notif:{account_name}"
        )

    async def stop_account(self, account_name: str) -> None:
        task = self._tasks.pop(account_name, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def stop(self) -> None:
        for name in list(self._tasks):
            await self.stop_account(name)

    async def _targets_for(self, account_name: str) -> dict[str, list]:
        """target -> enabled subscriptions polled by this account."""
        subs = await self.core.subs.list_all(enabled_only=True)
        result: dict[str, list] = {}
        for s in subs:
            if s.source_type == "notifications" and s.account_name == account_name:
                result.setdefault(s.target, []).append(s)
        return result

    async def _poll_account(self, account_name: str) -> None:
        session = self.core.accounts.get(account_name)
        while True:
            try:
                targets = await self._targets_for(account_name)
                if not targets:
                    await asyncio.sleep(self.poll_interval)
                    continue

                tweets = await session.wrapper.get_tweet_notifications()
                by_author: dict[str, list] = {}
                for t in tweets:
                    by_author.setdefault(t.author.username.lower(), []).append(t)

                for target in targets:
                    candidates = by_author.get(target, [])
                    if not candidates:
                        continue
                    watermark = await self.core.subs.get_watermark(target, account_name)
                    fresh = self.dedup.filter_new(candidates, watermark)
                    if not fresh:
                        continue
                    await self.core.subs.set_watermark(
                        target, account_name, fresh[-1].created_on
                    )
                    self.log.info("found %d new tweet(s) for @%s", len(fresh), target)
                    self.core.events.publish_nowait(
                        NewTweets(
                            target=target, account_name=account_name, tweets=fresh
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "notifications poll failed for account '%s'", account_name
                )
            await asyncio.sleep(self.poll_interval)
