from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from twitty.db import Store
from twitty.twitter import (
    _TX_ASSET_CACHE,
    _TX_CACHE_MAX,
    AccountManager,
    TwitterClient,
    TwitterError,
    _cached_get_text,
    _extract_ondemand_hash,
    _fetch_xweb_tx_js,
    _needs_hydration,
    _parse_tweet,
    _session_path,
    apply_httpcore_proxy_patch,
    apply_tweety_patches,
)


def _raw_user(
    uid: str = "1",
    username: str = "alice",
    name: str = "Alice",
    avatar: str | None = "https://pbs.twimg.com/profile_images/1/pic_normal.jpg",
    *,
    graphql_avatar: bool = False,
):
    if graphql_avatar:
        return SimpleNamespace(id=uid, username=username, name=name, profile_image_url_https=None, _user={"avatar": {"image_url": avatar}})
    return SimpleNamespace(id=uid, username=username, name=name, profile_image_url_https=avatar)


def _raw_tweet(
    tid: str, text: str, author=None, *, urls=None, media=None, is_retweet: bool = False,
    retweeted_tweet=None, quoted_tweet=None, raw: dict | None = None, url: str | None = None,
):
    a = author or _raw_user()
    return SimpleNamespace(
        id=tid, text=text, author=a, created_on=datetime(2026, 12, 7, 1, 0, 0, tzinfo=UTC),
        url=url or f"https://twitter.com/{a.username}/status/{tid}",
        urls=urls or [], media=media or [], is_retweet=is_retweet,
        retweeted_tweet=retweeted_tweet, quoted_tweet=quoted_tweet, _raw=raw or {},
    )


