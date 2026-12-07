from __future__ import annotations

from twitty.channels.discord.commands import AccessPolicy
from twitty.channels.discord.render import (
    _format_media_summary,
    render_message,
    render_subscriptions,
)
from twitty.core.subscription import Subscription
from twitty.core.tweety.models import Media, Tweet, User
from twitty.utils.text import escape_markdown, truncate


def _user(uid: str, username: str, name: str) -> User:
    return User(
        id=uid,
        username=username,
        name=name,
        avatar_url=f"https://pbs.twimg.com/profile_images/{uid}/a_200x200.jpg",
    )


def _button_labels(view) -> list[str]:
    return [
        c["label"] for row in view.to_components() for c in row.get("components", [])
    ]


class TestTextUtils:
    def test_escape_markdown_preserves_urls(self):
        out = escape_markdown("check *this* https://example.com/foo_bar_baz end_word")
        assert "https://example.com/foo_bar_baz" in out
        assert r"\*this\*" in out
        assert r"end\_word" in out

    def test_truncate_edge_cases(self):
        assert truncate("", 10) == ""
        assert truncate("short", 10) == "short"
        assert truncate("abcdef", 4) == "abc…"


class TestDiscordRender:
    def test_plain_post_single_card(self):
        t = Tweet(
            id="1",
            text="Hello *world*",
            author=_user("1", "evilcos", "Cos(余弦)😶‍🌫️"),
            created_on="2026-12-07T00:00:00+00:00",
            url="https://x.com/evilcos/status/1",
        )
        msg = render_message(t)
        assert msg.content is None
        assert len(msg.embeds) == 1
        assert msg.embeds[0].author.name == "Cos(余弦)😶‍🌫️ (@evilcos)"
        assert msg.embeds[0].footer.text == "Post"
        assert _button_labels(msg.view) == ["View on X"]

    def test_multi_photo_grid_capped_at_four(self):
        urls = [f"https://pbs/{i}.jpg" for i in range(5)]
        t = Tweet(
            id="2",
            text="photos",
            author=_user("1", "alice", "Alice"),
            created_on="2026-12-07T00:00:00+00:00",
            url="https://x.com/alice/status/2",
            media=Media(type="photo", urls=urls, photo_count=5),
        )
        msg = render_message(t)
        assert len(msg.embeds) == 4
        assert all(e.url == t.url for e in msg.embeds)
        assert msg.embeds[0].footer.text == "Post\u2002|\u20025 Images"

    def test_retweet_dual_card_and_multi_video_buttons(self):
        t = Tweet(
            id="3",
            text="video thread",
            author=_user("1", "alice", "Alice"),
            created_on="2026-12-07T00:00:00+00:00",
            url="https://x.com/alice/status/3",
            is_retweet=True,
            retweeted_author=_user("2", "bob", "Bob"),
            retweeted_url="https://x.com/bob/status/30",
            media=Media(
                type="video",
                urls=["https://pbs/v1.jpg", "https://pbs/v2.jpg"],
                video_urls=["https://vid/1.mp4", "https://vid/2.mp4"],
                video_count=2,
            ),
        )
        msg = render_message(t)
        # Card 1 (Retweeted header) + Card 2 (orig) + sibling image embed
        assert len(msg.embeds) == 3
        assert msg.embeds[0].description == "-# Retweeted"
        assert msg.embeds[1].author.name == "Bob (@bob)"
        assert msg.embeds[1].footer.text == "Retweet\u2002|\u20022 Videos"
        assert _button_labels(msg.view) == ["View on X", "Video 1", "Video 2"]

    def test_quote_dual_card_and_mention_header(self):
        t = Tweet(
            id="4",
            text="great point",
            author=_user("1", "alice", "Alice"),
            created_on="2026-12-07T00:00:00+00:00",
            url="https://x.com/alice/status/4",
            is_quote=True,
            quoted_author=_user("2", "bob", "Bob"),
            quoted_text="original thought",
            quoted_url="https://x.com/bob/status/40",
        )
        msg = render_message(t, mention="<@&999> ")
        assert msg.content == "<@&999> **@alice** quoted"
        assert len(msg.embeds) == 2
        assert msg.embeds[0].description == "great point\n\n-# Quoted"
        assert msg.embeds[1].author.name == "Bob (@bob)"
        assert msg.embeds[1].footer.text == "Quote"
        assert _button_labels(msg.view) == ["View on X", "Quoted post"]

    def test_retweet_of_quote_three_cards(self):
        t = Tweet(
            id="5",
            text="bob comment",
            author=_user("1", "alice", "Alice"),
            created_on="2026-12-07T00:00:00+00:00",
            url="https://x.com/alice/status/5",
            is_retweet=True,
            retweeted_author=_user("2", "bob", "Bob"),
            retweeted_url="https://x.com/bob/status/50",
            quoted_author=_user("3", "carol", "Carol"),
            quoted_text="carol original",
            quoted_url="https://x.com/carol/status/500",
        )
        msg = render_message(t)
        assert len(msg.embeds) == 3
        assert msg.embeds[0].description == "-# Retweeted"
        assert msg.embeds[1].description == "bob comment\n\n-# Quoted"
        assert msg.embeds[2].author.name == "Carol (@carol)"
        assert msg.embeds[2].footer.text == "Retweet"

    def test_media_summary_pluralization(self):
        assert _format_media_summary(Media()) == ""
        assert _format_media_summary(Media(video_count=1)) == "1 Video"
        assert (
            _format_media_summary(Media(video_count=2, photo_count=3, gif_count=1))
            == "2 Videos · 3 Images · 1 GIF"
        )


