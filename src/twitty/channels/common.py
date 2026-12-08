"""Shared channel utilities: proxy resolution, media helpers, routing, fanout, and jittered retries."""

from __future__ import annotations

import asyncio
import logging
import os
import random
from collections import defaultdict
from collections.abc import Awaitable, Callable

from ..db import Subscription
from ..engine import Core, NewTweets
from ..twitter import Media, Tweet

_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


def resolve_proxy(config: dict, *, allow_all_proxy: bool = True) -> str | None:
    keys = _PROXY_ENV_KEYS if allow_all_proxy else _PROXY_ENV_KEYS[:4]
    return next((v for v in (config.get("proxy"), *(os.environ.get(k) for k in keys)) if v), None)


def format_media_summary(*medias: Media) -> str:
    """Format combined media counts like `2 Videos · 3 Images · 1 GIF`."""
    v = sum(m.video_count for m in medias)
    p = sum(m.photo_count for m in medias)
    g = sum(m.gif_count for m in medias)
    if not (v or p or g):
        for m in medias:
            if not m.urls:
                continue
            if m.type == "video":
                v += len(m.urls)
            elif m.type == "animated_gif":
                g += len(m.urls)
            else:
                p += len(m.urls)
    return " · ".join(
        f"{n} {s if n == 1 else pl}"
        for n, s, pl in ((v, "Video", "Videos"), (p, "Image", "Images"), (g, "GIF", "GIFs"))
        if n
    )


def collect_video_links(tweet: Tweet, *, limit: int = 4) -> list[str]:
    return [
        u
        for m in (tweet.media, tweet.quoted_media)
        for u in (m.video_urls or ([m.video_url] if m.video_url and m.type in ("video", "animated_gif") else []))
    ][:limit]


def route_tweets[T](
    core: Core,
    channel_name: str,
    event: NewTweets,
    *,
    key_fn: Callable[[Subscription], T | None],
) -> dict[T, list[tuple[Subscription, list[Tweet]]]]:
    """Filter enabled subscriptions for an event and group matched tweets by destination key."""
    target = event.target.lower()
    grouped: dict[T, list[tuple[Subscription, list[Tweet]]]] = defaultdict(list)
    for sub in core.list_subscriptions(channel_name=channel_name, enabled_only=True):
        if sub.target != target or sub.account_name != event.account_name:
            continue
        if (dest_key := key_fn(sub)) is None:
            continue
        kf = str(sub.dest.get("type", "all"))
        if matched := [t for t in event.tweets if kf == "all" or t.kind == kf.rstrip("s")]:
            grouped[dest_key].append((sub, matched))
    return grouped


async def fanout[T](
    items: dict[T, list[tuple[Subscription, list[Tweet]]]],
    worker: Callable[[T, list[tuple[Subscription, list[Tweet]]]], Awaitable[None]],
    *,
    sem: asyncio.Semaphore,
    logger: logging.Logger,
) -> None:
    """Run per-destination workers concurrently with bounded concurrency and explicit error logging."""
    if not items:
        return

    async def _guarded(dest_key: T, entries: list[tuple[Subscription, list[Tweet]]]) -> None:
        async with sem:
            try:
                await worker(dest_key, entries)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("delivery worker failed for destination %r", dest_key)

    await asyncio.gather(*(_guarded(k, v) for k, v in items.items()))


async def retry_async(
    fn: Callable[[], Awaitable[None]],
    *,
    attempts: int = 3,
    retry_on: tuple[type[BaseException], ...],
    retry_after_fn: Callable[[BaseException], float | None] | None = None,
    max_retry_after: float = 30.0,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> bool:
    """Execute `fn` with bounded retries and jittered backoff (or bounded explicit `retry_after`)."""
    for attempt in range(1, attempts + 1):
        try:
            await fn()
            return True
        except retry_on as exc:
            if attempt >= attempts:
                return False
            explicit = retry_after_fn(exc) if retry_after_fn else None
            if explicit is not None and explicit > max_retry_after:
                return False
            delay = max(0.0, explicit) if explicit is not None else (2.0 * attempt) + random.uniform(0.0, 0.5)
            if on_retry:
                on_retry(attempt, exc, delay)
            await asyncio.sleep(delay)
    return False
