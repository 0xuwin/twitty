from __future__ import annotations

from twitty.core.dedup import Deduplicator
from twitty.core.tweety.models import Tweet, User


def make_tweet(tid: str, when: str, username: str = "alice") -> Tweet:
    return Tweet(
        id=tid,
        text="hello",
        author=User(id="1", username=username, name=username),
        created_on=when,
        url=f"https://x.com/{username}/status/{tid}",
    )


T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-01-01T01:00:00+00:00"
T2 = "2026-01-01T02:00:00+00:00"


class TestDedup:
    def test_fresh_tweets_sorted_chronologically(self):
        d = Deduplicator()
        out = d.filter_new(
            [make_tweet("2", T2), make_tweet("1", T0), make_tweet("3", T1)],
            watermark=None,
        )
        assert [t.id for t in out] == ["1", "3", "2"]

    def test_mixed_fractional_and_tz_timestamps_sorted(self):
        d = Deduplicator()
        t_early = make_tweet("1", "2026-01-01T00:00:00+00:00")
        t_mid = make_tweet("2", "2026-01-01T00:00:00.500000+00:00")
        t_tz = make_tweet("3", "2026-01-01T08:00:01+08:00")
        out = d.filter_new([t_tz, t_mid, t_early], watermark=None)
        assert [t.id for t in out] == ["1", "2", "3"]

    def test_watermark_filters_old_and_equal(self):
        d = Deduplicator()
        out = d.filter_new(
            [make_tweet("1", T0), make_tweet("2", T1), make_tweet("3", T2)],
            watermark=T1,
        )
        assert [t.id for t in out] == ["3"]

    def test_seen_ids_not_reemitted(self):
        d = Deduplicator()
        assert len(d.filter_new([make_tweet("1", T1)], watermark=None)) == 1
        assert d.filter_new([make_tweet("1", T1)], watermark=None) == []

    def test_seen_window_evicts_oldest_id(self):
        d = Deduplicator(seen_window=2)
        d.filter_new([make_tweet("1", T0), make_tweet("2", T1)], watermark=None)
        d.filter_new([make_tweet("3", T2)], watermark=None)
        # "2" is still within the 2-item window, while "1" has been evicted
        assert d.filter_new([make_tweet("2", T1)], watermark=None) == []
        out = d.filter_new([make_tweet("1", T0)], watermark=None)
        assert [t.id for t in out] == ["1"]