class TestDiscordAccessPolicy:
    def test_default_denies_strangers_and_allows_owner(self):
        policy = AccessPolicy.from_config({})
        # Before owner_ids is populated, nobody can manage
        assert policy.can_manage(user_id=100, guild_id=1, channel_id=10) is False

        policy.owner_ids = {"42"}
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=10) is True
        assert policy.can_manage(user_id=100, guild_id=1, channel_id=10) is False

    def test_channel_guild_and_user_whitelists(self):
        policy = AccessPolicy.from_config(
            {
                "allowed_users": [99],
                "allowed_guilds": ["1"],
                "allowed_channels": ["10", "20"],
            }
        )
        policy.owner_ids = {"42"}

        # Owner or allowed user in allowed guild + channel -> allowed
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=10) is True
        assert policy.can_manage(user_id=99, guild_id=1, channel_id=20) is True

        # Wrong channel -> denied for both manage and deliver
        assert policy.can_manage(user_id=42, guild_id=1, channel_id=30) is False
        assert policy.can_deliver(guild_id=1, channel_id=30) is False

        # Wrong guild -> denied
        assert policy.can_manage(user_id=42, guild_id=2, channel_id=10) is False
        assert policy.can_deliver(guild_id=2, channel_id=10) is False

        # Wrong user in allowed channel -> manage denied, deliver allowed
        assert policy.can_manage(user_id=777, guild_id=1, channel_id=10) is False
        assert policy.can_deliver(guild_id=1, channel_id=10) is True


class TestRenderSubscriptions:
    def test_empty_list_embed(self):
        embed = render_subscriptions([], channel_label="#general")
        assert embed.title == "Tracked Accounts"
        assert "No accounts" in embed.description
        assert embed.footer.text == "#general"

    def test_populated_list_has_links_account_label_and_no_db_id(self):
        subs = [
            Subscription(
                id=42,
                source_type="notifications",
                target="blocksecteam",
                account_name="main",
                channel_name="discord-main",
                dest={"channel_id": "10", "role_id": "999", "type": "tweets"},
                filters=None,
                enabled=True,
            ),
            Subscription(
                id=99,
                source_type="notifications",
                target="evilcos",
                account_name="alt",
                channel_name="discord-main",
                dest={"channel_id": "10"},
                filters=None,
                enabled=False,
            ),
        ]
        embed = render_subscriptions(
            subs,
            channel_label="#general",
            account_labels={"main": "main (@uwin_hu)", "alt": "alt"},
        )
        assert "#42" not in embed.description
        assert "#99" not in embed.description
        assert "[@blocksecteam](https://x.com/blocksecteam)" in embed.description
        assert "Account: main (@uwin_hu)" in embed.description
        assert "Type: tweets" in embed.description
        assert "Mention: <@&999>" in embed.description
        assert "[@evilcos](https://x.com/evilcos)" in embed.description
        assert "Account: alt" in embed.description
        assert "Disabled" in embed.description
        assert embed.footer.text == "#general\u2002|\u20022 subscriptions"
