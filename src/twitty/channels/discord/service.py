"""Discord subservice: delivery sink + slash commands for subscription management."""

from __future__ import annotations

import asyncio
import os

import discord
from discord import app_commands

from ...core.api import Core
from ...core.events import NewTweets
from ...utils.log import setup_logger
from .commands import AccessPolicy, setup_commands
from .render import render_message

log = setup_logger("twitty.channel.discord")


class DiscordSubservice:
    def __init__(self, name: str, core: Core, config: dict):
        self.name = name  # instance name from db, e.g. "discord-main"
        self.core = core
        self.config = config
        self._policy = AccessPolicy.from_config(config)
        self._bot: discord.Client | None = None
        self._tree: app_commands.CommandTree | None = None
        self._task: asyncio.Task | None = None
        self._unsub = None
        self._ready = asyncio.Event()

    def _resolve_proxy(self) -> str | None:
        return (
            self.config.get("proxy")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
        )

    async def start(self) -> None:
        token = self.config.get("token")
        if not token:
            raise RuntimeError(
                f"discord channel '{self.name}' missing config key 'token'"
            )

        self._ready = asyncio.Event()
        intents = discord.Intents(guilds=True, messages=True)
        proxy = self._resolve_proxy()
        bot = discord.Client(intents=intents, proxy=proxy)
        tree = app_commands.CommandTree(bot)

        setup_commands(tree, self.core, self.name, policy=self._policy)

        @bot.event
        async def on_ready() -> None:
            assert tree is not None
            try:
                app_info = await bot.application_info()
                owners: set[str] = set()
                if app_info.team is not None:
                    owners.update(str(m.id) for m in app_info.team.members)
                elif app_info.owner is not None:
                    owners.add(str(app_info.owner.id))
                self._policy.owner_ids = owners
            except Exception:
                log.exception("failed to fetch discord application owner")
            await tree.sync()
            log.info("discord channel '%s' online as %s", self.name, bot.user)
            self._ready.set()

        self._bot = bot
        self._tree = tree
        self._unsub = self.core.events.subscribe(NewTweets, self._on_new_tweets)

        self._task = asyncio.create_task(bot.start(token), name=f"discord:{self.name}")
        ready_wait = asyncio.create_task(self._ready.wait())

        try:
            done, pending = await asyncio.wait(
                {ready_wait, self._task},
                timeout=60,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                if p is ready_wait:
                    p.cancel()
            if self._task in done:
                exc = self._task.exception() if not self._task.cancelled() else None
                raise RuntimeError(
                    f"discord channel '{self.name}' exited before ready: {exc}"
                ) from exc
            if ready_wait not in done:
                raise RuntimeError(
                    f"discord channel '{self.name}' failed to login within 60s"
                )

            await self._task
        finally:
            if not ready_wait.done():
                ready_wait.cancel()
            await self.stop()

    async def stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError, Exception:
                pass
        bot = self._bot
        self._bot = None
        if bot and not bot.is_closed():
            await bot.close()
            log.info("discord channel '%s' stopped", self.name)

    async def status(self) -> dict:
        return {
            "name": self.name,
            "kind": "discord",
            "running": bool(self._bot and not self._bot.is_closed()),
            "user": str(self._bot.user) if self._bot and self._bot.user else None,
        }

    # --- event handling ---

    @staticmethod
    def _matches_kind(sub, tweet) -> bool:
        kind_filter = str(
            sub.dest.get("type", "all")
        )  # all | tweets | retweets | quotes
        return kind_filter == "all" or tweet.kind == kind_filter.rstrip("s")

    async def _resolve_channel(self, channel_id: str):
        assert self._bot is not None
        cid = int(channel_id)
        channel = self._bot.get_channel(cid)
        if channel is not None:
            return channel
        try:
            return await self._bot.fetch_channel(cid)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log.warning("discord channel %s unavailable: %s", channel_id, e)
            return None

    async def _on_new_tweets(self, event: NewTweets) -> None:
        subs = [
            s
            for s in await self.core.list_subscriptions(
                channel_name=self.name, enabled_only=True
            )
            if s.target == event.target.lower()
            and s.account_name == event.account_name
        ]
        if not subs or not self._bot:
            return

        for tweet in event.tweets:
            for sub in subs:
                if self._matches_kind(sub, tweet):
                    await self._deliver(sub, tweet)

    async def _deliver(self, sub, tweet) -> None:
        channel_id = sub.dest.get("channel_id")
        if not channel_id:
            log.warning("subscription %d has no dest channel_id, skip", sub.id)
            return
        channel = await self._resolve_channel(str(channel_id))
        if channel is None:
            log.warning("discord channel %s not found (sub %d)", channel_id, sub.id)
            return
        guild = getattr(channel, "guild", None)
        guild_id = guild.id if guild is not None else None
        if not self._policy.can_deliver(guild_id=guild_id, channel_id=channel_id):
            log.warning(
                "skipping delivery to disallowed discord channel %s (sub %d)",
                channel_id,
                sub.id,
            )
            return

        mention = ""
        role_id = sub.dest.get("role_id")
        if role_id and guild is not None:
            role = guild.get_role(int(role_id))
            mention = f"{role.mention} " if role else ""

        payload = render_message(
            tweet,
            mention=mention,
            msg_template=sub.dest.get("msg"),
        )

        for attempt in range(3):
            try:
                await channel.send(
                    content=payload.content,
                    embeds=payload.embeds,
                    view=payload.view,
                )
                return
            except (TimeoutError, discord.HTTPException) as e:
                log.warning(
                    "deliver to %s failed (%d/3): %s", channel_id, attempt + 1, e
                )
                await asyncio.sleep(2 * (attempt + 1))
        log.error("giving up delivering tweet %s to %s", tweet.id, channel_id)
