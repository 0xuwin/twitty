"""Core engine: logger, drainable EventBus, composite-cursor Deduplicator, Core facade, and poller."""

from __future__ import annotations

import asyncio
import random
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .db import Store, Subscription, format_error, norm_target, setup_logger
from .twitter import AccountManager, Tweet, TwitterClient, TwitterError

log = setup_logger("twitty.engine")
_POLL_TIMEOUT = 45.0
_HYDRATE_TIMEOUT = 8.0
_HYDRATE_CONCURRENCY = 3
_EDIT_WINDOW_S = 3900.0  # X allows editing within 60 minutes; add 5 min buffer


def _is_pool_timeout(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if type(cur).__name__ == "PoolTimeout":
            return True
        cur = cur.__cause__ or cur.__context__
    return False


@dataclass(slots=True)
class NewTweets:
    target: str
    account_name: str
    tweets: list[Tweet] = field(default_factory=list)


@dataclass(slots=True)
class HealthStats:
    """Lightweight operational telemetry exposed via `twitty status`."""

    started_at: float = field(default_factory=time.monotonic)
    account_polls_ok: dict[str, str] = field(default_factory=dict)
    account_last_err: dict[str, str] = field(default_factory=dict)
    account_error_streak: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    account_emitted: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    channel_last_ok: dict[str, str] = field(default_factory=dict)
    channel_last_err: dict[str, str] = field(default_factory=dict)
    channel_error_streak: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    channel_delivered: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    channel_failed: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def record_poll_ok(self, account: str, emitted: int) -> None:
        self.account_polls_ok[account] = self._now_iso()
        self.account_last_err.pop(account, None)
        self.account_error_streak[account] = 0
        if emitted:
            self.account_emitted[account] += emitted

    def record_poll_err(self, account: str, err: str) -> None:
        self.account_last_err[account] = err
        self.account_error_streak[account] += 1

    def record_channel_ok(self, channel: str) -> None:
        self.channel_last_ok[channel] = self._now_iso()
        self.channel_last_err.pop(channel, None)
        self.channel_error_streak[channel] = 0

    def record_channel_err(self, channel: str, err: str) -> None:
        self.channel_last_err[channel] = err
        self.channel_error_streak[channel] += 1

    def record_delivery(self, channel: str, *, ok: bool) -> None:
        (self.channel_delivered if ok else self.channel_failed)[channel] += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "uptime_s": round(time.monotonic() - self.started_at, 1),
            "polls": {
                acct: {
                    "last_ok": self.account_polls_ok.get(acct),
                    "last_error": self.account_last_err.get(acct),
                    "error_streak": self.account_error_streak.get(acct, 0),
                    "emitted": self.account_emitted.get(acct, 0),
                }
                for acct in sorted(set(self.account_polls_ok) | set(self.account_last_err) | set(self.account_emitted))
            },
            "channels": {
                ch: {
                    "last_ok": self.channel_last_ok.get(ch),
                    "last_error": self.channel_last_err.get(ch),
                    "error_streak": self.channel_error_streak.get(ch, 0),
                }
                for ch in sorted(set(self.channel_last_ok) | set(self.channel_last_err))
            },
            "deliveries": {
                ch: {"ok": self.channel_delivered.get(ch, 0), "failed": self.channel_failed.get(ch, 0)}
                for ch in sorted(set(self.channel_delivered) | set(self.channel_failed))
            },
        }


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
        results = await asyncio.gather(*(h(event) for h in handlers), return_exceptions=True)
        for h, res in zip(handlers, results, strict=True):
            if isinstance(res, Exception):
                log.error("event handler %r failed on %s: %s", h, type(event).__name__, res, exc_info=res)

    def publish_nowait(self, event: Any) -> None:
        t = asyncio.create_task(self.publish(event))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def drain(self, timeout: float = 10.0) -> None:
        """Wait for all in-flight async deliveries to finish before shutdown."""
        if not self._tasks:
            return
        pending = list(self._tasks)
        _, still = await asyncio.wait(pending, timeout=timeout)
        for t in still:
            t.cancel()
        if still:
            await asyncio.gather(*still, return_exceptions=True)


