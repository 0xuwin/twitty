"""Core facade: the public surface channel and source plugins depend on."""

from __future__ import annotations

from dataclasses import dataclass

from ..db.database import Database
from .accounts.manager import AccountManager
from .events import EventBus
from .subscription import Subscription, SubscriptionStore
from .tweety.wrapper import TweetyWrapper, TwitterError


@dataclass(slots=True)
class Core:
    """Wired core services injected into subservices and feed sources."""

    db: Database
    accounts: AccountManager
    events: EventBus
    subs: SubscriptionStore

    async def twitter_session(self, account_name: str) -> TweetyWrapper:
        session = self.accounts.get(account_name)
        await session.ensure_connected()
        return session.wrapper

    async def list_subscriptions(
        self, channel_name: str | None = None, *, enabled_only: bool = False
    ) -> list[Subscription]:
        return await self.subs.list_all(
            channel_name=channel_name, enabled_only=enabled_only
        )

    async def add_subscription(
        self,
        *,
        target: str,
        account_name: str | None = None,
        channel_name: str,
        dest: dict,
    ) -> int:
        clean_target = target.strip().lstrip("@")
        resolved_account = account_name or self.default_account()
        wrapper = await self.twitter_session(resolved_account)
        user = await wrapper.get_user(clean_target)
        await wrapper.follow(user)
        await wrapper.enable_notifications(user)
        return await self.subs.add(
            target=user.username,
            account_name=resolved_account,
            channel_name=channel_name,
            dest=dest,
        )

    async def remove_subscription(
        self, *, target: str, channel_name: str, channel_id: str | None = None
    ) -> int:
        clean_target = target.strip().lstrip("@")
        existing = await self.subs.list_all(channel_name=channel_name)
        affected_accounts = {
            s.account_name
            for s in existing
            if s.target == clean_target.lower()
            and (channel_id is None or s.dest.get("channel_id") == str(channel_id))
        }
        removed = await self.subs.remove_by(
            target=clean_target, channel_name=channel_name, channel_id=channel_id
        )
        if removed:
            remaining_all = await self.subs.list_all(enabled_only=True)
            for account_name in affected_accounts:
                still_tracked = any(
                    s.target == clean_target.lower() and s.account_name == account_name
                    for s in remaining_all
                )
                if not still_tracked:
                    try:
                        wrapper = await self.twitter_session(account_name)
                        user = await wrapper.get_user(clean_target)
                        await wrapper.disable_notifications(user)
                    except TwitterError:
                        pass  # best-effort
        return removed

    def default_account(self) -> str:
        names = self.accounts.names
        if not names:
            raise TwitterError("no logged-in twitter account; run `twitty login` first")
        return names[0]

    def account_label(self, account_name: str) -> str:
        """Format account alias with its logged-in X handle when active."""
        try:
            username = self.accounts.get(account_name).username
        except TwitterError:
            username = None
        return f"{account_name} (@{username})" if username else account_name
