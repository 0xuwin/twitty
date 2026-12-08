from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from twitty.channels.discord.render import (
    _format_media_summary,
    escape_markdown,
    render_message,
    render_subscriptions,
    truncate,
)
from twitty.channels.discord.service import AccessPolicy, DiscordSubservice
from twitty.db import Store, Subscription
from twitty.engine import Core, EventBus, NewTweets
from twitty.twitter import AccountManager, Media, Tweet, User


def _user(uid: str, username: str, name: str) -> User:
    return User(id=uid, username=username, name=name, avatar_url=f"https://pbs.twimg.com/profile_images/{uid}/a_200x200.jpg")


def _button_labels(view) -> list[str]:
    return [c["label"] for row in view.to_components() for c in row.get("components", [])]


class TestTextUtils:
    def test_escape_markdown_preserves_urls(self):
        out = escape_markdown("check *this* https://example.com/foo_bar_baz end_word")
        assert "https://example.com/foo_bar_baz" in out
        assert r"\*this\*" in out and r"end\_word" in out

    def test_truncate_edge_cases(self):
        assert truncate("", 10) == ""
        assert truncate("short", 10) == "short"
        assert truncate("abcdef", 4) == "abc…"


class TestDiscordRender:
    def test_plain_post_single_card(self):
        t = Tweet("1", "Hello *world*", _user("1", "evilcos", "Cos(余弦)😶‍🌫️"), "2026-12-07T00:00:00+00:00", "https://x.com/evilcos/status/1")
        msg = render_message(t)
        assert msg.content is None and len(msg.embeds) == 1
        assert msg.embeds[0].author.name == "Cos(余弦)😶‍🌫️ (@evilcos)"
        assert msg.embeds[0].footer.text == "Post"
        assert _button_labels(msg.view) == ["View on X"]

    def test_multi_photo_grid_capped_at_four(self):
        urls = [f"https://pbs/{i}.jpg" for i in range(5)]
        t = Tweet("2", "photos", _user("1", "alice", "Alice"), "2026-12-07T00:00:00+00:00", "https://x.com/alice/status/2", media=Media(type="photo", urls=urls, photo_count=5))
        msg = render_message(t)
        assert len(msg.embeds) == 4 and all(e.url == t.url for e in msg.embeds)
        assert msg.embeds[0].footer.text == "Post\u2002|\u20025 Images"

    def test_retweet_dual_card_and_multi_video_buttons(self):
        t = Tweet(
            "3", "video thread", _user("1", "alice", "Alice"), "2026-12-07T00:00:00+00:00", "https://x.com/alice/status/3",
            is_retweet=True, retweeted_author=_user("2", "bob", "Bob"), retweeted_url="https://x.com/bob/status/30",
            media=Media(type="video", urls=["https://pbs/v1.jpg", "https://pbs/v2.jpg"], video_urls=["https://vid/1.mp4", "https://vid/2.mp4"], video_count=2),
        )
        msg = render_message(t)
        assert len(msg.embeds) == 3
        assert msg.embeds[0].description == "-# Retweeted"
        assert msg.embeds[1].author.name == "Bob (@bob)"
        assert msg.embeds[1].footer.text == "Retweet\u2002|\u20022 Videos"
        assert _button_labels(msg.view) == ["View on X", "Video 1", "Video 2"]

    def test_quote_dual_card_and_mention_header(self):
        t = Tweet(
            "4", "great point", _user("1", "alice", "Alice"), "2026-12-07T00:00:00+00:00", "https://x.com/alice/status/4",
            is_quote=True, quoted_author=_user("2", "bob", "Bob"), quoted_text="original thought", quoted_url="https://x.com/bob/status/40",
        )
        msg = render_message(t, mention="<@&999> ")
        assert msg.content == "<@&999> **@alice** quoted" and len(msg.embeds) == 2
        assert msg.embeds[0].description == "great point\n\n-# Quoted"
        assert msg.embeds[1].author.name == "Bob (@bob)" and msg.embeds[1].footer.text == "Quote"
        assert _button_labels(msg.view) == ["View on X", "Quoted post"]

        # Safe template substitution blocks format-string traversal and ignores unknown keys
        safe = render_message(t, msg_template="hi {author} {url.__class__} {missing}")
        assert safe.content == "hi @alice {url.__class__} {missing}"

    def test_retweet_of_quote_three_cards(self):
        t = Tweet(
            "5", "bob comment", _user("1", "alice", "Alice"), "2026-12-07T00:00:00+00:00", "https://x.com/alice/status/5",
            is_retweet=True, retweeted_author=_user("2", "bob", "Bob"), retweeted_url="https://x.com/bob/status/50",
            quoted_author=_user("3", "carol", "Carol"), quoted_text="carol original", quoted_url="https://x.com/carol/status/500",
        )
        msg = render_message(t)
        assert len(msg.embeds) == 3
        assert msg.embeds[0].description == "-# Retweeted"
        assert msg.embeds[1].description == "bob comment\n\n-# Quoted"
        assert msg.embeds[2].author.name == "Carol (@carol)" and msg.embeds[2].footer.text == "Retweet"

    def test_media_summary_pluralization(self):
        assert _format_media_summary(Media()) == ""
        assert _format_media_summary(Media(video_count=1)) == "1 Video"
        assert _format_media_summary(Media(video_count=2, photo_count=3, gif_count=1)) == "2 Videos · 3 Images · 1 GIF"


