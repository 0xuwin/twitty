"""Render internal Tweet models into native Discord Embed cards + link buttons.

Layout:
- Original post: single Embed with native 20px circular author avatar, clickable
  full display name + handle, up to 4-image 2x2 photo grid (or video thumbnail),
  media-count footer + localized timestamp, and persistent link buttons.
- Retweet / Quote: dual-card nesting — primary colored Embed for the tracked
  account followed by a secondary slate Embed for the referenced post (so both
  authors get native circular avatars and full clickable names).
- Video / GIF: single clean card showing the thumbnail, media count in the
  footer, and a direct `Watch video` link button.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import discord

from ...core.subscription import Subscription
from ...core.tweety.models import Media, Tweet, User
from ...utils.text import escape_markdown, truncate

_COLORS = {"tweet": 0x1D9BF0, "retweet": 0x00BA7C, "quote": 0x7C5CFF}
_NESTED_COLOR = 0x4E5058
_VERBS = {"tweet": "posted", "retweet": "retweeted", "quote": "quoted"}
_KIND_LABELS = {"tweet": "Post", "retweet": "Retweet", "quote": "Quote"}
_MAX_GRID_IMAGES = 4


@dataclass(slots=True)
class RenderedMessage:
    content: str | None = None
    embeds: list[discord.Embed] = field(default_factory=list)
    view: discord.ui.View | None = None


def _format_header_notice(
    tweet: Tweet,
    *,
    mention: str = "",
    msg_template: str | None = None,
) -> str | None:
    if not mention and not msg_template:
        return None
    verb = _VERBS.get(tweet.kind, "posted")
    template = msg_template or "{mention}**@{username}** {verb}"
    return template.format(
        mention=mention,
        author=f"@{tweet.author.username}",
        username=tweet.author.username,
        action=tweet.kind,
        verb=verb,
        url=tweet.canonical_url,
    ).strip()


def _format_media_summary(media: Media) -> str:
    """Format media counts like `2 Videos · 3 Images · 1 GIF`."""
    parts: list[str] = []
    videos = media.video_count
    photos = media.photo_count
    gifs = media.gif_count

    if not (videos or photos or gifs) and media.urls:
        if media.type == "video":
            videos = len(media.urls)
        elif media.type == "animated_gif":
            gifs = len(media.urls)
        else:
            photos = len(media.urls)

    if videos:
        parts.append(f"{videos} {'Video' if videos == 1 else 'Videos'}")
    if photos:
        parts.append(f"{photos} {'Image' if photos == 1 else 'Images'}")
    if gifs:
        parts.append(f"{gifs} {'GIF' if gifs == 1 else 'GIFs'}")
    return " · ".join(parts)


def _merge_media_counts(*medias: Media) -> Media:
    return Media(
        photo_count=sum(m.photo_count for m in medias),
        video_count=sum(m.video_count for m in medias),
        gif_count=sum(m.gif_count for m in medias),
        urls=[u for m in medias for u in m.urls],
        type=next((m.type for m in medias if m.type), None),
    )


def _set_embed_author(embed: discord.Embed, user: User) -> None:
    embed.set_author(
        name=f"{user.name} (@{user.username})",
        url=f"https://x.com/{user.username}",
        icon_url=user.avatar_url,
    )


def _attach_media(
    embeds: list[discord.Embed],
    card: discord.Embed,
    media: Media,
    *,
    grid_url: str,
    color: int,
) -> None:
    """Attach thumbnail/photos to `card`, adding sibling embeds for 2x2 grids."""
    images = media.urls[:_MAX_GRID_IMAGES]
    if not images:
        return
    card.set_image(url=images[0])
    if len(images) > 1:
        card.url = grid_url
        for extra_url in images[1:]:
            sibling = discord.Embed(url=grid_url, color=color)
            sibling.set_image(url=extra_url)
            embeds.append(sibling)


def _collect_video_links(tweet: Tweet) -> list[str]:
    links: list[str] = []
    for media in (tweet.media, tweet.quoted_media):
        if media.video_urls:
            links.extend(media.video_urls)
        elif media.video_url and media.type in ("video", "animated_gif"):
            links.append(media.video_url)
    return links[:_MAX_GRID_IMAGES]


def _build_link_view(tweet: Tweet) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="View on X",
            style=discord.ButtonStyle.link,
            url=tweet.canonical_url,
        )
    )
    video_links = _collect_video_links(tweet)
    if len(video_links) == 1:
        view.add_item(
            discord.ui.Button(
                label="Watch video",
                style=discord.ButtonStyle.link,
                url=video_links[0],
            )
        )
    elif len(video_links) > 1:
        for idx, vurl in enumerate(video_links, start=1):
            view.add_item(
                discord.ui.Button(
                    label=f"Video {idx}",
                    style=discord.ButtonStyle.link,
                    url=vurl,
                )
            )
    if tweet.quoted_url:
        view.add_item(
            discord.ui.Button(
                label="Quoted post",
                style=discord.ButtonStyle.link,
                url=tweet.quoted_url,
            )
        )
    return view


def _append_subtext(embed: discord.Embed, label: str) -> None:
    """Append muted small grey subtext (`-# ...`) as the last line of an embed."""
    sub = f"-# {label}"
    embed.description = f"{embed.description}\n\n{sub}" if embed.description else sub


def render_embeds(tweet: Tweet) -> list[discord.Embed]:
    """Build native Discord embeds (single card for posts, dual-card for RT/Quote)."""
    color = _COLORS.get(tweet.kind, 0x1D9BF0)
    embeds: list[discord.Embed] = []
    counted_medias: list[Media] = []

    if tweet.is_retweet and tweet.retweeted_author is not None:
        # Card 1: compact header card for the tracked account with muted Retweeted label
        header_card = discord.Embed(description="-# Retweeted", color=color)
        _set_embed_author(header_card, tweet.author)
        embeds.append(header_card)

        # Card 2: nested card for the retweeted original post
        rt_desc = truncate(escape_markdown(tweet.text), 4000) if tweet.text else None
        rt_card = discord.Embed(description=rt_desc, color=_NESTED_COLOR)
        _set_embed_author(rt_card, tweet.retweeted_author)
        embeds.append(rt_card)
        _attach_media(
            embeds,
            rt_card,
            tweet.media,
            grid_url=tweet.canonical_url,
            color=_NESTED_COLOR,
        )
        if tweet.media.has_any:
            counted_medias.append(tweet.media)
        parent_card = rt_card
        footer_card = rt_card
    else:
        # Card 1: tracked account's original post or quote commentary
        main_desc = truncate(escape_markdown(tweet.text), 4000) if tweet.text else None
        main_card = discord.Embed(description=main_desc, color=color)
        _set_embed_author(main_card, tweet.author)
        embeds.append(main_card)
        _attach_media(
            embeds,
            main_card,
            tweet.media,
            grid_url=tweet.url,
            color=color,
        )
        if tweet.media.has_any:
            counted_medias.append(tweet.media)
        parent_card = main_card
        footer_card = main_card

    # Nested Quote card (works for both Quote and Retweet-of-Quote)
    if tweet.quoted_author and (tweet.quoted_text or tweet.quoted_url):
        _append_subtext(parent_card, "Quoted")
        q_desc = (
            truncate(escape_markdown(tweet.quoted_text), 4096)
            if tweet.quoted_text
            else None
        )
        q_card = discord.Embed(description=q_desc, color=_NESTED_COLOR)
        _set_embed_author(q_card, tweet.quoted_author)
        embeds.append(q_card)
        _attach_media(
            embeds,
            q_card,
            tweet.quoted_media,
            grid_url=tweet.quoted_url or f"{tweet.canonical_url}#quote",
            color=_NESTED_COLOR,
        )
        if tweet.quoted_media.has_any:
            counted_medias.append(tweet.quoted_media)
        footer_card = q_card

    # Footer metadata + native localized timestamp on the bottom card
    meta_parts: list[str] = [_KIND_LABELS.get(tweet.kind, "Post")]
    if counted_medias:
        summary = _format_media_summary(_merge_media_counts(*counted_medias))
        if summary:
            meta_parts.append(summary)
    footer_card.set_footer(text="\u2002|\u2002".join(meta_parts))
    footer_card.timestamp = discord.utils.parse_time(tweet.created_on)

    return embeds


def render_message(
    tweet: Tweet,
    *,
    mention: str = "",
    msg_template: str | None = None,
) -> RenderedMessage:
    """Build a full Discord payload (optional notice, embeds, and link buttons)."""
    return RenderedMessage(
        content=_format_header_notice(
            tweet, mention=mention, msg_template=msg_template
        ),
        embeds=render_embeds(tweet),
        view=_build_link_view(tweet),
    )


def render_subscriptions(
    subs: list[Subscription],
    *,
    channel_label: str | None = None,
    account_labels: dict[str, str] | None = None,
) -> discord.Embed:
    """Render a channel's subscriptions as a clean Discord Embed."""
    labels = account_labels or {}
    if not subs:
        embed = discord.Embed(
            title="Tracked Accounts",
            description="No accounts are tracked in this channel yet.",
            color=_NESTED_COLOR,
        )
        if channel_label:
            embed.set_footer(text=channel_label)
        return embed

    blocks: list[str] = []
    for s in subs:
        handle_link = f"**[@{s.target}](https://x.com/{s.target})**"
        acct = labels.get(s.account_name, s.account_name)
        meta: list[str] = [f"Account: {acct}"]
        post_type = str(s.dest.get("type") or "all")
        meta.append(f"Type: {post_type}")
        if s.dest.get("role_id"):
            meta.append(f"Mention: <@&{s.dest['role_id']}>")
        if not s.enabled:
            meta.append("Disabled")
        blocks.append(f"{handle_link}\n-# " + " · ".join(meta))

    embed = discord.Embed(
        title="Tracked Accounts",
        description=truncate("\n\n".join(blocks), 4096),
        color=_COLORS["tweet"],
    )
    count_label = f"{len(subs)} {'subscription' if len(subs) == 1 else 'subscriptions'}"
    footer = f"{channel_label}\u2002|\u2002{count_label}" if channel_label else count_label
    embed.set_footer(text=footer)
    return embed