def _iso_ts(s: str) -> float:
    dt = datetime.fromisoformat(s)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def _snowflake(tid: str) -> int:
    return int(tid) if tid.isdigit() else 0


def _parse_watermark(watermark: str | None) -> tuple[float | None, int | None]:
    """Parse either legacy `ISO` or composite `ISO|tweet_id` watermark cursor."""
    if not watermark:
        return None, None
    iso, sep, tid = watermark.partition("|")
    return _iso_ts(iso), (_snowflake(tid) if sep and tid.isdigit() else None)


def format_watermark(tweet: Tweet) -> str:
    return f"{tweet.created_on}|{tweet.id}"


def make_seen_key(tweet_id: str, scope: str = "") -> str:
    return f"{scope}:{tweet_id}" if scope else tweet_id


class Deduplicator:
    """O(1) sliding tweet-id window + composite `(epoch, snowflake_id)` watermark filter.

    Handles X's 1-second timestamp granularity without dropping same-second thread replies,
    and scopes seen IDs per account so multiple accounts tracking the same target stay isolated.
    """

    def __init__(self, seen_window: int = 5000, initial_seen: Iterable[str] | None = None):
        self._seen: deque[str] = deque(maxlen=seen_window)
        self._seen_set: set[str] = set()
        self.mark_seen(initial_seen or ())

    def _remember(self, key: str) -> None:
        if key in self._seen_set:
            return
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(key)
        self._seen_set.add(key)

    def mark_seen(self, keys: Iterable[str], *, scope: str = "") -> None:
        for k in keys:
            self._remember(make_seen_key(k, scope))

    def filter_new(
        self, tweets: list[Tweet], watermark: str | None, *, scope: str = "", commit: bool = True
    ) -> list[Tweet]:
        wm_ts, wm_id = _parse_watermark(watermark)
        fresh: list[Tweet] = []
        batch_seen: set[str] = set()
        for t in tweets:
            key = make_seen_key(t.id, scope)
            if key in self._seen_set or key in batch_seen:
                continue
            ts = t.created_ts if t.created_ts is not None else _iso_ts(t.created_on)
            if wm_ts is not None:
                if ts < wm_ts:
                    continue
                if ts == wm_ts and (wm_id is None or _snowflake(t.id) <= wm_id):
                    continue
            batch_seen.add(key)
            fresh.append(t)
        if len(fresh) > 1:
            fresh.sort(key=lambda t: (t.created_ts or 0.0, _snowflake(t.id)))
        if commit:
            for t in fresh:
                self._remember(make_seen_key(t.id, scope))
        return fresh


