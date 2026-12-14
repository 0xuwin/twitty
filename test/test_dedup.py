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

    async def test_notifications_feed_edit_window_gating_and_same_batch_collapse(self, tmp_path):
        import asyncio

        from twitty.db import Store
        from twitty.engine import Core, EventBus, NewTweets, NotificationsFeed
        from twitty.twitter import AccountManager

        store = Store(tmp_path / "p.db")
        store.open()
        try:
            # Seeded watermark (no |tweet_id) must NOT trigger check_edit on the very first tweet
            store.sub_add(target="alice", account_name="main", channel_name="tg", dest={"channel_id": "1"})
            store.set_watermark("alice", "main", "2026-12-14T05:00:00+00:00")  # seeded (no |id)

            hydrated_checks: list[tuple[str, bool]] = []
            emitted: list[NewTweets] = []
            done = asyncio.Event()

            t1 = make_tweet("100", "2026-12-14T05:01:00+00:00")
            t2 = make_tweet("101", "2026-12-14T05:01:20+00:00")  # edit of 100 in same batch

            class _FakeClient:
                async def get_tweet_notifications(self):
                    return [t1, t2]

                async def hydrate_long_tweet(self, tw: Tweet, *, check_edit: bool = False) -> Tweet:
                    hydrated_checks.append((tw.id, check_edit))
                    if tw.id == "101" and check_edit:
                        tw.root_id = "100"
                    return tw

            accounts = AccountManager(store, tmp_path)
            accounts._clients["main"] = _FakeClient()  # type: ignore[assignment]
            bus = EventBus()

            async def _on_ev(ev: NewTweets):
                emitted.append(ev)
                done.set()

            bus.subscribe(NewTweets, _on_ev)
            core = Core(store, accounts, bus)
            feed = NotificationsFeed(core, poll_interval=60.0)
            feed.start_account("main")
            try:
                await asyncio.wait_for(done.wait(), timeout=2.0)
            finally:
                await feed.stop()

            # t1 had seeded watermark -> check_edit=False; t2 within edit window of t1 -> check_edit=True
            assert hydrated_checks == [("100", False), ("101", True)]
            # Collapsed to only the latest revision (101 with edit_root_id=100), while BOTH IDs saved in seen_tweet
            assert len(emitted) == 1 and [t.id for t in emitted[0].tweets] == ["101"]
            assert emitted[0].tweets[0].edit_root_id == "100"
            seen = set(store.load_seen_ids())
            assert {"main:100", "main:101"}.issubset(seen)
        finally:
            store.close()
