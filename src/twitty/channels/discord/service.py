"""Discord subservice: access control, slash commands, and concurrent per-channel delivery."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import discord
from discord import app_commands

from ...engine import Core, NewTweets, setup_logger
from ..common import fanout, resolve_proxy, retry_async, route_tweets
from .render import RenderedMessage, render_message, render_subscriptions

log = setup_logger("twitty.channel.discord")
_CMD_TIMEOUT = 25.0
_MAX_DELIVERY_CONCURRENCY = 16


def _ids(values) -> set[str]:
    return {str(v).strip() for v in (values or ()) if str(v).strip()}


@dataclass(slots=True)
class AccessPolicy:
    allowed_users: set[str] = field(default_factory=set)
    allowed_guilds: set[str] = field(default_factory=set)
    allowed_channels: set[str] = field(default_factory=set)
    owner_ids: set[str] = field(default_factory=set)

    @classmethod
    def from_config(cls, config: dict) -> AccessPolicy:
        return cls(_ids(config.get("allowed_users")), _ids(config.get("allowed_guilds")), _ids(config.get("allowed_channels")))

    def can_deliver(self, *, guild_id: int | str | None, channel_id: int | str | None) -> bool:
        return (not self.allowed_guilds or str(guild_id or "") in self.allowed_guilds) and (
            not self.allowed_channels or str(channel_id or "") in self.allowed_channels
        )

    def can_manage(self, *, user_id: int | str | None, guild_id: int | str | None, channel_id: int | str | None) -> bool:
        return self.can_deliver(guild_id=guild_id, channel_id=channel_id) and str(user_id or "") in (self.owner_ids | self.allowed_users)


def setup_commands(tree: app_commands.CommandTree, core: Core, instance_name: str, policy: AccessPolicy | None = None) -> None:
    access = policy or AccessPolicy()
    group = app_commands.Group(
        name="twitty", description="twitty notification management", default_permissions=discord.Permissions(administrator=True)
    )

    async def _guard(itn: discord.Interaction) -> bool:
        if access.can_manage(user_id=itn.user.id, guild_id=itn.guild_id, channel_id=itn.channel_id):
            return True
        await itn.response.send_message("Not authorized to manage twitty in this channel.", ephemeral=True)
        return False

    @group.command(name="add", description="Track a Twitter/X user in this channel")
    @app_commands.choices(type=[app_commands.Choice(name=k, value=k) for k in ("all", "tweets", "retweets", "quotes")])
    async def cmd_add(
        itn: discord.Interaction, username: str, role: discord.Role | None = None,
        type: app_commands.Choice[str] | None = None, account: str | None = None,
    ) -> None:
        if not await _guard(itn):
            return
        await itn.response.defer(ephemeral=True)
        clean = username.strip().lstrip("@")
        dest = {"channel_id": str(itn.channel_id)}
        if role:
            dest["role_id"] = str(role.id)
        if type:
            dest["type"] = type.value
        try:
            acct = account.strip() if account else core.default_account()
            await asyncio.wait_for(
                core.add_subscription(target=clean, account_name=acct, channel_name=instance_name, dest=dest),
                timeout=_CMD_TIMEOUT,
            )
            log.info("added subscription @%s -> channel %s via '%s'", clean, itn.channel_id, acct)
            await itn.followup.send(f"Tracking [@{clean}](https://x.com/{clean}) in this channel (Account: {core.account_label(acct)}).", ephemeral=True)
        except TimeoutError:
            await itn.followup.send(f"Timed out while adding @{clean} (X API took too long). Please retry.", ephemeral=True)
        except Exception as e:
            log.exception("add notifier failed")
            await itn.followup.send(f"Failed to add subscription: {e}", ephemeral=True)

    @group.command(name="remove", description="Stop tracking a Twitter/X user in this channel")
    async def cmd_remove(itn: discord.Interaction, username: str) -> None:
        if not await _guard(itn):
            return
        await itn.response.defer(ephemeral=True)
        clean = username.strip().lstrip("@")
        try:
            removed = await asyncio.wait_for(
                core.remove_subscription(target=clean, channel_name=instance_name, channel_id=str(itn.channel_id)),
                timeout=_CMD_TIMEOUT,
            )
        except TimeoutError:
            await itn.followup.send(f"Timed out while removing @{clean}. Please retry.", ephemeral=True)
            return
        if removed:
            log.info("removed subscription @%s from channel %s", clean, itn.channel_id)
        await itn.followup.send(
            f"Stopped tracking [@{clean}](https://x.com/{clean}) in this channel." if removed else f"No subscription found for @{clean} in this channel.",
            ephemeral=True,
        )

    @group.command(name="list", description="List subscriptions for this channel")
    async def cmd_list(itn: discord.Interaction) -> None:
        if not await _guard(itn):
            return
        await itn.response.defer(ephemeral=True)
        subs = [s for s in core.list_subscriptions(channel_name=instance_name) if s.dest.get("channel_id") == str(itn.channel_id)]
        ch_name = getattr(itn.channel, "name", None)
        embed = render_subscriptions(
            subs,
            channel_label=f"#{ch_name}" if ch_name else None,
            account_labels={s.account_name: core.account_label(s.account_name) for s in subs},
        )
        await itn.followup.send(embed=embed, ephemeral=True)

    @tree.error
    async def on_err(itn: discord.Interaction, error: app_commands.AppCommandError) -> None:
        log.exception("discord app command failed: %s", error)
        if not itn.response.is_done():
            await itn.response.send_message(f"Command failed: {error}", ephemeral=True)

    tree.add_command(group)


class DiscordSubservice:
    def __init__(self, name: str, core: Core, config: dict):
        self.name, self.core, self.config = name, core, config
        self._policy = AccessPolicy.from_config(config)
        self._bot: discord.Client | None = None
        self._task: asyncio.Task | None = None
        self._unsub = None
        self._ready = asyncio.Event()
        self._sem = asyncio.Semaphore(_MAX_DELIVERY_CONCURRENCY)
        self._dest_locks: dict[str, asyncio.Lock] = {}

    async def wait_ready(self, timeout: float = 15.0) -> bool:
        if self._ready.is_set():
            return True
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def start(self) -> None:
        token = self.config.get("token")
        if not token:
            raise RuntimeError(f"discord channel '{self.name}' missing config key 'token'")
        self._ready.clear()
        bot = discord.Client(
            intents=discord.Intents(guilds=True, messages=True),
            proxy=resolve_proxy(self.config, allow_all_proxy=False),
        )
        tree = app_commands.CommandTree(bot)
        setup_commands(tree, self.core, self.name, policy=self._policy)

        @bot.event
        async def on_ready() -> None:
            if not self._ready.is_set():
                try:
                    info = await bot.application_info()
                    self._policy.owner_ids = {str(m.id) for m in info.team.members} if info.team else ({str(info.owner.id)} if info.owner else set())
                except Exception:
                    log.exception("failed to fetch discord application owner")
                await tree.sync()
                self._ready.set()
            self.core.stats.record_channel_ok(self.name)
            log.info("discord channel '%s' online as %s", self.name, bot.user)

        self._bot = bot
        self._unsub = self.core.events.subscribe(NewTweets, self._on_new_tweets)
        self._task = asyncio.create_task(bot.start(token), name=f"discord:{self.name}")
        ready_wait = asyncio.create_task(self._ready.wait())
        try:
            done, _ = await asyncio.wait({ready_wait, self._task}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            if not ready_wait.done():
                ready_wait.cancel()
            if self._task in done:
                exc = self._task.exception() if not self._task.cancelled() else None
                raise RuntimeError(f"discord channel '{self.name}' exited before ready: {exc}") from exc
            if ready_wait not in done:
                raise RuntimeError(f"discord channel '{self.name}' failed to login within 60s")
            await self._task
        finally:
            if not ready_wait.done():
                ready_wait.cancel()
            await self.stop()

    async def stop(self) -> None:
        self._ready.clear()
        if self._unsub:
            self._unsub()
            self._unsub = None
        if task := self._task:
            self._task = None
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError, Exception:
                    pass
        if bot := self._bot:
            self._bot = None
            if not bot.is_closed():
                await bot.close()
                log.info("discord channel '%s' stopped", self.name)

    async def status(self) -> dict:
        return {
            "name": self.name, "kind": "discord",
            "running": bool(self._bot and not self._bot.is_closed()),
            "user": str(self._bot.user) if self._bot and self._bot.user else None,
        }

    async def _resolve_channel(self, channel_id: str):
        assert self._bot is not None
        if ch := self._bot.get_channel(int(channel_id)):
            return ch
        try:
            return await self._bot.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log.warning("discord channel %s unavailable: %s", channel_id, e)
            return None

    async def _deliver_tweet(
        self, ch, cid: str, dkey: str, tw, payload: RenderedMessage, allowed: discord.AllowedMentions
    ) -> bool:
        existing = self.core.store.delivery_get(self.name, dkey, tw.edit_root_id)

        async def _attempt() -> None:
            nonlocal existing
            if existing is not None:
                mid, _ = existing
                try:
                    await ch.get_partial_message(int(mid)).edit(
                        content=payload.content, embeds=payload.embeds, view=payload.view, allowed_mentions=allowed
                    )
                    self.core.store.delivery_save(self.name, dkey, tw.edit_root_id, mid)
                    return
                except discord.NotFound:
                    existing = None
            sent = await ch.send(content=payload.content, embeds=payload.embeds, view=payload.view, allowed_mentions=allowed)
            if sent is not None and (sid := getattr(sent, "id", None)) is not None:
                self.core.store.delivery_save(self.name, dkey, tw.edit_root_id, str(sid))

        return await retry_async(
            _attempt,
            retry_on=(TimeoutError, discord.HTTPException),
            retry_after_fn=lambda e: getattr(e, "retry_after", None),
            on_retry=lambda n, e, d: log.warning("deliver to %s failed (%d/3): %s (retry in %.1fs)", cid, n, e, d),
        )

    async def _on_new_tweets(self, event: NewTweets) -> None:
        if not self._bot:
            return
        grouped = route_tweets(self.core, self.name, event, key_fn=lambda s: str(cid) if (cid := s.dest.get("channel_id")) else None)
        cache: dict[tuple[str, str, str | None], RenderedMessage] = {}

        async def _deliver_channel(cid: str, items: list[tuple]) -> None:
            async with self._dest_locks.setdefault(cid, asyncio.Lock()):
                if (ch := await self._resolve_channel(cid)) is None:
                    return
                guild = getattr(ch, "guild", None)
                if not self._policy.can_deliver(guild_id=guild.id if guild else None, channel_id=cid):
                    log.warning("skipping delivery to disallowed discord channel %s", cid)
                    return
                seen_keys: set[tuple[str, str, str | None]] = set()
                for sub, tweets in items:
                    rid = sub.dest.get("role_id")
                    role = guild.get_role(int(rid)) if (rid and guild) else None
                    mention, tpl = (f"{role.mention} " if role else ""), sub.dest.get("msg")
                    allowed = discord.AllowedMentions(everyone=False, users=False, roles=[role] if role else False)
                    dkey = f"{cid}:{rid or ''}:{tpl or ''}" if (rid or tpl) else cid
                    for tw in tweets:
                        seen_key = (tw.edit_root_id, mention, tpl)
                        if seen_key in seen_keys:
                            continue
                        seen_keys.add(seen_key)
                        cache_key = (tw.id, mention, tpl)
                        if (payload := cache.get(cache_key)) is None:
                            payload = cache[cache_key] = render_message(tw, mention=mention, msg_template=tpl)
                        ok = await self._deliver_tweet(ch, cid, dkey, tw, payload, allowed)
                        self.core.stats.record_delivery(self.name, ok=ok)
                        if not ok:
                            log.error("giving up delivering tweet %s to %s", tw.id, cid)

        await fanout(grouped, _deliver_channel, sem=self._sem, logger=log)