class TestWrapperParsing:
    def test_url_expansion_media_strip_and_graphql_avatar(self):
        raw_t = _raw_tweet(
            "100", "Read https://t.co/abc https://t.co/pic", author=_raw_user(graphql_avatar=True),
            urls=[SimpleNamespace(url="https://t.co/abc", expanded_url="https://twitter.com/x/status/1")],
            media=[SimpleNamespace(type="photo", media_url_https="https://pbs.twimg.com/media/1.jpg", url="https://t.co/pic")],
        )
        t = _parse_tweet(raw_t)
        assert t.url == "https://x.com/alice/status/100"
        assert t.text == "Read https://x.com/x/status/1"
        assert t.author.avatar_url == "https://pbs.twimg.com/profile_images/1/pic_200x200.jpg"
        assert t.media.photo_count == 1 and t.media.urls == ["https://pbs.twimg.com/media/1.jpg"]

    def test_mixed_media_counts_and_best_video_bitrate(self):
        v1 = SimpleNamespace(
            type="video", media_url_https="https://pbs/v1.jpg", url="https://t.co/m",
            streams=[
                SimpleNamespace(content_type="application/x-mpegURL", bitrate=0, url="https://v/m3u8"),
                SimpleNamespace(content_type="video/mp4", bitrate=500, url="https://v/low.mp4"),
                SimpleNamespace(content_type="video/mp4", bitrate=2000, url="https://v/hi.mp4"),
            ],
        )
        p1 = SimpleNamespace(type="photo", media_url_https="https://pbs/p1.jpg", url="https://t.co/m")
        g1 = SimpleNamespace(
            type="animated_gif", media_url_https="https://pbs/g1.jpg", url="https://t.co/m",
            streams=[SimpleNamespace(content_type="video/mp4", bitrate=100, url="https://v/gif.mp4")],
        )
        t = _parse_tweet(_raw_tweet("101", "mix https://t.co/m", media=[p1, v1, g1]))
        assert (t.media.photo_count, t.media.video_count, t.media.gif_count) == (1, 1, 1)
        assert t.media.video_urls == ["https://v/hi.mp4", "https://v/gif.mp4"]
        assert t.media.video_url == "https://v/hi.mp4"

    def test_notification_batch_hydrates_retweet_and_quote(self):
        quoted_raw = _raw_tweet("300", "quoted body", author=_raw_user("3", "carol", "Carol"))
        orig_raw = _raw_tweet(
            "200", "full original body https://t.co/q", author=_raw_user("2", "bob", "Bob"),
            urls=[SimpleNamespace(url="https://t.co/q", expanded_url="https://x.com/carol/status/300")],
            raw={"quoted_status_id_str": "300"},
        )
        rt_wrapper = _raw_tweet("201", "RT @bob: full original...", is_retweet=True, raw={"retweeted_status_id_str": "200"})
        t = _parse_tweet(rt_wrapper, by_id={"200": orig_raw, "201": rt_wrapper, "300": quoted_raw})
        assert t.kind == "retweet"
        assert t.retweeted_author is not None and t.retweeted_author.username == "bob"
        assert t.canonical_url == "https://x.com/bob/status/200"
        assert t.text == "full original body"
        assert t.quoted_author is not None and t.quoted_author.username == "carol"
        assert t.quoted_text == "quoted body" and t.quoted_url == "https://x.com/carol/status/300"

    async def test_hydrate_long_tweet_fetches_full_note_tweet(self):
        short_body = ("a" * 260) + "…"
        full_body = "a" * 900
        tw = _parse_tweet(_raw_tweet("500", short_body))
        client = object.__new__(TwitterClient)

        async def fake_call(method: str, *args):
            assert method == "tweet_detail" and args == ("500",)
            return _raw_tweet("500", full_body)

        client.call = fake_call
        hydrated = await client.hydrate_long_tweet(tw)
        assert hydrated.text == full_body

    def test_inline_status_link_mid_body_stays_post_and_keeps_link(self):
        linked_raw = _raw_tweet(
            "600", "https://t.co/art", author=_raw_user("2", "Bitkey", "Bitkey"),
            urls=[SimpleNamespace(url="https://t.co/art", expanded_url="https://x.com/i/article/999")],
        )
        post_raw = _raw_tweet(
            "601",
            "Intro paragraph.\n\nhttps://t.co/link\n\nClosing paragraph.",
            author=_raw_user("1", "CertiKAlert", "CertiK Alert"),
            urls=[SimpleNamespace(url="https://t.co/link", expanded_url="https://x.com/Bitkey/status/600")],
            raw={"is_quote_status": True, "quoted_status_id_str": "600"},
        )
        t = _parse_tweet(post_raw, by_id={"600": linked_raw, "601": post_raw})
        assert t.kind == "tweet" and t.is_quote is False
        assert t.quoted_author is None and t.quoted_url is None and t.quoted_text is None
        assert t.text == "Intro paragraph.\n\nhttps://x.com/Bitkey/status/600\n\nClosing paragraph."

    async def test_hydrate_long_tweet_expands_bare_x_article(self):
        art_tw = _parse_tweet(
            _raw_tweet(
                "700",
                "https://t.co/art",
                urls=[SimpleNamespace(url="https://t.co/art", expanded_url="https://x.com/i/article/12345")],
            )
        )
        assert art_tw.text == "https://x.com/i/article/12345"
        client = object.__new__(TwitterClient)

        async def fake_call(method: str, *args):
            assert method == "tweet_detail" and args == ("700",)
            return _raw_tweet("700", "Full X Article body content here.")

        client.call = fake_call
        hydrated = await client.hydrate_long_tweet(art_tw)
        assert hydrated.text == "Full X Article body content here."

    async def test_hydrate_long_tweet_uses_x_weighted_length_for_cjk_tweets(self):
        # Short CJK tweet ending with ellipsis must NOT trigger unnecessary tweet_detail calls
        assert _needs_hydration("短消息结束了…") is False

        # Truncated CJK/mixed note_tweet (< 220 raw chars, but >= 220 X weighted chars) MUST hydrate
        cjk_stub = ("我们已经全权委托了安全团队来做资产追回，请把被冻结地址的私钥发送给指定邮箱并链上确认。" * 3) + "…"
        assert len(cjk_stub) < 220
        assert _needs_hydration(cjk_stub) is True

        full_cjk = cjk_stub[:-1] + "\n\nhttps://arbiscan.io/tx/0xabc"
        tw = _parse_tweet(_raw_tweet("701", cjk_stub))
        client = object.__new__(TwitterClient)

        async def fake_call(method: str, *args):
            assert method == "tweet_detail" and args == ("701",)
            return _raw_tweet("701", full_cjk)

        client.call = fake_call
        hydrated = await client.hydrate_long_tweet(tw)
        assert hydrated.text == full_cjk

    async def test_hydrate_check_edit_extracts_initial_tweet_id(self):
        edited_notif = _parse_tweet(_raw_tweet("802", "fixed typo"))
        assert edited_notif.edit_root_id == "802"
        client = object.__new__(TwitterClient)

        async def fake_call(method: str, *args):
            assert method == "tweet_detail" and args == ("802",)
            det = _raw_tweet("802", "fixed typo")
            det.edit_control = SimpleNamespace(tweet_ids=["800", "801", "802"])
            return det

        client.call = fake_call
        hydrated = await client.hydrate_long_tweet(edited_notif, check_edit=True)
        assert hydrated.root_id == "800" and hydrated.edit_root_id == "800"

        # Already-known root_id skips redundant tweet_detail call
        called = False

        async def fail_if_called(method: str, *args):
            nonlocal called
            called = True
            raise AssertionError("should not call tweet_detail when root_id is already populated")

        client.call = fail_if_called
        await client.hydrate_long_tweet(hydrated, check_edit=True)
        assert called is False

    async def test_retweet_hydration_never_inherits_retweeted_root_id_and_extracts_ext_edit_control(self):
        # 1. Long retweet of @bob's tweet (200) must keep retweet's own edit_root_id (201), never "200"
        bob_orig = _raw_tweet("200", ("a" * 260) + "…", author=_raw_user("2", "bob", "Bob"))
        alice_rt = _raw_tweet(
            "201", "RT @bob: ...", author=_raw_user("1", "alice", "Alice"),
            is_retweet=True, retweeted_tweet=bob_orig,
        )
        alice_rt.edit_control = SimpleNamespace(tweet_ids=["200"])  # simulates tweety nested-dict leakage
        rt_tw = _parse_tweet(alice_rt)
        assert rt_tw.is_retweet is True and rt_tw.root_id is None and rt_tw.edit_root_id == "201"

        client = object.__new__(TwitterClient)

        async def fake_detail(method: str, *args):
            assert method == "tweet_detail" and args == ("200",)
            det = _raw_tweet("200", "a" * 500, author=_raw_user("2", "bob", "Bob"))
            det.edit_control = SimpleNamespace(tweet_ids=["200"])
            return det

        client.call = fake_detail
        hydrated_rt = await client.hydrate_long_tweet(rt_tw, check_edit=True)
        assert len(hydrated_rt.text) == 500
        assert hydrated_rt.root_id is None and hydrated_rt.edit_root_id == "201"

        # 2. v1.1 ext.editControl camelCase works when tid is in editTweetIds, and rejects foreign IDs
        ext_ok = _raw_tweet(
            "905", "edited", raw={"ext": {"editControl": {"r": {"ok": {"initial": {"editTweetIds": ["900", "905"]}}}}}}
        )
        assert _parse_tweet(ext_ok).edit_root_id == "900"
        ext_foreign = _raw_tweet(
            "999", "quoted", raw={"ext": {"editControl": {"r": {"ok": {"initial": {"editTweetIds": ["900", "905"]}}}}}}
        )
        assert _parse_tweet(ext_foreign).root_id is None


