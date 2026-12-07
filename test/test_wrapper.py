from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from twitty.core.tweety.compat import _extract_ondemand_hash
from twitty.core.tweety.wrapper import _parse_tweet


def _raw_user(
    uid: str = "1",
    username: str = "alice",
    name: str = "Alice",
    avatar: str | None = "https://pbs.twimg.com/profile_images/1/pic_normal.jpg",
    *,
    graphql_avatar: bool = False,
):
    if graphql_avatar:
        return SimpleNamespace(
            id=uid,
            username=username,
            name=name,
            profile_image_url_https=None,
            _user={"avatar": {"image_url": avatar}},
        )
    return SimpleNamespace(
        id=uid,
        username=username,
        name=name,
        profile_image_url_https=avatar,
    )


def _raw_tweet(
    tid: str,
    text: str,
    author=None,
    *,
    urls=None,
    media=None,
    is_retweet: bool = False,
    retweeted_tweet=None,
    quoted_tweet=None,
    raw: dict | None = None,
    url: str | None = None,
):
    a = author or _raw_user()
    return SimpleNamespace(
        id=tid,
        text=text,
        author=a,
        created_on=datetime(2026, 12, 7, 1, 0, 0, tzinfo=UTC),
        url=url or f"https://twitter.com/{a.username}/status/{tid}",
        urls=urls or [],
        media=media or [],
        is_retweet=is_retweet,
        retweeted_tweet=retweeted_tweet,
        quoted_tweet=quoted_tweet,
        _raw=raw or {},
    )


class TestWrapperParsing:
    def test_url_expansion_media_strip_and_graphql_avatar(self):
        author = _raw_user(graphql_avatar=True)
        raw_t = _raw_tweet(
            "100",
            "Read https://t.co/abc https://t.co/pic",
            author=author,
            urls=[
                SimpleNamespace(
                    url="https://t.co/abc",
                    expanded_url="https://twitter.com/x/status/1",
                )
            ],
            media=[
                SimpleNamespace(
                    type="photo",
                    media_url_https="https://pbs.twimg.com/media/1.jpg",
                    url="https://t.co/pic",
                )
            ],
        )
        t = _parse_tweet(raw_t)
        assert t.url == "https://x.com/alice/status/100"
        assert t.text == "Read https://x.com/x/status/1"
        assert t.author.avatar_url == "https://pbs.twimg.com/profile_images/1/pic_200x200.jpg"
        assert t.media.photo_count == 1
        assert t.media.urls == ["https://pbs.twimg.com/media/1.jpg"]

    def test_mixed_media_counts_and_best_video_bitrate(self):
        v1 = SimpleNamespace(
            type="video",
            media_url_https="https://pbs/v1.jpg",
            url="https://t.co/m",
            streams=[
                SimpleNamespace(content_type="application/x-mpegURL", bitrate=0, url="https://v/m3u8"),
                SimpleNamespace(content_type="video/mp4", bitrate=500, url="https://v/low.mp4"),
                SimpleNamespace(content_type="video/mp4", bitrate=2000, url="https://v/hi.mp4"),
            ],
        )
        p1 = SimpleNamespace(type="photo", media_url_https="https://pbs/p1.jpg", url="https://t.co/m")
        g1 = SimpleNamespace(
            type="animated_gif",
            media_url_https="https://pbs/g1.jpg",
            url="https://t.co/m",
            streams=[SimpleNamespace(content_type="video/mp4", bitrate=100, url="https://v/gif.mp4")],
        )
        t = _parse_tweet(_raw_tweet("101", "mix https://t.co/m", media=[p1, v1, g1]))
        assert t.media.photo_count == 1
        assert t.media.video_count == 1
        assert t.media.gif_count == 1
        assert t.media.video_urls == ["https://v/hi.mp4", "https://v/gif.mp4"]
        assert t.media.video_url == "https://v/hi.mp4"

    def test_notification_batch_hydrates_retweet_and_quote(self):
        orig_author = _raw_user("2", "bob", "Bob")
        quoted_author = _raw_user("3", "carol", "Carol")
        quoted_raw = _raw_tweet("300", "quoted body", author=quoted_author)
        orig_raw = _raw_tweet(
            "200",
            "full original body https://t.co/q",
            author=orig_author,
            urls=[
                SimpleNamespace(
                    url="https://t.co/q",
                    expanded_url="https://x.com/carol/status/300",
                )
            ],
            raw={"quoted_status_id_str": "300"},
        )
        rt_wrapper = _raw_tweet(
            "201",
            "RT @bob: full original...",
            is_retweet=True,
            raw={"retweeted_status_id_str": "200"},
        )
        by_id = {"200": orig_raw, "201": rt_wrapper, "300": quoted_raw}

        t = _parse_tweet(rt_wrapper, by_id=by_id)
        assert t.kind == "retweet"
        assert t.retweeted_author is not None and t.retweeted_author.username == "bob"
        assert t.canonical_url == "https://x.com/bob/status/200"
        assert t.text == "full original body"
        assert t.quoted_author is not None and t.quoted_author.username == "carol"
        assert t.quoted_text == "quoted body"
        assert t.quoted_url == "https://x.com/carol/status/300"


class TestCompatOndemandExtraction:
    def test_legacy_and_two_map_webpack_formats(self):
        assert _extract_ondemand_hash("""{"ondemand.s":"abcdef1234"}""") == "abcdef1234"
        html = """{59924:"ondemand.s",60000:"other"} ... {59924:"7e9aa9558cbc4b4b"}"""
        assert _extract_ondemand_hash(html) == "7e9aa9558cbc4b4b"
        assert _extract_ondemand_hash("<html>no chunk map</html>") is None
