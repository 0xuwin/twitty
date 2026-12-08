from __future__ import annotations

from twitty.engine import Deduplicator, format_watermark
from twitty.twitter import Tweet, User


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
        out = d.filter_new([make_tweet("2", T2), make_tweet("1", T0), make_tweet("3", T1)], watermark=None)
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
        out = d.filter_new([make_tweet("1", T0), make_tweet("2", T1), make_tweet("3", T2)], watermark=T1)
        assert [t.id for t in out] == ["3"]

    def test_seen_ids_not_reemitted(self):
        d = Deduplicator()
        assert len(d.filter_new([make_tweet("1", T1)], watermark=None)) == 1
        assert d.filter_new([make_tweet("1", T1)], watermark=None) == []

    def test_seen_window_evicts_oldest_id(self):
        d = Deduplicator(seen_window=2)
        d.filter_new([make_tweet("1", T0), make_tweet("2", T1)], watermark=None)
        d.filter_new([make_tweet("3", T2)], watermark=None)
        assert d.filter_new([make_tweet("2", T1)], watermark=None) == []
        assert [t.id for t in d.filter_new([make_tweet("1", T0)], watermark=None)] == ["1"]

    def test_composite_cursor_preserves_same_second_thread_replies(self):
        d = Deduplicator()
        first = make_tweet("100", T1)
        second = make_tweet("101", T1)
        third = make_tweet("102", T1)
        assert [t.id for t in d.filter_new([first], watermark=None)] == ["100"]
        wm = format_watermark(first)
        # Same-second replies with higher snowflake IDs must NOT be dropped
        out = d.filter_new([third, first, second], watermark=wm)
        assert [t.id for t in out] == ["101", "102"]

    def test_warm_start_from_persisted_seen_ids_blocks_restart_replay(self):
        d = Deduplicator(initial_seen=["100", "101"])
        out = d.filter_new([make_tweet("100", T1), make_tweet("101", T1), make_tweet("102", T1)], watermark=None)
        assert [t.id for t in out] == ["102"]

    def test_per_account_scope_isolation_and_deferred_commit(self):
        d = Deduplicator()
        tw = make_tweet("500", T1)
        # Non-committing filter_new does not poison seen state if DB persistence fails before mark_seen
        assert [t.id for t in d.filter_new([tw, tw], watermark=None, scope="acct1", commit=False)] == ["500"]
        assert [t.id for t in d.filter_new([tw], watermark=None, scope="acct1", commit=False)] == ["500"]

        d.mark_seen(["500"], scope="acct1")
        assert d.filter_new([tw], watermark=None, scope="acct1", commit=False) == []
        # A second account tracking the same target must still receive the tweet
        assert [t.id for t in d.filter_new([tw], watermark=None, scope="acct2", commit=False)] == ["500"]