class TestCompatOndemandExtraction:
    def test_legacy_and_two_map_webpack_formats(self):
        assert _extract_ondemand_hash("""{"ondemand.s":"abcdef1234"}""") == "abcdef1234"
        assert _extract_ondemand_hash("""{59924:"ondemand.s",60000:"other"} ... {59924:"7e9aa9558cbc4b4b"}""") == "7e9aa9558cbc4b4b"
        assert _extract_ondemand_hash("<html>no chunk map</html>") is None

    async def test_xweb_vite_tx_chunk_resolution(self):
        files = {
            "https://abs.twimg.com/x-web/x-web/entry-client-ABC.js": 'import{if as du}from"./assets/MOD1.js";getClientTransactionId:(e,t)=>du(e,t,sv)',
            "https://abs.twimg.com/x-web/x-web/assets/MOD1.js": 'function ec(){return import(`./TX99.js`)} headers.set(`x-client-transaction-id`,r)',
            "https://abs.twimg.com/x-web/x-web/assets/TX99.js": "mock-tx-js-payload",
        }

        class _FakeSession:
            async def get(self, url: str, timeout: float = 15.0):
                return SimpleNamespace(text=files[url], raise_for_status=lambda: None)

        html = '<script src="https://abs.twimg.com/x-web/x-web/entry-client-ABC.js"></script>'
        assert await _fetch_xweb_tx_js(_FakeSession(), html) == "mock-tx-js-payload"

    async def test_init_local_api_lock_prevents_concurrent_cookie_wipe(self):
        apply_tweety_patches()
        from tweety import http as _http

        guest_calls = 0

        class _FakeReq:
            def __init__(self):
                self._transaction = object()
                self._guest_token = None
                self.cookies = {"auth_token": "secret", "ct0": "csrf"}

            async def remove_cookies(self):
                saved = dict(self.cookies)
                self.cookies = {}
                await asyncio.sleep(0.01)
                return saved

            async def _get_guest_token(self):
                nonlocal guest_calls
                guest_calls += 1
                await asyncio.sleep(0.02)
                return "guest123"

        req = _FakeReq()
        await asyncio.gather(_http.Request._init_local_api(req), _http.Request._init_local_api(req))
        assert guest_calls == 1
        assert req._guest_token == "guest123"
        assert req.cookies == {"auth_token": "secret", "ct0": "csrf"}

    async def test_tx_asset_cache_is_bounded_and_session_path_blocks_traversal(self, tmp_path: Path):
        _TX_ASSET_CACHE.clear()

        class _FakeSession:
            async def get(self, url: str, timeout: float = 15.0):
                return SimpleNamespace(text=f"js:{url}", raise_for_status=lambda: None)

        for i in range(_TX_CACHE_MAX + 5):
            await _cached_get_text(_FakeSession(), f"https://abs.twimg.com/chunk-{i}.js")
        assert len(_TX_ASSET_CACHE) <= _TX_CACHE_MAX

        with pytest.raises(ValueError, match="invalid account name"):
            _session_path(tmp_path, "../../etc/passwd")

    async def test_connect_session_replace_restores_backup_on_failure(self, tmp_path: Path, monkeypatch):
        store = Store(tmp_path / "t.db")
        store.open()
        try:
            mgr = AccountManager(store, tmp_path)
            mgr.sessions_dir.mkdir(parents=True, exist_ok=True)
            existing_file = mgr.sessions_dir / "main.tw_session"
            existing_file.write_bytes(b"good-session-bytes")
            sentinel = object()
            mgr._clients["main"] = sentinel  # type: ignore[assignment]

            async def fail_connect(self):
                raise TwitterError("bad token")

            monkeypatch.setattr(TwitterClient, "connect", fail_connect)
            with pytest.raises(TwitterError, match="bad token"):
                await mgr.connect_session("main", "bad", replace=True)

            assert mgr._clients["main"] is sentinel
            assert existing_file.read_bytes() == b"good-session-bytes"
        finally:
            store.close()

    async def test_httpcore_proxy_patch_closes_failed_tunnel_and_reset_session_recycles_client(self):
        import httpcore
        import httpx
        from httpcore._async.http_proxy import AsyncTunnelHTTPConnection

        apply_httpcore_proxy_patch()

        closed = False

        class _FakeStream:
            async def start_tls(self, **kwargs):
                raise httpcore.ConnectError("tls handshake failed")

        class _FakeInnerConn:
            async def handle_async_request(self, request):
                return SimpleNamespace(status=200, extensions={"network_stream": _FakeStream()})

            async def aclose(self):
                nonlocal closed
                closed = True

            def is_closed(self) -> bool:
                return closed

        tunnel = AsyncTunnelHTTPConnection(
            proxy_origin=httpcore.Origin(b"http", b"127.0.0.1", 17897),
            remote_origin=httpcore.Origin(b"https", b"api.telegram.org", 443),
        )
        tunnel._connection = _FakeInnerConn()  # type: ignore[assignment]
        req = httpcore.Request(b"GET", "https://api.telegram.org/bot/getMe")
        with pytest.raises(httpcore.ConnectError):
            await tunnel.handle_async_request(req)
        assert closed is True and tunnel.is_closed() is True

        # reset_session replaces tweety's httpx.AsyncClient while preserving headers/cookies and closing old pool
        old_client = httpx.AsyncClient(headers={"x-test": "1"}, cookies={"auth_token": "tok"}, timeout=12.0)
        fake_req = SimpleNamespace(_transaction=object(), _session=old_client)
        tw_client = object.__new__(TwitterClient)
        tw_client._app = SimpleNamespace(request=fake_req)
        await tw_client.reset_session()
        assert fake_req._transaction is None
        assert fake_req._session is not old_client
        assert old_client.is_closed is True
        assert fake_req._session.headers.get("x-test") == "1"
        assert fake_req._session.cookies.get("auth_token") == "tok"
        await fake_req._session.aclose()
