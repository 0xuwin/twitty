"""Async facade over tweety-ns translating exceptions and types into internal models."""

from __future__ import annotations

import re
from datetime import UTC

from tweety import TwitterAsync
from tweety.exceptions import TwitterError as _TweetyError

from .models import Media, Tweet, User

_TWITTER_HOST_RE = re.compile(r"^https?://twitter\.com/")


class TwitterError(Exception):
    """Unified error for all Twitter/X failures."""


def _to_utc_iso(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _extract_avatar(u) -> str | None:
    avatar = getattr(u, "profile_image_url_https", None) or getattr(
        u, "profile_image_url", None
    )
    if not avatar:
        for attr in ("_user", "_raw"):
            obj = getattr(u, attr, None)
            if isinstance(obj, dict):
                av = obj.get("avatar")
                if isinstance(av, dict) and av.get("image_url"):
                    avatar = av["image_url"]
                    break
                if obj.get("profile_image_url_https"):
                    avatar = obj["profile_image_url_https"]
                    break
    if isinstance(avatar, str) and avatar:
        return avatar.replace("_normal.", "_200x200.")
    return None


def _parse_user(u) -> User:
    return User(
        id=str(u.id),
        username=u.username,
        name=u.name,
        avatar_url=_extract_avatar(u),
    )


def _normalize_x_url(url: str) -> str:
    return _TWITTER_HOST_RE.sub("https://x.com/", url)


def _best_video_url(media_item) -> str | None:
    streams = list(getattr(media_item, "streams", None) or [])
    mp4_streams = [
        s
        for s in streams
        if getattr(s, "content_type", "") == "video/mp4" and getattr(s, "url", None)
    ]
    if mp4_streams:
        best = max(mp4_streams, key=lambda s: int(getattr(s, "bitrate", 0) or 0))
        return best.url
    return getattr(media_item, "expanded_url", None)


def _parse_media(t) -> tuple[Media, list[str]]:
    media = Media()
    short_urls: list[str] = []
    try:
        raw_media = list(getattr(t, "media", None) or [])
    except Exception:
        raw_media = []
    if raw_media:
        first_video_type: str | None = None
        for m in raw_media:
            mtype = getattr(m, "type", "photo") or "photo"
            if mtype in ("video", "animated_gif"):
                if mtype == "video":
                    media.video_count += 1
                else:
                    media.gif_count += 1
                first_video_type = first_video_type or mtype
                vurl = _best_video_url(m)
                if vurl:
                    media.video_urls.append(vurl)
            else:
                media.photo_count += 1

        media.type = first_video_type or getattr(raw_media[0], "type", "photo")
        media.urls = [
            m.media_url_https for m in raw_media if getattr(m, "media_url_https", None)
        ]
        short_urls = [m.url for m in raw_media if getattr(m, "url", None)]
    return media, short_urls


def _clean_text(
    t, text: str, strip_short_urls: list[str], quoted_url: str | None = None
) -> str:
    if not text:
        return ""
    try:
        raw_urls = list(getattr(t, "urls", None) or [])
    except Exception:
        raw_urls = []
    for u in raw_urls:
        short = getattr(u, "url", None)
        expanded = getattr(u, "expanded_url", None)
        if not short:
            continue
        if quoted_url and expanded and _normalize_x_url(expanded) == quoted_url:
            text = text.replace(short, "")
        elif expanded:
            text = text.replace(short, _normalize_x_url(expanded))
    for short in strip_short_urls:
        text = text.replace(short, "")
    return text.strip()


def _raw_field(t, key: str):
    raw = getattr(t, "_raw", None)
    return raw.get(key) if isinstance(raw, dict) else None


def _parse_tweet(t, *, by_id: dict[str, object] | None = None) -> Tweet:
    retweet_obj = getattr(t, "retweeted_tweet", None)
    if retweet_obj is None and by_id:
        rt_id = _raw_field(t, "retweeted_status_id_str")
        if rt_id:
            retweet_obj = by_id.get(str(rt_id))

    is_retweet = bool(
        getattr(t, "is_retweet", False)
        or retweet_obj is not None
        or _raw_field(t, "retweeted_status_id_str")
    )
    retweeted_author = retweeted_url = None
    if retweet_obj is not None:
        try:
            retweeted_author = _parse_user(retweet_obj.author)
            raw_rt_url = (
                getattr(retweet_obj, "url", None)
                or f"https://x.com/{retweeted_author.username}/status/{retweet_obj.id}"
            )
            retweeted_url = _normalize_x_url(raw_rt_url)
        except Exception:
            retweeted_author = retweeted_url = None

    # Pull full text, URLs, and media from the referenced original tweet when
    # hydrating retweets from notification globalObjects batches.
    content_source = retweet_obj if retweet_obj is not None else t
    media, media_short_urls = _parse_media(content_source)

    quote = getattr(t, "quoted_tweet", None) or getattr(t, "quote", None)
    if quote is None and retweet_obj is not None:
        quote = getattr(retweet_obj, "quoted_tweet", None) or getattr(
            retweet_obj, "quote", None
        )
    if quote is None and by_id:
        q_id = _raw_field(content_source, "quoted_status_id_str") or _raw_field(
            t, "quoted_status_id_str"
        )
        if q_id:
            quote = by_id.get(str(q_id))

    quoted = quoted_text = quoted_url = None
    quoted_media = Media()
    if quote is not None:
        try:
            quoted = _parse_user(quote.author)
            quoted_media, q_short_urls = _parse_media(quote)
            raw_q_url = (
                getattr(quote, "url", None)
                or f"https://x.com/{quoted.username}/status/{quote.id}"
            )
            quoted_url = _normalize_x_url(raw_q_url)
            raw_q_text = (
                getattr(quote, "text", None) or getattr(quote, "rawContent", "") or ""
            )
            quoted_text = _clean_text(quote, raw_q_text, q_short_urls)
        except Exception:
            quoted = quoted_text = quoted_url = None
            quoted_media = Media()

    raw_text = (
        getattr(content_source, "text", None)
        or getattr(content_source, "rawContent", "")
        or ""
    )
    text = _clean_text(content_source, raw_text, media_short_urls, quoted_url=quoted_url)

    author = _parse_user(t.author)
    raw_url = getattr(t, "url", None) or f"https://x.com/{author.username}/status/{t.id}"
    url = _normalize_x_url(raw_url)

    return Tweet(
        id=str(t.id),
        text=text,
        author=author,
        created_on=_to_utc_iso(t.created_on),
        url=url,
        is_retweet=is_retweet,
        is_quote=bool(quote) and not is_retweet,
        retweeted_author=retweeted_author,
        retweeted_url=retweeted_url,
        quoted_text=quoted_text,
        quoted_author=quoted,
        quoted_url=quoted_url,
        quoted_media=quoted_media,
        media=media,
    )


class TweetyWrapper:
    """Thin async wrapper bound to one tweety TwitterAsync session."""

    def __init__(self, app: TwitterAsync):
        self.app = app

    async def _call(self, method: str, *args):
        try:
            return await getattr(self.app, method)(*args)
        except _TweetyError as e:
            raise TwitterError(
                f"{method}({', '.join(map(str, args))}) failed: {e}"
            ) from e

    async def get_user(self, username: str) -> User:
        user = await self._call("get_user_info", username.strip().lstrip("@"))
        return _parse_user(user)

    async def get_tweet_notifications(self) -> list[Tweet]:
        try:
            raw = await self.app.get_tweet_notifications()
        except KeyError as e:
            raise TwitterError(f"transient KeyError from twitter api: {e}") from e
        except _TweetyError as e:
            raise TwitterError(f"get_tweet_notifications failed: {e}") from e
        raw_list = list(raw or [])
        by_id = {str(t.id): t for t in raw_list if getattr(t, "id", None) is not None}
        tweets: list[Tweet] = []
        for t in raw_list:
            try:
                tweets.append(_parse_tweet(t, by_id=by_id))
            except Exception:
                continue
        return tweets

    async def follow(self, user: User) -> None:
        await self._call("follow_user", user.id)

    async def enable_notifications(self, user: User) -> bool:
        return bool(await self._call("enable_user_notification", user.id))

    async def disable_notifications(self, user: User) -> bool:
        return bool(await self._call("disable_user_notification", user.id))
