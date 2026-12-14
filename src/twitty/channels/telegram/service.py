"""Telegram subservice: Bot API long polling, DM admin console, and concurrent delivery."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...db import format_error
from ...engine import Core, NewTweets, setup_logger
from ...twitter import apply_httpcore_proxy_patch
from ..common import fanout, resolve_proxy, retry_async, route_tweets
from .render import (
    TelegramPayload,
    render_telegram_message,
    render_telegram_subscriptions,
)

_SECRET_RE = re.compile(r"bot\d+:[^/\s'\"<>]+")


def redact_telegram_secret(text: str) -> str:
    return _SECRET_RE.sub("bot<REDACTED>", text)


def _fmt_exc(exc: BaseException) -> str:
    return redact_telegram_secret(format_error(exc))


def _lpo(preview_url: str | None) -> dict[str, Any]:
    return (
        {"url": preview_url, "prefer_large_media": True, "show_above_text": False}
        if preview_url
        else {"is_disabled": True}
    )


class _SecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_telegram_secret(str(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: redact_telegram_secret(str(v)) if isinstance(v, str) else v for k, v in record.args.items()}
            else:
                record.args = tuple(redact_telegram_secret(str(a)) if isinstance(a, str) else a for a in record.args)
        return True


log = setup_logger("twitty.channel.telegram")
if not any(isinstance(f, _SecretFilter) for f in log.filters):
    log.addFilter(_SecretFilter())
_CMD_TIMEOUT, _POLL_TIMEOUT, _MAX_DELIVERY_CONCURRENCY = 25.0, 30, 16
_VALID_TYPES = frozenset({"all", "tweets", "retweets", "quotes"})


class TelegramAPIError(Exception):
    def __init__(self, method: str, description: str, *, status_code: int = 0, retry_after: float | None = None):
        super().__init__(f"{method}: {description}")
        self.method, self.description, self.status_code, self.retry_after = method, description, status_code, retry_after


def _norm_ids(values) -> set[str]:
    return {str(v).strip().lower() for v in (values or ()) if str(v).strip()}


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(slots=True)
class TelegramAccessPolicy:
    allowed_users: set[str] = field(default_factory=set)
    allowed_chats: set[str] = field(default_factory=set)
    dm_only_commands: bool = False

    @classmethod
    def from_config(cls, config: dict) -> TelegramAccessPolicy:
        return cls(_norm_ids(config.get("allowed_users")), _norm_ids(config.get("allowed_chats")), _as_bool(config.get("dm_only_commands", False)))

    def is_admin(self, user_id: int | str | None) -> bool:
        return bool(self.allowed_users) and str(user_id or "").strip().lower() in self.allowed_users

    def can_deliver(self, chat_id: int | str | None, *, username: str | None = None) -> bool:
        if not self.allowed_chats:
            return True
        cands = {str(chat_id or "").strip().lower()}
        if username:
            u = username.strip().lstrip("@").lower()
            cands.update((u, f"@{u}"))
        return bool(cands & self.allowed_chats)

    def can_run_command(self, *, user_id: int | str | None, source_chat_type: str) -> bool:
        return self.is_admin(user_id) and (not self.dm_only_commands or source_chat_type == "private")


def parse_tg_command(text: str) -> tuple[str, list[str], dict[str, str]] | None:
    s = text.strip()
    if not s.startswith("/"):
        return None
    parts = s.split()
    cmd = parts[0][1:].split("@", 1)[0].lower()
    pos, opts = [], {}
    for tok in parts[1:]:
        if "=" in tok and not tok.startswith("="):
            k, v = tok.split("=", 1)
            opts[k.strip().lower()] = v.strip()
        else:
            pos.append(tok)
    return cmd, pos, opts


class TelegramSubservice:
    def __init__(self, name: str, core: Core, config: dict):
        self.name, self.core, self.config = name, core, config
        self._policy = TelegramAccessPolicy.from_config(config)
        self._client: httpx.AsyncClient | None = None
        self._bot_id: int | None = None
        self._bot_username: str | None = None
        self._base_url = ""
        self._unsub = None
        self._ready = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._client_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()
        self._sem = asyncio.Semaphore(_MAX_DELIVERY_CONCURRENCY)
        self._dest_locks: dict[str, asyncio.Lock] = {}

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(proxy=resolve_proxy(self.config), timeout=httpx.Timeout(45.0, connect=10.0))

    async def _reset_client(self, expected: httpx.AsyncClient | None = None) -> None:
        async with self._client_lock:
            if self._stop_event.is_set():
                return
            if expected is not None and self._client is not expected:
                return
            old = self._client
            self._client = self._new_client()
        if old is not None:
            try:
                await old.aclose()
            except Exception:
                pass

    async def wait_ready(self, timeout: float = 15.0) -> bool:
        if self._ready.is_set():
            return True
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def _api(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float = 15.0) -> Any:
        assert self._client is not None
        resp = await self._client.post(f"{self._base_url}/{method}", json=payload or {}, timeout=timeout)
        try:
            data = resp.json()
        except Exception as exc:
            raise TelegramAPIError(method, f"HTTP {resp.status_code}", status_code=resp.status_code) from exc
        if not data.get("ok"):
            params = data.get("parameters") or {}
            raise TelegramAPIError(
                method, str(data.get("description") or f"HTTP {resp.status_code}"),
                status_code=resp.status_code,
                retry_after=float(params["retry_after"]) if "retry_after" in params else None,
            )
        return data.get("result")

    async def start(self) -> None:
        token = str(self.config.get("token") or "").strip()
        if not token:
            raise RuntimeError(f"telegram channel '{self.name}' missing config key 'token'")
        apply_httpcore_proxy_patch()
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._ready.clear()
        self._stop_event.clear()
        self._client = self._new_client()
        try:
            me: dict[str, Any] | None = None
            for attempt in range(1, 4):
                try:
                    me = await self._api("getMe")
                    break
                except (httpx.HTTPError, TimeoutError) as exc:
                    err_text = _fmt_exc(exc)
                    self.core.stats.record_channel_err(self.name, err_text)
                    if attempt >= 3 or self._stop_event.is_set():
                        raise
                    log.warning("telegram startup getMe failed for '%s' (%d/3): %s", self.name, attempt, err_text)
                    await self._reset_client()
                    await asyncio.sleep(2.0 * attempt)
            assert me is not None
            self._bot_id, self._bot_username = int(me["id"]), me.get("username")
            await self._register_commands()
            self._unsub = self.core.events.subscribe(NewTweets, self._on_new_tweets)
            self.core.stats.record_channel_ok(self.name)
            self._ready.set()
            log.info("telegram channel '%s' online as @%s", self.name, self._bot_username)
            await self._poll_loop()
        finally:
            await self.stop()

    async def stop(self) -> None:
        self._ready.clear()
        self._stop_event.set()
        if self._unsub:
            self._unsub()
            self._unsub = None
        bg = list(self._bg_tasks)
        for t in bg:
            t.cancel()
        if bg:
            await asyncio.gather(*bg, return_exceptions=True)
        self._bg_tasks.clear()
        if client := self._client:
            self._client = None
            await client.aclose()
            log.info("telegram channel '%s' stopped", self.name)

    async def status(self) -> dict:
        return {
            "name": self.name, "kind": "telegram",
            "running": self._client is not None and not self._stop_event.is_set(),
            "user": f"@{self._bot_username}" if self._bot_username else None,
        }

    async def _register_commands(self) -> None:
        cmds = [
            {"command": "add", "description": "Track an X user (optional: chat=... topic=... type=... account=...)"},
            {"command": "remove", "description": "Stop tracking an X user (optional: chat=... topic=...)"},
            {"command": "list", "description": "List tracked accounts (optional: chat=... or chat=all)"},
            {"command": "id", "description": "Show current chat, topic, and user IDs"},
        ]
        try:
            await self._api("setMyCommands", {"commands": cmds, "scope": {"type": "all_private_chats"}})
            if not self._policy.dm_only_commands:
                await self._api("setMyCommands", {"commands": cmds, "scope": {"type": "all_group_chats"}})
        except Exception:
            log.warning("failed to register telegram bot commands for '%s'", self.name)

    async def _poll_loop(self) -> None:
        offset, backoff, consecutive_errors = None, 3.0, 0
        while not self._stop_event.is_set():
            try:
                params: dict[str, Any] = {"timeout": _POLL_TIMEOUT, "allowed_updates": ["message", "my_chat_member"]}
                if offset is not None:
                    params["offset"] = offset
                updates = await self._api("getUpdates", params, timeout=_POLL_TIMEOUT + 10.0)
                backoff, consecutive_errors = 3.0, 0
                self.core.stats.record_channel_ok(self.name)
                for upd in updates or ():
                    offset = int(upd["update_id"]) + 1
                    if msg := upd.get("message"):
                        t = asyncio.create_task(self._handle_message(msg))
                        self._bg_tasks.add(t)
                        t.add_done_callback(self._bg_tasks.discard)
                    elif mem := upd.get("my_chat_member"):
                        t = asyncio.create_task(self._handle_membership(mem))
                        self._bg_tasks.add(t)
                        t.add_done_callback(self._bg_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                err_text = _fmt_exc(exc)
                self.core.stats.record_channel_err(self.name, err_text)
                if isinstance(exc, httpx.PoolTimeout) or consecutive_errors >= 3:
                    log.warning(
                        "telegram poll error for '%s' (streak=%d): %s; recycling HTTP client (retrying in %.0fs)",
                        self.name, consecutive_errors, err_text, backoff,
                    )
                    await self._reset_client(expected=self._client)
                else:
                    log.warning("telegram poll error for '%s': %s (retrying in %.0fs)", self.name, err_text, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _reply(self, chat_id: int | str, text: str, *, thread_id: int | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        try:
            await self._api("sendMessage", payload)
        except Exception as exc:
            log.warning("telegram reply failed in %s: %s", chat_id, _fmt_exc(exc))

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        chat_id, chat_type, user_id = chat.get("id"), str(chat.get("type") or ""), sender.get("id")
        thread_id = msg.get("message_thread_id") if msg.get("is_topic_message") else None
        if chat_id is None:
            return

        if chat_type == "private" and self._policy.is_admin(user_id):
            origin = msg.get("forward_origin") or {}
            if origin.get("type") == "channel" and isinstance(origin.get("chat"), dict):
                ch = origin["chat"]
                cid, title = ch.get("id"), html.escape(str(ch.get("title") or ch.get("username") or ch.get("id")))
                ok, note = await self._check_bot_permission(str(cid), "channel")
                state = "Ready (bot can post)" if ok else f"Action required: {html.escape(note)}"
                await self._reply(chat_id, f"<b>Channel detected:</b> {title}\n<b>Chat ID:</b> <code>{cid}</code>\n<b>Status:</b> {state}\n\n<i>Track:</i> <code>/add username chat={cid}</code>")
                return

        if (parsed := parse_tg_command(str(msg.get("text") or ""))) is None:
            return
        cmd, pos, opts = parsed
        if cmd not in ("add", "remove", "list", "id", "start", "help"):
            return
        if not self._policy.can_run_command(user_id=user_id, source_chat_type=chat_type):
            if cmd == "id" and self._policy.is_admin(user_id) and user_id is not None:
                # Even in dm_only_commands mode, /id in a group quietly DMs the admin the chat/topic ID.
                await self._send_id_info(user_id, chat_id, chat_type, thread_id, user_id, title=chat.get("title"))
                return
            if chat_type == "private":
                await self._reply(chat_id, f"Not authorized. Add your user ID (<code>{html.escape(str(user_id))}</code>) to <code>allowed_users</code>.")
            return

        if cmd in ("start", "help"):
            await self._reply(
                chat_id,
                "<b>twitty Telegram Console</b>\n\n"
                "<code>/add &lt;username&gt; [chat=&lt;id|@channel&gt;] [topic=&lt;id&gt;] [type=all|tweets|retweets|quotes] [account=&lt;alias&gt;]</code>\n"
                "<code>/remove &lt;username&gt; [chat=&lt;id|@channel&gt;] [topic=&lt;id&gt;]</code>\n"
                "<code>/list [chat=&lt;id|@channel|all&gt;] [topic=&lt;id&gt;]</code>\n"
                "<code>/id</code> — show current chat, topic, and user IDs\n\n"
                "<i>Tip: add this bot to any group or channel and it will DM you the chat ID automatically.</i>",
                thread_id=thread_id,
            )
        elif cmd == "id":
            await self._send_id_info(chat_id, chat_id, chat_type, thread_id, user_id, reply_thread=thread_id, title=chat.get("title"))
        elif cmd == "add":
            await self._cmd_add(chat_id, thread_id, pos, opts)
        elif cmd == "remove":
            await self._cmd_remove(chat_id, thread_id, pos, opts)
        elif cmd == "list":
            await self._cmd_list(chat_id, thread_id, opts)

    async def _send_id_info(
        self,
        reply_to: int | str,
        target_chat_id: int | str,
        chat_type: str,
        topic_id: int | None,
        user_id: int | str | None,
        *,
        reply_thread: int | None = None,
        title: str | None = None,
    ) -> None:
        lines = []
        if title:
            lines.append(f"<b>Chat:</b> {html.escape(str(title))}")
        lines.append(f"<b>Chat ID:</b> <code>{target_chat_id}</code> ({html.escape(chat_type)})")
        if topic_id is not None:
            lines.append(f"<b>Topic ID:</b> <code>{topic_id}</code>")
        lines.append(f"<b>User ID:</b> <code>{user_id}</code>")
        ex = f"/add username chat={target_chat_id}" + (f" topic={topic_id}" if topic_id is not None else "")
        lines.append(f"\n<i>Remote command:</i> <code>{ex}</code>")
        await self._reply(reply_to, "\n".join(lines), thread_id=reply_thread)

    async def _handle_membership(self, upd: dict[str, Any]) -> None:
        """Auto-DM the admin with the chat ID whenever the bot is added to a group or channel."""
        actor_id = (upd.get("from") or {}).get("id")
        if not self._policy.is_admin(actor_id) or actor_id is None:
            return
        new_status = str((upd.get("new_chat_member") or {}).get("status") or "")
        if new_status not in ("member", "administrator"):
            return
        chat = upd.get("chat") or {}
        cid, ctype = chat.get("id"), str(chat.get("type") or "")
        if cid is None or ctype == "private":
            return
        title = html.escape(str(chat.get("title") or chat.get("username") or cid))
        can_post = True if ctype != "channel" else bool((upd.get("new_chat_member") or {}).get("can_post_messages"))
        note = "Ready" if can_post else "Grant 'Post Messages' permission to post in this channel"
        await self._reply(
            actor_id,
            f"<b>Bot added to {html.escape(ctype)}:</b> {title}\n"
            f"<b>Chat ID:</b> <code>{cid}</code>\n"
            f"<b>Status:</b> {note}\n\n"
            f"<i>Track an account here:</i>\n"
            f"<code>/add username chat={cid}</code>",
        )

    async def _check_bot_permission(self, target_chat: str, chat_type: str) -> tuple[bool, str]:
        if self._bot_id is None:
            return True, ""
        try:
            m = await self._api("getChatMember", {"chat_id": target_chat, "user_id": self._bot_id})
        except TelegramAPIError as e:
            return False, f"bot cannot access target chat ({e.description})"
        st = str(m.get("status") or "")
        if chat_type == "channel":
            return (True, "") if (st == "creator" or (st == "administrator" and m.get("can_post_messages"))) else (False, "bot must be an administrator with 'Post Messages' permission in that channel")
        return (True, "") if st in ("member", "administrator", "creator") else (False, f"bot is not an active member of that chat (status: {st})")

    async def _resolve_target(
        self, source_chat_id: int | str, source_thread: int | None, opts: dict[str, str], *, verify: bool
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """Resolve `(target_chat_id, target_thread_id, chat_username, error_msg)`."""
        raw_topic = opts.get("topic")
        if raw_topic is not None and not (raw_topic.isdigit() and int(raw_topic) > 0):
            return None, None, None, f"Invalid topic ID <code>{html.escape(raw_topic)}</code> (must be a positive integer)."

        if raw_chat := opts.get("chat"):
            try:
                info = await self._api("getChat", {"chat_id": raw_chat})
            except TelegramAPIError as e:
                return None, None, None, f"Cannot resolve chat <code>{html.escape(raw_chat)}</code>: {html.escape(e.description)}"
            cid, ctype, uname = str(info["id"]), str(info.get("type") or ""), info.get("username")
            if not self._policy.can_deliver(cid, username=uname):
                return None, None, None, f"Chat <code>{html.escape(cid)}</code> is not in <code>allowed_chats</code>."
            if verify and cid != str(source_chat_id):
                ok, reason = await self._check_bot_permission(cid, ctype)
                if not ok:
                    return None, None, None, html.escape(reason)
            return cid, (raw_topic if ctype != "channel" else None), uname, None

        cid = str(source_chat_id)
        if not self._policy.can_deliver(cid):
            return None, None, None, f"Chat <code>{html.escape(cid)}</code> is not in <code>allowed_chats</code>."
        return cid, raw_topic or (str(source_thread) if source_thread is not None else None), None, None

    async def _cmd_add(self, chat_id: int | str, thread_id: int | None, pos: list[str], opts: dict[str, str]) -> None:
        if not pos:
            await self._reply(chat_id, "Usage: <code>/add &lt;username&gt; [chat=...] [topic=...] [type=all|tweets|retweets|quotes] [account=...]</code>", thread_id=thread_id)
            return
        clean, post_type = pos[0].strip().lstrip("@"), opts.get("type", "all").lower()
        if post_type not in _VALID_TYPES:
            await self._reply(chat_id, f"Invalid type <code>{html.escape(post_type)}</code>. Choose: all, tweets, retweets, quotes.", thread_id=thread_id)
            return
        target_chat, target_thread, chat_uname, err = await self._resolve_target(chat_id, thread_id, opts, verify=True)
        if err or target_chat is None:
            await self._reply(chat_id, err or "Invalid target chat.", thread_id=thread_id)
            return
        dest: dict[str, str] = {"channel_id": target_chat}
        if target_thread:
            dest["thread_id"] = target_thread
        if chat_uname:
            dest["chat_username"] = str(chat_uname)
        if post_type != "all":
            dest["type"] = post_type
        try:
            acct = opts.get("account") or self.core.default_account()
            await asyncio.wait_for(
                self.core.add_subscription(target=clean, account_name=acct, channel_name=self.name, dest=dest),
                timeout=_CMD_TIMEOUT,
            )
            scope = f"chat <code>{html.escape(target_chat)}</code>" + (f" (topic <code>{html.escape(target_thread)}</code>)" if target_thread else "")
            log.info("added telegram subscription @%s -> %s via '%s'", clean, target_chat, acct)
            await self._reply(
                chat_id,
                f'Tracking <a href="https://x.com/{html.escape(clean)}"><b>@{html.escape(clean)}</b></a> in {scope} (Account: {html.escape(self.core.account_label(acct))}).',
                thread_id=thread_id,
            )
        except TimeoutError:
            await self._reply(chat_id, f"Timed out while adding @{html.escape(clean)} (X API took too long). Please retry.", thread_id=thread_id)
        except Exception as e:
            log.exception("telegram add failed")
            await self._reply(chat_id, f"Failed to add subscription: {html.escape(str(e))}", thread_id=thread_id)

    async def _cmd_remove(self, chat_id: int | str, thread_id: int | None, pos: list[str], opts: dict[str, str]) -> None:
        if not pos:
            await self._reply(chat_id, "Usage: <code>/remove &lt;username&gt; [chat=...] [topic=...]</code>", thread_id=thread_id)
            return
        clean = pos[0].strip().lstrip("@")
        target_chat, target_thread, _, err = await self._resolve_target(chat_id, thread_id, opts, verify=False)
        if err or target_chat is None:
            await self._reply(chat_id, err or "Invalid target chat.", thread_id=thread_id)
            return
        try:
            removed = await asyncio.wait_for(
                self.core.remove_subscription(target=clean, channel_name=self.name, channel_id=target_chat, thread_id=target_thread),
                timeout=_CMD_TIMEOUT,
            )
        except TimeoutError:
            await self._reply(chat_id, f"Timed out while removing @{html.escape(clean)}. Please retry.", thread_id=thread_id)
            return
        if removed:
            log.info("removed telegram subscription @%s from %s", clean, target_chat)
            msg = f'Stopped tracking <a href="https://x.com/{html.escape(clean)}"><b>@{html.escape(clean)}</b></a> in <code>{html.escape(target_chat)}</code>.'
        else:
            msg = f"No subscription found for @{html.escape(clean)} in <code>{html.escape(target_chat)}</code>."
        await self._reply(chat_id, msg, thread_id=thread_id)

    async def _cmd_list(self, chat_id: int | str, thread_id: int | None, opts: dict[str, str]) -> None:
        all_subs = self.core.list_subscriptions(channel_name=self.name)
        if opts.get("chat", "").lower() == "all":
            subs, scope, group = all_subs, "all chats", True
        else:
            target_chat, target_thread, _, err = await self._resolve_target(chat_id, thread_id, opts, verify=False)
            if err or target_chat is None:
                await self._reply(chat_id, err or "Invalid target chat.", thread_id=thread_id)
                return
            subs = [
                s for s in all_subs
                if s.dest.get("channel_id") == target_chat and (target_thread is None or str(s.dest.get("thread_id") or "") == target_thread)
            ]
            scope, group = f"chat {target_chat}" + (f" / topic {target_thread}" if target_thread else ""), False
        labels = {s.account_name: self.core.account_label(s.account_name) for s in subs}
        await self._reply(chat_id, render_telegram_subscriptions(subs, scope_label=scope, account_labels=labels, group_by_chat=group), thread_id=thread_id)

    async def _on_new_tweets(self, event: NewTweets) -> None:
        if self._client is None:
            return
        grouped = route_tweets(
            self.core, self.name, event,
            key_fn=lambda s: (str(cid), s.dest.get("thread_id")) if (cid := s.dest.get("channel_id")) else None,
        )
        payloads = {tw.id: render_telegram_message(tw) for tw in event.tweets}

        async def _deliver_dest(dest_key: tuple[str, str | None], items: list[tuple]) -> None:
            cid, tid = dest_key
            dkey = f"{cid}:{tid}" if tid else cid
            async with self._dest_locks.setdefault(dkey, asyncio.Lock()):
                uname = next((s.dest.get("chat_username") for s, _ in items if s.dest.get("chat_username")), None)
                if not self._policy.can_deliver(cid, username=uname):
                    log.warning("skipping telegram delivery to disallowed chat %s", cid)
                    return
                seen_ids: set[str] = set()
                for _, tweets in items:
                    for tw in tweets:
                        if tw.edit_root_id in seen_ids:
                            continue
                        seen_ids.add(tw.edit_root_id)
                        ok = await self._send_payload(cid, tid, tw.id, payloads[tw.id], root_tweet_id=tw.edit_root_id)
                        self.core.stats.record_delivery(self.name, ok=ok)

        await fanout(grouped, _deliver_dest, sem=self._sem, logger=log)

    async def _edit_existing(
        self,
        chat_id: str,
        dkey: str,
        root_id: str,
        mid: str,
        prev_mode: str,
        payload: TelegramPayload,
        markup: dict[str, Any] | None,
        *,
        as_text_only: bool = False,
    ) -> str:
        """Attempt in-place Telegram edit. Returns 'edited', 'deleted', or 'mismatch'."""
        target_mode = "text" if as_text_only else payload.mode
        text_modes = ("text", "preview", "album")
        can_edit_text = (
            (prev_mode in text_modes and target_mode in ("text", "preview"))
            or (prev_mode == "album" and target_mode == "album")
        )
        try:
            if can_edit_text:
                preview = payload.photos[0] if target_mode == "preview" and payload.photos else None
                req: dict[str, Any] = {
                    "chat_id": chat_id, "message_id": int(mid), "text": payload.text,
                    "parse_mode": "HTML", "link_preview_options": _lpo(preview),
                }
                if markup:
                    req["reply_markup"] = markup
                await self._api("editMessageText", req)
                self.core.store.delivery_save(self.name, dkey, root_id, mid, mode=target_mode)
                return "edited"
            if prev_mode == "photo" and target_mode == "photo":
                req = {
                    "chat_id": chat_id, "message_id": int(mid), "caption": payload.text,
                    "parse_mode": "HTML", "show_caption_above_media": True,
                }
                if markup:
                    req["reply_markup"] = markup
                await self._api("editMessageCaption", req)
                self.core.store.delivery_save(self.name, dkey, root_id, mid, mode="photo")
                return "edited"
        except TelegramAPIError as e:
            if e.status_code == 400:
                if "message is not modified" in e.description.lower():
                    return "edited"
                log.debug("telegram edit fallback to new message for %s (%s)", chat_id, e.description)
                return "deleted"
            raise
        return "mismatch"

    async def _send_payload(
        self,
        chat_id: str,
        thread_id: str | None,
        tweet_id: str,
        payload: TelegramPayload,
        *,
        root_tweet_id: str | None = None,
    ) -> bool:
        base: dict[str, Any] = {"chat_id": chat_id}
        if thread_id:
            base["message_thread_id"] = int(thread_id)
        markup = {"inline_keyboard": payload.buttons} if payload.buttons else None
        root_id = root_tweet_id or tweet_id
        dkey = f"{chat_id}:{thread_id}" if thread_id else chat_id
        existing = self.core.store.delivery_get(self.name, dkey, root_id)

        def _save(res: Any, mode: str) -> None:
            if isinstance(res, dict) and res.get("message_id") is not None:
                self.core.store.delivery_save(self.name, dkey, root_id, str(res["message_id"]), mode=mode)

        async def _send_text(*, preview_url: str | None = None, save_mode: str = "text") -> None:
            req: dict[str, Any] = {**base, "text": payload.text, "parse_mode": "HTML", "link_preview_options": _lpo(preview_url)}
            if markup:
                req["reply_markup"] = markup
            _save(await self._api("sendMessage", req), save_mode)

        text_sent = False

        async def _send(as_text_only: bool = False) -> None:
            nonlocal existing, text_sent
            if not text_sent and existing is not None:
                mid, prev_mode = existing
                outcome = await self._edit_existing(
                    chat_id, dkey, root_id, mid, prev_mode, payload, markup, as_text_only=as_text_only
                )
                if outcome == "edited":
                    text_sent = True
                    return
                if outcome == "deleted":
                    existing = None
            if as_text_only or payload.mode == "text":
                if not text_sent:
                    await _send_text(save_mode="text")
                    text_sent = True
            elif payload.mode == "photo" and payload.photos:
                req: dict[str, Any] = {
                    **base, "photo": payload.photos[0], "caption": payload.text,
                    "parse_mode": "HTML", "show_caption_above_media": True,
                }
                if markup:
                    req["reply_markup"] = markup
                _save(await self._api("sendPhoto", req), "photo")
                text_sent = True
            elif payload.mode == "preview" and payload.photos:
                if not text_sent:
                    await _send_text(preview_url=payload.photos[0], save_mode="preview")
                    text_sent = True
            elif payload.mode == "album" and payload.photos:
                if not text_sent:
                    await _send_text(save_mode="album")
                    text_sent = True
                try:
                    await self._api("sendMediaGroup", {**base, "media": [{"type": "photo", "media": u} for u in payload.photos]})
                except TelegramAPIError as e:
                    if e.status_code == 400:
                        log.warning("telegram album follow-up rejected for %s (%s); keeping text", chat_id, e.description)
                        return
                    raise
            else:
                if not text_sent:
                    await _send_text(save_mode="text")
                    text_sent = True

        async def _send_with_fallback() -> None:
            client_used = self._client
            try:
                await _send()
            except httpx.PoolTimeout:
                await self._reset_client(expected=client_used)
                raise
            except TelegramAPIError as e:
                if e.status_code == 400 and payload.photos and not text_sent:
                    log.warning("telegram media send failed for %s (%s); falling back to text", chat_id, e.description)
                    await _send(as_text_only=True)
                    return
                raise

        ok = await retry_async(
            _send_with_fallback,
            retry_on=(TelegramAPIError, httpx.HTTPError, TimeoutError),
            retry_after_fn=lambda e: e.retry_after if isinstance(e, TelegramAPIError) else None,
            on_retry=lambda n, e, d: log.warning(
                "telegram deliver to %s failed (%d/3): %s (retry in %.1fs)", chat_id, n, _fmt_exc(e), d
            ),
        )
        if not ok:
            log.error("giving up delivering tweet %s to telegram chat %s", tweet_id, chat_id)
        return ok