class TestDiscordAccessPolicy:
    def test_default_denies_strangers_and_allows_owner(self):
        policy = AccessPolicy.from_config({})
        assert policy.can_manage(user_id=100, guild_id=1, channel_id=10) is False
        policy.owner_ids = {"42"}
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=10) is True
        assert policy.can_manage(user_id=100, guild_id=1, channel_id=10) is False

    def test_channel_guild_and_user_whitelists(self):
        policy = AccessPolicy.from_config({"allowed_users": [99], "allowed_guilds": ["1"], "allowed_channels": ["10", "20"]})
        policy.owner_ids = {"42"}
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=10) is True
        assert policy.can_manage(user_id=99, guild_id=1, channel_id=20) is True
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=30) is False
        assert policy.can_deliver(guild_id=1, channel_id=30) is False
        assert policy.can_manage(user_id=42, guild_id=2, channel_id=10) is False
        assert policy.can_deliver(guild_id=2, channel_id=10) is False
        assert policy.can_manage(user_id=777, guild_id=1, channel_id=10) is False
        assert policy.can_deliver(guild_id=1, channel_id=10) is True


class TestRenderSubscriptions:
    def test_empty_list_embed(self):
        embed = render_subscriptions([], channel_label="#general")
        assert embed.title == "Tracked Accounts" and "No accounts" in embed.description and embed.footer.text == "#general"

    def test_populated_list_has_links_account_label_and_no_db_id(self):
        subs = [
            Subscription(42, "notifications", "blocksecteam", "main", "discord-main", {"channel_id": "10", "role_id": "999", "type": "tweets"}, None, True),
            Subscription(99, "notifications", "evilcos", "alt", "discord-main", {"channel_id": "10"}, None, False),
        ]
        embed = render_subscriptions(subs, channel_label="#general", account_labels={"main": "main (@uwin_hu)", "alt": "alt"})
        assert "#42" not in embed.description and "#99" not in embed.description
        assert "[@blocksecteam](https://x.com/blocksecteam)" in embed.description
        assert "Account: main (@uwin_hu)" in embed.description and "Type: tweets" in embed.description and "Mention: <@&999>" in embed.description
        assert "[@evilcos](https://x.com/evilcos)" in embed.description and "Account: alt" in embed.description and "Disabled" in embed.description
        assert embed.footer.text == "#general\u2002|\u20022 subscriptions"


class TestConcurrentDelivery:
    async def test_per_channel_concurrency_preserves_order_and_isolates_slow_channel(self, tmp_path: Path):
        store = Store(tmp_path / "t.db")
        store.open()
        try:
            store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "101"})
            store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "101", "type": "tweets"})
            store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "102"})
            core = Core(store, AccountManager(store, tmp_path), EventBus())
            svc = DiscordSubservice("dc", core, {})

            order: list[tuple[int, str]] = []
            seen_mentions = []

            class _FakeChannel:
                def __init__(self, cid: int, delay: float):
                    self.cid, self.delay, self.guild = cid, delay, None

                async def send(self, *, content, embeds, view, allowed_mentions):
                    seen_mentions.append(allowed_mentions)
                    await asyncio.sleep(self.delay)
                    order.append((self.cid, embeds[0].description))

            channels = {101: _FakeChannel(101, 0.08), 102: _FakeChannel(102, 0.005)}
            svc._bot = SimpleNamespace(get_channel=channels.get)

            tweets = [
                Tweet("1", "first", _user("1", "alice", "Alice"), "2026-12-07T00:00:01+00:00", "https://x.com/alice/status/1"),
                Tweet("2", "second", _user("1", "alice", "Alice"), "2026-12-07T00:00:02+00:00", "https://x.com/alice/status/2"),
            ]
            await svc._on_new_tweets(NewTweets(target="alice", account_name="main", tweets=tweets))

            # Fast channel 102 finishes both tweets in order BEFORE slow channel 101 finishes; overlapping subs do not duplicate
            assert [m for c, m in order if c == 102] == ["first", "second"]
            assert [m for c, m in order if c == 101] == ["first", "second"]
            assert order[0][0] == 102 and order[1][0] == 102
            assert all(not am.everyone and not am.users for am in seen_mentions)
        finally:
            store.close()
