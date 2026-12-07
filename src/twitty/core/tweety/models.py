"""Internal tweet/user/media models decoupled from tweety types."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class User:
    id: str
    username: str
    name: str
    avatar_url: str | None = None


@dataclass(slots=True)
class Media:
    type: str | None = None  # photo | video | animated_gif
    urls: list[str] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)  # best MP4 URL per video/GIF item
    photo_count: int = 0
    video_count: int = 0
    gif_count: int = 0

    @property
    def video_url(self) -> str | None:
        return self.video_urls[0] if self.video_urls else None

    @property
    def has_any(self) -> bool:
        return bool(self.photo_count or self.video_count or self.gif_count or self.urls)


@dataclass(slots=True)
class Tweet:
    id: str
    text: str
    author: User
    created_on: str  # ISO-8601 UTC string
    url: str
    is_retweet: bool = False
    is_quote: bool = False
    retweeted_author: User | None = None
    retweeted_url: str | None = None
    quoted_text: str | None = None
    quoted_author: User | None = None
    quoted_url: str | None = None
    quoted_media: Media = field(default_factory=Media)
    media: Media = field(default_factory=Media)

    @property
    def kind(self) -> str:
        if self.is_retweet:
            return "retweet"
        if self.is_quote:
            return "quote"
        return "tweet"

    @property
    def canonical_url(self) -> str:
        """Direct link to the primary post (original tweet for retweets)."""
        return self.retweeted_url or self.url
