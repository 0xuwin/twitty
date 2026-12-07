"""Render Tweet models and subscriptions into native Discord Embeds + link buttons."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import discord

from ...db import Subscription
from ...twitter import Media, Tweet, User

_COLORS = {"tweet": 0x1D9BF0, "retweet": 0x00BA7C, "quote": 0x7C5CFF}
_NESTED_COLOR = 0x4E5058
_VERBS = {"tweet": "posted", "retweet": "retweeted", "quote": "quoted"}
_KIND_LABELS = {"tweet": "Post", "retweet": "Retweet", "quote": "Quote"}
_URL_RE, _MD_RE = re.compile(r"https?://\S+"), re.compile(r"([\\*_~`|])")


def escape_markdown(text: str) -> str:
    parts, urls = _URL_RE.split(text), _URL_RE.findall(text)
    out = [_MD_RE.sub(r"\\\1", parts[0])]
    for u, tail in zip(urls, parts[1:], strict=True):
        out.extend((u, _MD_RE.sub(r"\\\1", tail)))
    return "".join(out)


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    return text if not text or len(text) <= limit else text[: max(0, limit - len(suffix))] + suffix


@dataclass(slots=True)
class RenderedMessage:
    content: str | None = None
    embeds: list[discord.Embed] = field(default_factory=list)
    view: discord.ui.View | None = None


def _format_media_summary(media: Media) -> str:
    v, p, g = media.video_count, media.photo_count, media.gif_count
    if not (v or p or g) and media.urls:
        if media.type == "video":
            v = len(media.urls)
        elif media.type == "animated_gif":
            g = len(media.urls)
        else:
            p = len(media.urls)
    return " · ".join(
        f"{n} {s if n == 1 else pl}"
        for n, s, pl in ((v, "Video", "Videos"), (p, "Image", "Images"), (g, "GIF", "GIFs"))
        if n
    )


def _make_card(user: User, desc: str | None, color: int) -> discord.Embed:
    e = discord.Embed(description=desc, color=color)
    e.set_author(name=f"{user.name} (@{user.username})", url=f"https://x.com/{user.username}", icon_url=user.avatar_url)
    return e


def _attach_media(embeds: list[discord.Embed], card: discord.Embed, media: Media, grid_url: str, color: int) -> None:
    imgs = media.urls[:4]
    if not imgs:
        return
    card.set_image(url=imgs[0])
    if len(imgs) > 1:
        card.url = grid_url
        for u in imgs[1:]:
            sib = discord.Embed(url=grid_url, color=color)
            sib.set_image(url=u)
            embeds.append(sib)


def _build_link_view(tweet: Tweet) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    links: list[tuple[str, str]] = [("View on X", tweet.canonical_url)]
    vlinks = [
        u
        for m in (tweet.media, tweet.quoted_media)
        for u in (m.video_urls or ([m.video_url] if m.video_url and m.type in ("video", "animated_gif") else []))
    ][:4]
    if len(vlinks) == 1:
        links.append(("Watch video", vlinks[0]))
    else:
        links.extend((f"Video {i}", u) for i, u in enumerate(vlinks, 1))
    if tweet.quoted_url:
        links.append(("Quoted post", tweet.quoted_url))
    for label, url in links:
        view.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url))
    return view


def render_embeds(tweet: Tweet) -> list[discord.Embed]:
    color = _COLORS.get(tweet.kind, 0x1D9BF0)
    embeds, medias = [], []
    body = truncate(escape_markdown(tweet.text), 4000) if tweet.text else None

    if tweet.is_retweet and tweet.retweeted_author is not None:
        embeds.append(_make_card(tweet.author, "-# Retweeted", color))
        card = _make_card(tweet.retweeted_author, body, _NESTED_COLOR)
        embeds.append(card)
        _attach_media(embeds, card, tweet.media, tweet.canonical_url, _NESTED_COLOR)
    else:
        card = _make_card(tweet.author, body, color)
        embeds.append(card)
        _attach_media(embeds, card, tweet.media, tweet.url, color)

    if tweet.media.has_any:
        medias.append(tweet.media)
    footer_card = card

    if tweet.quoted_author and (tweet.quoted_text or tweet.quoted_url):
        card.description = f"{card.description}\n\n-# Quoted" if card.description else "-# Quoted"
        q_desc = truncate(escape_markdown(tweet.quoted_text), 4096) if tweet.quoted_text else None
        q_card = _make_card(tweet.quoted_author, q_desc, _NESTED_COLOR)
        embeds.append(q_card)
        _attach_media(embeds, q_card, tweet.quoted_media, tweet.quoted_url or f"{tweet.canonical_url}#quote", _NESTED_COLOR)
        if tweet.quoted_media.has_any:
            medias.append(tweet.quoted_media)
        footer_card = q_card

    meta = [_KIND_LABELS.get(tweet.kind, "Post")]
    if medias:
        merged = Media(
            type=next((m.type for m in medias if m.type), None),
            urls=[u for m in medias for u in m.urls],
            photo_count=sum(m.photo_count for m in medias),
            video_count=sum(m.video_count for m in medias),
            gif_count=sum(m.gif_count for m in medias),
        )
        if summary := _format_media_summary(merged):
            meta.append(summary)
    footer_card.set_footer(text="\u2002|\u2002".join(meta))
    footer_card.timestamp = discord.utils.parse_time(tweet.created_on)
    return embeds


def render_message(tweet: Tweet, *, mention: str = "", msg_template: str | None = None) -> RenderedMessage:
    content = None
    if mention or msg_template:
        tpl = msg_template or "{mention}**@{username}** {verb}"
        content = tpl.format(
            mention=mention, author=f"@{tweet.author.username}", username=tweet.author.username,
            action=tweet.kind, verb=_VERBS.get(tweet.kind, "posted"), url=tweet.canonical_url,
        ).strip()
    return RenderedMessage(content=content, embeds=render_embeds(tweet), view=_build_link_view(tweet))


def render_subscriptions(
    subs: list[Subscription], *, channel_label: str | None = None, account_labels: dict[str, str] | None = None
) -> discord.Embed:
    labels = account_labels or {}
    if not subs:
        e = discord.Embed(title="Tracked Accounts", description="No accounts are tracked in this channel yet.", color=_NESTED_COLOR)
        if channel_label:
            e.set_footer(text=channel_label)
        return e
    blocks = []
    for s in subs:
        meta = [f"Account: {labels.get(s.account_name, s.account_name)}", f"Type: {s.dest.get('type') or 'all'}"]
        if rid := s.dest.get("role_id"):
            meta.append(f"Mention: <@&{rid}>")
        if not s.enabled:
            meta.append("Disabled")
        blocks.append(f"**[@{s.target}](https://x.com/{s.target})**\n-# " + " · ".join(meta))
    e = discord.Embed(title="Tracked Accounts", description=truncate("\n\n".join(blocks), 4096), color=_COLORS["tweet"])
    cnt = f"{len(subs)} {'subscription' if len(subs) == 1 else 'subscriptions'}"
    e.set_footer(text=f"{channel_label}\u2002|\u2002{cnt}" if channel_label else cnt)
    return e
