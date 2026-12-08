"""Render Tweet models and subscriptions into clean Telegram HTML payloads."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ...db import Subscription
from ...twitter import Tweet, User
from ..common import collect_video_links, format_media_summary

_KIND_LABELS = {"tweet": "Post", "retweet": "Retweet", "quote": "Quote"}
_MAX_TEXT = 4096
_MAX_CAPTION = 1024
_MAX_ALBUM = 4
_SEP = " · "
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(slots=True)
class TelegramPayload:
    text: str
    photos: list[str] = field(default_factory=list)
    buttons: list[list[dict[str, str]]] = field(default_factory=list)
    # Delivery mode:
    # - "text":    sendMessage only (no photos)
    # - "photo":   single sendPhoto with show_caption_above_media + buttons (<= 1024 visible chars)
    # - "preview": single sendMessage with link_preview_options large bottom photo + buttons (> 1024 chars, 1 photo)
    # - "album":   sendMessage (full text + buttons) followed by sendMediaGroup (2-4 photos)
    mode: str = "text"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _visible_len(markup: str) -> int:
    """Telegram counts caption/message length after stripping HTML tags and unescaping entities."""
    return len(html.unescape(_TAG_RE.sub("", markup)))


def _truncate(text: str, limit: int) -> str:
    return text if not text or len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def _author_html(user: User) -> str:
    return f'<b>{_esc(user.name)}</b> <a href="https://x.com/{_esc(user.username)}">@{_esc(user.username)}</a>'


def _format_time(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso)
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC).strftime("%b %d, %H:%M UTC")
    except ValueError:
        return iso


def _action_links(tweet: Tweet) -> list[tuple[str, str]]:
    links: list[tuple[str, str]] = [("View on X", tweet.canonical_url)]
    vlinks = collect_video_links(tweet, limit=_MAX_ALBUM)
    if len(vlinks) == 1:
        links.append(("Watch video", vlinks[0]))
    else:
        links.extend((f"Video {i}", u) for i, u in enumerate(vlinks, 1))
    if tweet.quoted_url:
        links.append(("Quoted post", tweet.quoted_url))
    return links


def _compose_html(tweet: Tweet, *, body_limit: int, quote_limit: int) -> str:
    """Compose Discord-aligned visual hierarchy with expandable nested blocks and italic metadata:

    - Original post: Author -> body
    - Retweet:       Author + `Retweeted` -> `<blockquote expandable>` (original author + body)
    - Quote:         Author -> body -> `Quoted` -> `<blockquote expandable>` (quoted author + body)
    - RT of Quote:   Author + `Retweeted` -> `<blockquote expandable>` -> `Quoted` -> `<blockquote expandable>`
    """
    parts: list[str] = []
    body = _esc(_truncate(tweet.text, body_limit)) if tweet.text else ""

    if tweet.is_retweet and tweet.retweeted_author is not None:
        parts.append(f"{_author_html(tweet.author)}\n<i>Retweeted</i>")
        inner = [_author_html(tweet.retweeted_author)]
        if body:
            inner.append(body)
        parts.append("<blockquote expandable>" + "\n".join(inner) + "</blockquote>")
    else:
        hdr = _author_html(tweet.author)
        parts.append(f"{hdr}\n\n{body}" if body else hdr)

    if tweet.quoted_author and (tweet.quoted_text or tweet.quoted_url):
        parts.append("<i>Quoted</i>")
        q_lines = [_author_html(tweet.quoted_author)]
        if tweet.quoted_text:
            q_lines.append(_esc(_truncate(tweet.quoted_text, quote_limit)))
        parts.append("<blockquote expandable>" + "\n".join(q_lines) + "</blockquote>")

    meta = [_KIND_LABELS.get(tweet.kind, "Post")]
    if summary := format_media_summary(tweet.media, tweet.quoted_media):
        meta.append(summary)
    meta.append(_format_time(tweet.created_on))
    parts.append(f"<i>{_SEP.join(meta)}</i>")

    out = parts[0]
    for nxt in parts[1:]:
        sep = "\n" if out.endswith("</blockquote>") or nxt.startswith("<blockquote") else "\n\n"
        out += sep + nxt
    return out


def render_telegram_message(tweet: Tweet) -> TelegramPayload:
    primary = tweet.media if tweet.media.has_any else tweet.quoted_media
    photos = list(primary.urls[:_MAX_ALBUM])
    buttons = [[{"text": lbl, "url": u} for lbl, u in _action_links(tweet)]]

    body_lim, quote_lim = 3600, 1400
    text = _compose_html(tweet, body_limit=body_lim, quote_limit=quote_lim)
    while _visible_len(text) > _MAX_TEXT and (body_lim > 200 or quote_lim > 100):
        body_lim, quote_lim = max(200, int(body_lim * 0.75)), max(100, int(quote_lim * 0.75))
        text = _compose_html(tweet, body_limit=body_lim, quote_limit=quote_lim)

    if not photos:
        mode = "text"
    elif len(photos) == 1:
        mode = "photo" if _visible_len(text) <= _MAX_CAPTION else "preview"
    else:
        mode = "album"

    return TelegramPayload(text=text, photos=photos, buttons=buttons, mode=mode)


def render_telegram_subscriptions(
    subs: list[Subscription], *, scope_label: str, account_labels: dict[str, str] | None = None, group_by_chat: bool = False
) -> str:
    labels = account_labels or {}
    if not subs:
        return f"<b>Tracked Accounts</b> ({_esc(scope_label)})\n\nNo accounts are tracked yet."

    def _entry(s: Subscription) -> str:
        meta = [f"Account: {_esc(labels.get(s.account_name, s.account_name))}", f"Type: {_esc(str(s.dest.get('type') or 'all'))}"]
        if not s.enabled:
            meta.append("Disabled")
        return f'<a href="https://x.com/{_esc(s.target)}"><b>@{_esc(s.target)}</b></a>\n<i>{" · ".join(meta)}</i>'

    if group_by_chat:
        grouped: dict[tuple[str, str], list[Subscription]] = {}
        for s in subs:
            grouped.setdefault((str(s.dest.get("channel_id", "")), str(s.dest.get("thread_id", ""))), []).append(s)
        body = "\n\n".join(
            f"<b>Chat</b> <code>{_esc(cid)}</code>" + (f" (topic <code>{_esc(tid)}</code>)" if tid else "") + "\n" + "\n".join(_entry(s) for s in items)
            for (cid, tid), items in grouped.items()
        )
    else:
        body = "\n\n".join(_entry(s) for s in subs)

    cnt = f"{len(subs)} {'subscription' if len(subs) == 1 else 'subscriptions'}"
    return f"<b>Tracked Accounts</b> ({_esc(scope_label)})\n\n{body}\n\n<i>{cnt}</i>"