@dataclass(slots=True)
class Core:
    store: Store
    accounts: AccountManager
    events: EventBus
    stats: HealthStats = field(default_factory=HealthStats)

    async def twitter_client(self, account_name: str) -> TwitterClient:
        c = self.accounts.get(account_name)
        await c.connect()
        return c

    def list_subscriptions(self, channel_name: str | None = None, *, enabled_only: bool = False) -> list[Subscription]:
        return self.store.sub_list(channel_name=channel_name, enabled_only=enabled_only)

    async def add_subscription(self, *, target: str, account_name: str | None = None, channel_name: str, dest: dict) -> int:
        acct = account_name or self.default_account()
        if self.store.sub_exists(target=target, channel_name=channel_name, dest=dest):
            raise ValueError(f"already subscribed to @{norm_target(target)} on channel '{channel_name}'")
        client = await self.twitter_client(acct)
        user = await client.get_user(target)
        if self.store.sub_exists(target=user.username, channel_name=channel_name, dest=dest):
            raise ValueError(f"already subscribed to @{norm_target(user.username)} on channel '{channel_name}'")
        await client.call("follow_user", user.id)
        await client.call("enable_user_notification", user.id)
        # Seed initial watermark to now(UTC) so newly tracked accounts do not flood historical posts.
        return self.store.sub_add(
            target=user.username, account_name=acct, channel_name=channel_name, dest=dest, seed_watermark=True
        )

    async def remove_subscription(
        self, *, target: str, channel_name: str, channel_id: str | None = None, thread_id: str | None = None
    ) -> int:
        clean = norm_target(target)
        affected = {
            s.account_name for s in self.store.sub_list(channel_name=channel_name)
            if s.target == clean
            and (channel_id is None or s.dest.get("channel_id") == str(channel_id))
            and (thread_id is None or str(s.dest.get("thread_id") or "") == str(thread_id))
        }
        removed = self.store.sub_remove_by(
            target=clean, channel_name=channel_name, channel_id=channel_id, thread_id=thread_id
        )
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
        self.core, self.poll_interval = core, poll_interval
        self.dedup = Deduplicator(initial_seen=core.store.load_seen_ids())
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
        hydrate_sem = asyncio.Semaphore(_HYDRATE_CONCURRENCY)

        async def _hydrate(tw: Tweet, *, check_edit: bool = False) -> Tweet:
            async with hydrate_sem:
                try:
                    return await asyncio.wait_for(
                        client.hydrate_long_tweet(tw, check_edit=check_edit), timeout=_HYDRATE_TIMEOUT
                    )
                except TimeoutError:
                    log.debug("hydration timed out for tweet %s; delivering truncated text", tw.id)
                    return tw

        consecutive_errors = 0
        while True:
            sleep_for = self.poll_interval
            try:
                targets = {
                    s.target for s in self.core.list_subscriptions(enabled_only=True)
                    if s.source_type == "notifications" and s.account_name == account_name
                }
                if targets:
                    raw_tweets = await asyncio.wait_for(client.get_tweet_notifications(), timeout=_POLL_TIMEOUT)
                    by_author: dict[str, list[Tweet]] = {}
                    for tw in raw_tweets:
                        by_author.setdefault(tw.author.username.lower(), []).append(tw)
                    wm_updates: list[tuple[str, str, str]] = []
                    emitted_keys: list[str] = []
                    events: list[NewTweets] = []
                    for tgt in targets:
                        cands = by_author.get(tgt)
                        if not cands:
                            continue
                        wm = self.core.store.get_watermark(tgt, account_name)
                        fresh = self.dedup.filter_new(cands, wm, scope=account_name, commit=False)
                        if fresh:
                            wm_ts, wm_id = _parse_watermark(wm)
                            # Ignore seeded watermarks (no prior tweet ID) and never let retweets advance edit window.
                            ref_ts = wm_ts if wm_id is not None else None
                            to_hydrate: list[tuple[Tweet, bool]] = []
                            for t in fresh:
                                t_ts = t.created_ts if t.created_ts is not None else _iso_ts(t.created_on)
                                maybe_edit = (
                                    (not t.is_retweet)
                                    and (t.root_id is None)
                                    and (ref_ts is not None)
                                    and (t_ts - ref_ts) <= _EDIT_WINDOW_S
                                )
                                to_hydrate.append((t, maybe_edit))
                                if not t.is_retweet:
                                    ref_ts = t_ts
                            fresh = list(await asyncio.gather(*(_hydrate(t, check_edit=me) for t, me in to_hydrate)))
                            wm_updates.append((tgt, account_name, format_watermark(fresh[-1])))
                            emitted_keys.extend(make_seen_key(t.id, account_name) for t in fresh)
                            collapsed = list({t.edit_root_id: t for t in fresh}.values())
                            events.append(NewTweets(target=tgt, account_name=account_name, tweets=collapsed))
                    if wm_updates:
                        self.core.store.set_watermarks(wm_updates, seen_ids=emitted_keys)
                        self.dedup.mark_seen(emitted_keys)
                        for ev in events:
                            log.info("found %d new tweet(s) for @%s", len(ev.tweets), ev.target)
                            self.core.events.publish_nowait(ev)
                    consecutive_errors = 0
                    self.core.stats.record_poll_ok(account_name, len(emitted_keys))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                self.core.stats.record_poll_err(account_name, format_error(exc))
                if consecutive_errors >= 2 or _is_pool_timeout(exc):
                    await client.reset_session()
                sleep_for = min(self.poll_interval * (2 ** min(consecutive_errors, 4)), 300.0) + random.uniform(0.0, 2.0)
                log.exception(
                    "notifications poll failed for account '%s' (streak=%d, retry in %.1fs)",
                    account_name,
                    consecutive_errors,
                    sleep_for,
                )
            await asyncio.sleep(sleep_for)
