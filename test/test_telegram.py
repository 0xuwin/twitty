from __future__ import annotations

import asyncio
from pathlib import Path

from twitty.channels.telegram.render import (
    TelegramPayload,
    render_telegram_message,
    render_telegram_subscriptions,
)
from twitty.channels.telegram.service import (
    TelegramAccessPolicy,
    TelegramAPIError,
    TelegramSubservice,
    _fmt_exc,
    parse_tg_command,
    redact_telegram_secret,
)
from twitty.cli import _load_channel_config, _parse_cookie_string
from twitty.db import Store, Subscription
from twitty.engine import Core, EventBus, NewTweets
from twitty.twitter import AccountManager, Media, Tweet, User


def _user(uid: str, username: str, name: str) -> User:
    return User(id=uid, username=username, name=name)


class TestTelegramRender:
    def test_plain_post_escapes_html_and_adds_link_button(self):
        t = Tweet("1", "a < b & c > d", _user("1", "alice", "Alice <Dev>"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/1")
        p = render_telegram_message(t)
        assert p.mode == "text" and not p.photos
        assert "<b>Alice &lt;Dev&gt;</b>" in p.text
        assert "a &lt; b &amp; c &gt; d" in p.text
        assert "<i>Post · Dec 08, 00:00 UTC</i>" in p.text
        assert p.buttons == [[{"text": "View on X", "url": "https://x.com/alice/status/1"}]]

    def test_retweet_of_quote_uses_consistent_expandable_blocks_and_italic_dot_meta(self):
        t = Tweet(
            "2", "orig text", _user("1", "alice", "Alice"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/2",
            is_retweet=True, retweeted_author=_user("2", "bob", "Bob"), retweeted_url="https://x.com/bob/status/20",
            quoted_author=_user("3", "carol", "Carol"), quoted_text="quoted detail", quoted_url="https://x.com/carol/status/30",
        )
        p = render_telegram_message(t)
        assert "<b>Alice</b>" in p.text and "<i>Retweeted</i>" in p.text
        assert "<i>Quoted</i>" in p.text
        assert p.text.count("<blockquote expandable>") == 2
        assert "<b>Bob</b>" in p.text and "orig text" in p.text
        assert "<b>Carol</b>" in p.text and "quoted detail" in p.text
        assert "<i>Retweet · Dec 08, 00:00 UTC</i>" in p.text
        assert "<code>" not in p.text
        assert [b["text"] for b in p.buttons[0]] == ["View on X", "Quoted post"]

    def test_single_photo_preview_mode_and_multi_photo_album_always_have_buttons(self):
        short_photo = Tweet(
            "3a", "short caption", _user("1", "alice", "Alice"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/3a",
            media=Media(type="photo", urls=["https://pbs/1.jpg"], photo_count=1),
        )
        ps = render_telegram_message(short_photo)
        assert ps.mode == "photo" and ps.photos == ["https://pbs/1.jpg"]
        assert ps.buttons[0][0]["text"] == "View on X"

        long_body = "x" * 1500
        t1 = Tweet(
            "3", long_body, _user("1", "alice", "Alice"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/3",
            media=Media(type="photo", urls=["https://pbs/1.jpg"], photo_count=1),
        )
        p1 = render_telegram_message(t1)
        assert p1.mode == "preview" and p1.photos == ["https://pbs/1.jpg"] and long_body in p1.text
        assert p1.buttons[0][0]["text"] == "View on X"

        t4 = Tweet(
            "4", "album post", _user("1", "alice", "Alice"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/4",
            media=Media(type="photo", urls=[f"https://pbs/{i}.jpg" for i in range(6)], photo_count=6),
            quoted_url="https://x.com/bob/status/9",
        )
        p4 = render_telegram_message(t4)
        assert p4.mode == "album" and len(p4.photos) == 4
        assert [b["text"] for b in p4.buttons[0]] == ["View on X", "Quoted post"]

    def test_video_buttons_and_subscription_grouping(self):
        tv = Tweet(
            "5", "vid", _user("1", "alice", "Alice"), "2026-12-08T00:00:00+00:00", "https://x.com/alice/status/5",
            media=Media(type="video", urls=["https://pbs/v.jpg"], video_urls=["https://v/hi.mp4"], video_count=1),
        )
        pv = render_telegram_message(tv)
        assert pv.photos == ["https://pbs/v.jpg"]
        assert [b["text"] for b in pv.buttons[0]] == ["View on X", "Watch video"]

        assert "No accounts" in render_telegram_subscriptions([], scope_label="chat 1")
        subs = [
            Subscription(1, "notifications", "evilcos", "main", "tg", {"channel_id": "-1001", "thread_id": "42", "type": "tweets"}, None, True),
            Subscription(2, "notifications", "blocksecteam", "main", "tg", {"channel_id": "-1002"}, None, False),
        ]
        html_out = render_telegram_subscriptions(
            subs, scope_label="all chats", account_labels={"main": "main (@uwin_hu)"}, group_by_chat=True
        )
        assert "-1001" in html_out and "topic <code>42</code>" in html_out
        assert "@evilcos" in html_out and "Account: main (@uwin_hu)" in html_out
        assert "Disabled" in html_out and "2 subscriptions" in html_out


class TestTelegramPolicyAndParser:
    def test_command_parser_handles_bot_suffix_and_kv(self):
        assert parse_tg_command("hello") is None
        assert parse_tg_command("/add@my_twitty_bot @evilcos chat=-100123 topic=42 type=tweets account=main") == (
            "add",
            ["@evilcos"],
            {"chat": "-100123", "topic": "42", "type": "tweets", "account": "main"},
        )

    def test_access_policy_defaults_and_dm_only(self):
        p = TelegramAccessPolicy.from_config({})
        assert p.can_run_command(user_id=1, source_chat_type="private") is False
        assert p.can_deliver(-1001) is True

        p2 = TelegramAccessPolicy.from_config(
            {"allowed_users": [42], "allowed_chats": ["-1001", "@alerts_ch"], "dm_only_commands": True}
        )
        assert p2.can_run_command(user_id=42, source_chat_type="private") is True
        assert p2.can_run_command(user_id=42, source_chat_type="supergroup") is False
        assert p2.can_run_command(user_id=99, source_chat_type="private") is False
        assert p2.can_deliver(-1001) is True
        assert p2.can_deliver(-1009, username="alerts_ch") is True
        assert p2.can_deliver(-1009) is False
        assert TelegramAccessPolicy.from_config({"dm_only_commands": "false"}).dm_only_commands is False


class _FakeTwitterClient:
    username = "uwin_hu"

    async def connect(self) -> None:
        pass

    async def get_user(self, username: str) -> User:
        return User(id="999", username=username.strip().lstrip("@").lower(), name=username)

    async def call(self, method: str, *args):
        return True


class TestTelegramServiceWorkflows:
    async def test_dm_remote_channel_management_and_forwarded_id(self, tmp_path: Path):
        store = Store(tmp_path / "t.db")
        store.open()
        try:
            accounts = AccountManager(store, tmp_path)
            accounts._clients["main"] = _FakeTwitterClient()
            core = Core(store, accounts, EventBus())
            svc = TelegramSubservice("tg", core, {"token": "tok", "allowed_users": [42], "dm_only_commands": True})
            svc._bot_id = 777

            replies: list[tuple[str, str]] = []
            member_status = {"status": "administrator", "can_post_messages": True}

            async def fake_api(method: str, payload=None, *, timeout: float = 15.0):
                payload = payload or {}
                if method == "sendMessage":
                    replies.append((str(payload["chat_id"]), payload["text"]))
                    return {"message_id": 1}
                if method == "getChat":
                    return {"id": -100999, "type": "channel", "title": "Alerts", "username": "my_alerts"}
                if method == "getChatMember":
                    return dict(member_status)
                return {}

            svc._api = fake_api

            # 1. Forwarding a broadcast channel message to DM returns chat ID + status
            await svc._handle_message(
                {
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42},
                    "forward_origin": {"type": "channel", "chat": {"id": -100999, "title": "Alerts"}},
                }
            )
            assert "-100999" in replies[-1][1] and "Ready" in replies[-1][1]

            # 2. Unauthorized user in a group is silently ignored (zero group noise)
            prev_len = len(replies)
            await svc._handle_message(
                {"chat": {"id": -100555, "type": "supergroup"}, "from": {"id": 888}, "text": "/add @evilcos"}
            )
            assert len(replies) == prev_len

            # 3. Remote /add to broadcast channel succeeds when bot is admin with post permission
            await svc._handle_message(
                {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "/add @evilcos chat=@my_alerts type=tweets"}
            )
            subs = store.sub_list(channel_name="tg")
            assert len(subs) == 1
            assert subs[0].dest == {"channel_id": "-100999", "chat_username": "my_alerts", "type": "tweets"}
            assert "Tracking" in replies[-1][1]

            # 3b. Delivery still succeeds when allowed_chats whitelists @my_alerts (not numeric ID)
            orig_policy = svc._policy
            svc._policy = TelegramAccessPolicy.from_config({"allowed_users": [42], "allowed_chats": ["@my_alerts"]})
            svc._client = object()
            await svc._on_new_tweets(
                NewTweets(
                    target="evilcos",
                    account_name="main",
                    tweets=[Tweet("88", "alert", _user("1", "evilcos", "Cos"), "2026-12-08T00:00:00+00:00", "https://x.com/evilcos/status/88")],
                )
            )
            assert any(cid == "-100999" and "alert" in txt for cid, txt in replies)
            assert core.stats.channel_delivered["tg"] == 1
            svc._policy = orig_policy

            # 4. Missing Post Messages permission blocks remote channel /add
            member_status = {"status": "administrator", "can_post_messages": False}
            await svc._handle_message(
                {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "/add @bob chat=@my_alerts"}
            )
            assert "Post Messages" in replies[-1][1]
            assert len(store.sub_list(channel_name="tg")) == 1

            # 5. Topic-scoped /remove only removes the targeted forum topic
            store.sub_add(target="bob", account_name="main", channel_name="tg", dest={"channel_id": "-100555", "thread_id": "10"})
            store.sub_add(target="bob", account_name="main", channel_name="tg", dest={"channel_id": "-100555", "thread_id": "20"})
            member_status = {"status": "member"}
            async def fake_api_group(method: str, payload=None, *, timeout: float = 15.0):
                if method == "getChat":
                    return {"id": -100555, "type": "supergroup"}
                return await fake_api(method, payload, timeout=timeout)
            svc._api = fake_api_group

            await svc._handle_message(
                {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "/remove @bob chat=-100555 topic=10"}
            )
            remaining_bob = [s for s in store.sub_list(channel_name="tg") if s.target == "bob"]
            assert len(remaining_bob) == 1 and remaining_bob[0].dest["thread_id"] == "20"

            # 6. /id in a group under dm_only_commands quietly DMs admin (never posts in group)
            await svc._handle_message(
                {"chat": {"id": -400123, "type": "group", "title": "My Group"}, "from": {"id": 42}, "text": "/id"}
            )
            assert replies[-1][0] == "42" and "-400123" in replies[-1][1]

            # 7. Adding bot to a group auto-DMs admin the chat ID via my_chat_member
            await svc._handle_membership(
                {
                    "from": {"id": 42},
                    "chat": {"id": -400999, "type": "group", "title": "New Group"},
                    "new_chat_member": {"status": "member"},
                }
            )
            assert replies[-1][0] == "42" and "-400999" in replies[-1][1] and "New Group" in replies[-1][1]

            # 8. Invalid non-numeric topic is rejected before saving
            await svc._handle_message(
                {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "/add @bob chat=-100555 topic=abc"}
            )
            assert "Invalid topic ID" in replies[-1][1]
        finally:
            store.close()

    async def test_concurrent_delivery_and_media_text_fallback(self, tmp_path: Path):
        store = Store(tmp_path / "t.db")
        store.open()
        try:
            store.sub_add(target="alice", account_name="main", channel_name="tg", dest={"channel_id": "-1001"})
            store.sub_add(target="alice", account_name="main", channel_name="tg", dest={"channel_id": "-1002"})
            core = Core(store, AccountManager(store, tmp_path), EventBus())
            svc = TelegramSubservice("tg", core, {"token": "tok"})
            svc._client = object()  # non-None sentinel

            delivered: list[tuple[str, str, str]] = []

            async def fake_api(method: str, payload=None, *, timeout: float = 15.0):
                cid = str(payload["chat_id"])
                if method == "sendPhoto":
                    raise TelegramAPIError("sendPhoto", "Bad Request: failed to get HTTP URL content", status_code=400)
                await asyncio.sleep(0.06 if cid == "-1001" else 0.005)
                delivered.append((cid, method, payload["text"]))
                return {"message_id": 1}

            svc._api = fake_api
            tweets = [
                Tweet("1", "first", _user("1", "alice", "Alice"), "2026-12-08T00:00:01+00:00", "https://x.com/alice/status/1", media=Media(type="photo", urls=["https://pbs/bad.jpg"], photo_count=1)),
                Tweet("2", "second", _user("1", "alice", "Alice"), "2026-12-08T00:00:02+00:00", "https://x.com/alice/status/2"),
            ]
            await svc._on_new_tweets(NewTweets(target="alice", account_name="main", tweets=tweets))

            # Fast chat -1002 finishes both tweets in order before slow chat -1001, and photo 400 fell back to sendMessage
            assert delivered[0][0] == "-1002" and delivered[1][0] == "-1002"
            assert delivered[0][1] == "sendMessage" and "first" in delivered[0][2]
            assert "second" in delivered[1][2]
            assert [m for c, _, m in delivered if c == "-1001" and "first" in m]
            assert [m for c, _, m in delivered if c == "-1001" and "second" in m]
        finally:
            store.close()

    async def test_album_retry_does_not_duplicate_text_and_secret_redaction_and_cli_helpers(self, tmp_path: Path):
        assert redact_telegram_secret("error for https://api.telegram.org/bot12345:SECRET_KEY/getUpdates") == (
            "error for https://api.telegram.org/bot<REDACTED>/getUpdates"
        )
        assert _parse_cookie_string(" auth_token = abc ; ct0 = def ") == {"auth_token": "abc", "ct0": "def"}
        cfg_file = tmp_path / "tg.json"
        cfg_file.write_text('{"token": "t"}', encoding="utf-8")
        assert _load_channel_config(None, cfg_file) == {"token": "t"}

        store = Store(tmp_path / "a.db")
        store.open()
        try:
            core = Core(store, AccountManager(store, tmp_path), EventBus())
            svc = TelegramSubservice("tg", core, {"token": "tok"})
            svc._client = object()

            calls: list[str] = []
            album_attempts = 0

            async def fake_api(method: str, payload=None, *, timeout: float = 15.0):
                nonlocal album_attempts
                calls.append(method)
                if method == "sendMediaGroup":
                    album_attempts += 1
                    if album_attempts == 1:
                        raise TelegramAPIError("sendMediaGroup", "Too Many Requests", status_code=429, retry_after=0.01)
                return {"message_id": 1}

            svc._api = fake_api
            payload = TelegramPayload(
                text="full text", photos=["https://pbs/1.jpg", "https://pbs/2.jpg"],
                buttons=[[{"text": "View on X", "url": "https://x.com/a/status/1"}]], mode="album",
            )
            ok = await svc._send_payload("-1001", None, "1", payload)
            assert ok is True
            # sendMessage was NOT duplicated when sendMediaGroup retried after 429
            assert calls == ["sendMessage", "sendMediaGroup", "sendMediaGroup"]
        finally:
            store.close()

    async def test_startup_getme_retry_and_poll_pool_timeout_recycles_client(self, tmp_path: Path, monkeypatch):
        import httpx

        assert _fmt_exc(httpx.PoolTimeout("")) == "PoolTimeout"
        assert _fmt_exc(httpx.ReadTimeout("")) == "ReadTimeout"
        assert _fmt_exc(RuntimeError("https://api.telegram.org/bot123:SECRET/getMe")) == (
            "RuntimeError: https://api.telegram.org/bot<REDACTED>/getMe"
        )

        store = Store(tmp_path / "r.db")
        store.open()
        try:
            core = Core(store, AccountManager(store, tmp_path), EventBus())
            svc = TelegramSubservice("tg", core, {"token": "123:SECRET"})

            resets = 0
            orig_reset = svc._reset_client

            async def track_reset(expected=None):
                nonlocal resets
                resets += 1
                await orig_reset(expected=expected)

            svc._reset_client = track_reset  # type: ignore[method-assign]

            async def fast_sleep(_delay: float) -> None:
                return None

            monkeypatch.setattr(asyncio, "sleep", fast_sleep)

            getme_calls = 0
            poll_calls = 0
            poll_recovered = asyncio.Event()

            async def fake_api(method: str, payload=None, *, timeout: float = 15.0):
                nonlocal getme_calls, poll_calls
                if method == "getMe":
                    getme_calls += 1
                    if getme_calls == 1:
                        raise httpx.ReadTimeout("")
                    return {"id": 1, "username": "twitty_bot"}
                if method == "setMyCommands":
                    return True
                if method == "getUpdates":
                    poll_calls += 1
                    if poll_calls == 1:
                        raise httpx.PoolTimeout("")
                    if poll_calls == 2:
                        return []
                    poll_recovered.set()
                    await svc._stop_event.wait()
                    return []
                return {}

            svc._api = fake_api  # type: ignore[method-assign]
            from twitty.runtime import Registry

            reg = Registry()
            reg.register(svc)
            await reg.start("tg")
            # Calling wait_ready immediately after start (before start() executes) must not orphan _ready Event
            assert await reg.wait_ready("tg", timeout=2.0) is True
            await asyncio.wait_for(poll_recovered.wait(), timeout=2.0)
            await reg.stop_all()

            assert getme_calls == 2
            assert poll_calls >= 2
            assert resets >= 2  # 1 on startup ReadTimeout + 1 on poll PoolTimeout
            snap = core.stats.snapshot()
            assert snap["channels"]["tg"]["error_streak"] == 0
            assert snap["channels"]["tg"]["last_ok"] is not None
        finally:
            store.close()

    async def test_edited_tweet_updates_telegram_text_and_photo_in_place_with_fallback(self, tmp_path: Path):
        store = Store(tmp_path / "edit.db")
        store.open()
        try:
            core = Core(store, AccountManager(store, tmp_path), EventBus())
            svc = TelegramSubservice("tg", core, {"token": "tok"})
            svc._client = object()

            calls: list[tuple[str, dict]] = []
            next_mid = 100
            edit_err: TelegramAPIError | None = None
            fail_photo_400 = False
            edit_429_once = False

            async def fake_api(method: str, payload=None, *, timeout: float = 15.0):
                nonlocal next_mid, edit_429_once
                calls.append((method, dict(payload or {})))
                if method == "sendPhoto" and fail_photo_400:
                    raise TelegramAPIError(method, "Bad Request: failed to get HTTP URL content", status_code=400)
                if method == "editMessageText" and edit_429_once:
                    edit_429_once = False
                    raise TelegramAPIError(method, "Too Many Requests", status_code=429, retry_after=0.01)
                if method == "editMessageText" and edit_err is not None:
                    raise edit_err
                if method in ("sendMessage", "sendPhoto"):
                    next_mid += 1
                    return {"message_id": next_mid}
                return {"message_id": int((payload or {}).get("message_id", 0))}

            svc._api = fake_api  # type: ignore[method-assign]

            # 1. Text -> edit in place with transient 429 retry (never duplicates sendMessage)
            edit_429_once = True
            assert await svc._send_payload("-1001", None, "10", TelegramPayload(text="v1", mode="text"), root_tweet_id="10") is True
            assert await svc._send_payload("-1001", None, "11", TelegramPayload(text="v2", mode="text"), root_tweet_id="10") is True
            assert [m for m, _ in calls] == ["sendMessage", "editMessageText", "editMessageText"]
            assert calls[-1][1]["message_id"] == 101 and calls[-1][1]["text"] == "v2"

            # 2. "message is not modified" 400 succeeds cleanly without sending a duplicate
            edit_err = TelegramAPIError("editMessageText", "Bad Request: message is not modified", status_code=400)
            calls.clear()
            assert await svc._send_payload("-1001", None, "11b", TelegramPayload(text="v2", mode="text"), root_tweet_id="10") is True
            assert [m for m, _ in calls] == ["editMessageText"]

            # 3. Deleted original message (400) falls back to fresh sendMessage and updates mapping
            edit_err = TelegramAPIError("editMessageText", "Bad Request: message to edit not found", status_code=400)
            calls.clear()
            assert await svc._send_payload("-1001", None, "12", TelegramPayload(text="v3", mode="text"), root_tweet_id="10") is True
            assert [m for m, _ in calls] == ["editMessageText", "sendMessage"]
            assert store.delivery_get("tg", "-1001", "10") == ("102", "text")

            # 4. text -> album does NOT drop album photos (sends fresh album)
            edit_err = None
            calls.clear()
            alb = TelegramPayload(text="now album", photos=["https://pbs/1.jpg", "https://pbs/2.jpg"], mode="album")
            assert await svc._send_payload("-1001", None, "13", alb, root_tweet_id="10") is True
            assert [m for m, _ in calls] == ["sendMessage", "sendMediaGroup"]
            assert store.delivery_get("tg", "-1001", "10") == ("103", "album")

            # 5. album -> album edits text in place without re-sending sendMediaGroup
            calls.clear()
            alb2 = TelegramPayload(text="album edited", photos=["https://pbs/1.jpg", "https://pbs/2.jpg"], mode="album")
            assert await svc._send_payload("-1001", None, "14", alb2, root_tweet_id="10") is True
            assert [m for m, _ in calls] == ["editMessageText"]
            assert calls[0][1]["message_id"] == 103 and store.delivery_get("tg", "-1001", "10") == ("103", "album")

            # 6. Single-photo -> edit caption in place via editMessageCaption
            calls.clear()
            ph1 = TelegramPayload(text="cap v1", photos=["https://pbs/1.jpg"], mode="photo")
            ph2 = TelegramPayload(text="cap v2", photos=["https://pbs/1.jpg"], mode="photo")
            assert await svc._send_payload("-1001", None, "20", ph1, root_tweet_id="20") is True
            assert await svc._send_payload("-1001", None, "21", ph2, root_tweet_id="20") is True
            assert [m for m, _ in calls] == ["sendPhoto", "editMessageCaption"]
            assert calls[1][1]["caption"] == "cap v2"

            # 7. Repeated sendPhoto 400 fallback edits the prior fallback text message instead of duplicating
            fail_photo_400 = True
            calls.clear()
            assert await svc._send_payload("-1001", None, "30", ph1, root_tweet_id="30") is True
            assert await svc._send_payload("-1001", None, "31", ph2, root_tweet_id="30") is True
            assert [m for m, _ in calls] == ["sendPhoto", "sendMessage", "sendPhoto", "editMessageText"]
            assert calls[-1][1]["message_id"] == 105 and calls[-1][1]["text"] == "cap v2"
        finally:
            store.close()
