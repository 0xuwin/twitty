"""Discord slash commands and channel-level access control."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import discord
from discord import app_commands

from ...core.api import Core
from ...utils.log import setup_logger
from .render import render_subscriptions

log = setup_logger("twitty.channel.discord.cmds")

_CMD_TIMEOUT = 25.0


def _id_set(values) -> set[str]:
    if not values:
        return set()
    return {str(v).strip() for v in values if str(v).strip()}


@dataclass(slots=True)
class AccessPolicy:
    """Secure-by-default Discord access policy.

    - Management commands require the caller to be the bot owner (auto-detected
      at login) or listed in `allowed_users`.
    - When `allowed_guilds` or `allowed_channels` are configured, both
      management commands and tweet deliveries are restricted accordingly.
    """

    allowed_users: set[str] = field(default_factory=set)
    allowed_guilds: set[str] = field(default_factory=set)
    allowed_channels: set[str] = field(default_factory=set)
    owner_ids: set[str] = field(default_factory=set)

    @classmethod
    def from_config(cls, config: dict) -> AccessPolicy:
        return cls(
            allowed_users=_id_set(config.get("allowed_users")),
            allowed_guilds=_id_set(config.get("allowed_guilds")),
            allowed_channels=_id_set(config.get("allowed_channels")),
        )

    def can_deliver(
        self, *, guild_id: int | str | None, channel_id: int | str | None
    ) -> bool:
        if self.allowed_guilds and str(guild_id or "") not in self.allowed_guilds:
            return False
        if self.allowed_channels and str(channel_id or "") not in self.allowed_channels:
            return False
        return True

    def can_manage(
        self,
        *,
        user_id: int | str | None,
        guild_id: int | str | None,
        channel_id: int | str | None,
    ) -> bool:
        if not self.can_deliver(guild_id=guild_id, channel_id=channel_id):
            return False
        permitted = self.owner_ids | self.allowed_users
        if not permitted:
            return False
        return str(user_id or "") in permitted


def setup_commands(
    tree: app_commands.CommandTree,
    core: Core,
    instance_name: str,
    policy: AccessPolicy | None = None,
) -> None:
    access = policy or AccessPolicy()
    group = app_commands.Group(
        name="twitty",
        description="twitty notification management",
        default_permissions=discord.Permissions(administrator=True),
    )

    async def _check_access(itn: discord.Interaction) -> bool:
        if access.can_manage(
            user_id=itn.user.id,
            guild_id=itn.guild_id,
            channel_id=itn.channel_id,
        ):
            return True
        await itn.response.send_message(
            "Not authorized to manage twitty in this channel.", ephemeral=True
        )
        return False

    @group.command(name="add", description="Track a Twitter/X user in this channel")
    @app_commands.describe(
        username="Twitter/X username to track",
        role="Role to mention",
        type="Filter post kinds (default: all)",
        account="Twitter/X account alias to poll with (default: first active account)",
    )
    @app_commands.choices(
        type=[
            app_commands.Choice(name="all", value="all"),
            app_commands.Choice(name="tweets", value="tweets"),
            app_commands.Choice(name="retweets", value="retweets"),
            app_commands.Choice(name="quotes", value="quotes"),
        ]
    )
    async def add_notifier(
        itn: discord.Interaction,
        username: str,
        role: discord.Role | None = None,
        type: app_commands.Choice[str] | None = None,
        account: str | None = None,
    ) -> None:
        if not await _check_access(itn):
            return
        await itn.response.defer(ephemeral=True)
        clean_user = username.strip().lstrip("@")
        dest = {"channel_id": str(itn.channel_id)}
        if role:
            dest["role_id"] = str(role.id)
        if type:
            dest["type"] = type.value
        try:
            acct = account.strip() if account else core.default_account()
            await asyncio.wait_for(
                core.add_subscription(
                    target=clean_user,
                    account_name=acct,
                    channel_name=instance_name,
                    dest=dest,
                ),
                timeout=_CMD_TIMEOUT,
            )
            acct_label = core.account_label(acct)
            log.info(
                "added subscription @%s -> channel %s via '%s'",
                clean_user,
                itn.channel_id,
                acct,
            )
            await itn.followup.send(
                f"Tracking [@{clean_user}](https://x.com/{clean_user}) in this channel (Account: {acct_label}).",
                ephemeral=True,
            )
        except TimeoutError:
            log.warning("add notifier timed out for @%s", clean_user)
            await itn.followup.send(
                f"Timed out while adding @{clean_user} (X API took too long). Please retry.",
                ephemeral=True,
            )
        except Exception as e:
            log.exception("add notifier failed")
            await itn.followup.send(
                f"Failed to add subscription: {e}", ephemeral=True
            )

    @group.command(
        name="remove", description="Stop tracking a Twitter/X user in this channel"
    )
    @app_commands.describe(username="Twitter/X username to untrack")
    async def remove_notifier(itn: discord.Interaction, username: str) -> None:
        if not await _check_access(itn):
            return
        await itn.response.defer(ephemeral=True)
        clean_user = username.strip().lstrip("@")
        try:
            removed = await asyncio.wait_for(
                core.remove_subscription(
                    target=clean_user,
                    channel_name=instance_name,
                    channel_id=str(itn.channel_id),
                ),
                timeout=_CMD_TIMEOUT,
            )
        except TimeoutError:
            log.warning("remove notifier timed out for @%s", clean_user)
            await itn.followup.send(
                f"Timed out while removing @{clean_user}. Please retry.",
                ephemeral=True,
            )
            return
        if removed:
            log.info(
                "removed subscription @%s from channel %s", clean_user, itn.channel_id
            )
            await itn.followup.send(
                f"Stopped tracking [@{clean_user}](https://x.com/{clean_user}) in this channel.",
                ephemeral=True,
            )
        else:
            await itn.followup.send(
                f"No subscription found for @{clean_user} in this channel.",
                ephemeral=True,
            )

    @group.command(
        name="list", description="List subscriptions for this channel"
    )
    async def list_subscriptions(itn: discord.Interaction) -> None:
        if not await _check_access(itn):
            return
        await itn.response.defer(ephemeral=True)
        channel_id = str(itn.channel_id)
        subs = [
            s
            for s in await core.list_subscriptions(channel_name=instance_name)
            if s.dest.get("channel_id") == channel_id
        ]
        account_labels = {
            s.account_name: core.account_label(s.account_name) for s in subs
        }
        ch_name = getattr(itn.channel, "name", None)
        channel_label = f"#{ch_name}" if ch_name else None
        embed = render_subscriptions(
            subs,
            channel_label=channel_label,
            account_labels=account_labels,
        )
        await itn.followup.send(embed=embed, ephemeral=True)

    @tree.error
    async def on_app_command_error(
        itn: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        log.exception("discord app command failed: %s", error)
        if not itn.response.is_done():
            await itn.response.send_message(f"Command failed: {error}", ephemeral=True)

    tree.add_command(group)
