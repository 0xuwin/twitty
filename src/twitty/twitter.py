"""Twitter/X models, tweety-ns 2.4.1 shims, async client, and concurrent account pool."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .db import Store

log = logging.getLogger("twitty.twitter")
_TWITTER_HOST_RE = re.compile(r"^https?://twitter\.com/")
_CHUNK_ID_RE = re.compile(r"""(\d+):\s*["']ondemand\.s["']""")
_XWEB_ENTRY_RE = re.compile(r"""https://abs\.twimg\.com/x-web/[^"'\s<>]+entry-client[^"'\s<>]+\.js""")
_XWEB_TX_SYM_RE = re.compile(r"""getClientTransactionId:\([^)]*\)=>\s*([A-Za-z0-9_$]+)\(""")
_XWEB_TX_IMP_RE = re.compile(r"""import\(["'`]\./([^"'`]+\.js)["'`]\)""")
_ONDEMAND_TIMEOUT = 15.0
_PATCHED = False


class TwitterError(Exception):
    """Unified error for all Twitter/X failures."""


@dataclass(slots=True)
class User:
    id: str
    username: str
    name: str
    avatar_url: str | None = None


@dataclass(slots=True)
class Media:
    type: str | None = None
    urls: list[str] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)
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
    created_on: str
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
    created_ts: float | None = None

    def __post_init__(self) -> None:
        if self.created_ts is None:
            dt = datetime.fromisoformat(self.created_on)
            self.created_ts = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()

    @property
    def kind(self) -> str:
        return "retweet" if self.is_retweet else ("quote" if self.is_quote else "tweet")

    @property
    def canonical_url(self) -> str:
        return self.retweeted_url or self.url


def _extract_ondemand_hash(html: str) -> str | None:
    from tweety import transaction as _tx

    if m := _tx.ON_DEMAND_FILE_REGEX.search(html):
        return m.group(1)
    if (id_m := _CHUNK_ID_RE.search(html)) and (hm := re.search(rf"""\b{id_m.group(1)}:\s*["']([a-f0-9]+)["']""", html)):
        return hm.group(1)
    return None


def _ondemand_url(fh: str) -> str:
    return f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{fh}a.js"


async def _fetch_xweb_tx_js(session, html: str) -> str | None:
    """Resolve transaction-id JS chunk from X's Vite-bundled x-web layout."""
    if not (m_entry := _XWEB_ENTRY_RE.search(html)):
        return None
    entry_url = m_entry.group(0)
    base = entry_url.rsplit("/", 1)[0]
    entry_js = (await session.get(entry_url, timeout=_ONDEMAND_TIMEOUT)).text
    if not (m_sym := _XWEB_TX_SYM_RE.search(entry_js)):
        return None
    sym = re.escape(m_sym.group(1))
    m_imp = re.search(rf"""import\{{[^}}]*\bas\s+{sym}\b[^}}]*\}}from["']\./assets/([^"']+\.js)["']""", entry_js)
    if not m_imp:
        return None
    mod_js = (await session.get(f"{base}/assets/{m_imp.group(1)}", timeout=_ONDEMAND_TIMEOUT)).text
    if (idx := mod_js.find("x-client-transaction-id")) <= 0:
        return None
    if not (m_tx := _XWEB_TX_IMP_RE.search(mod_js[max(0, idx - 1200) : idx])):
        return None
    r = await session.get(f"{base}/assets/{m_tx.group(1)}", timeout=_ONDEMAND_TIMEOUT)
    r.raise_for_status()
    return r.text


def apply_tweety_patches() -> None:
    global _PATCHED
    if _PATCHED:
        return
    import httpx
    from tweety import http as _http
    from tweety import transaction as _tx

    def _get_indices(self, home_page_html=None):
        resp = self.validate_response(home_page_html) or self.home_page_html
        js = getattr(resp, "_twitty_ondemand_js", None)
        if js is None and (fh := _extract_ondemand_hash(str(resp))):
            r = httpx.get(_ondemand_url(fh), timeout=_ONDEMAND_TIMEOUT)
            r.raise_for_status()
            js = r.text
        nums = [int(m.group(2)) for m in _tx.INDICES_REGEX.finditer(str(js or ""))]
        if not nums:
            raise Exception("Couldn't get animation key indices")
        return nums[0], nums[1:]

    async def _init_local_api(self) -> None:
        if not self._transaction:
            if self._cookie:
                self._session.cookies.update(self._cookie)
            html = await self.get_home_html()
            html_str = str(html)
            if fh := _extract_ondemand_hash(html_str):
                r = await self._session.get(_ondemand_url(fh), timeout=_ONDEMAND_TIMEOUT)
                r.raise_for_status()
                html._twitty_ondemand_js = r.text
            elif xweb_js := await _fetch_xweb_tx_js(self._session, html_str):
                html._twitty_ondemand_js = xweb_js
            self._transaction = _tx.TransactionGenerator(html)
        cookies = await self.remove_cookies()
        try:
            if not self._guest_token:
                self._guest_token = await self._get_guest_token()
        finally:
            self.cookies = cookies

    _tx.TransactionGenerator.get_indices = _get_indices
    _http.Request._init_local_api = _init_local_api
    _PATCHED = True


def _norm_x(url: str) -> str:
    return _TWITTER_HOST_RE.sub("https://x.com/", url)


def _raw(obj, key: str):
    d = getattr(obj, "_raw", None)
    return d.get(key) if isinstance(d, dict) else None


def _parse_user(u) -> User:
    av = getattr(u, "profile_image_url_https", None) or getattr(u, "profile_image_url", None)
    if not av:
        for attr in ("_user", "_raw"):
            if isinstance(d := getattr(u, attr, None), dict):
                av = (d["avatar"].get("image_url") if isinstance(d.get("avatar"), dict) else None) or d.get("profile_image_url_https")
                if av:
                    break
    return User(str(u.id), u.username, u.name, av.replace("_normal.", "_200x200.") if isinstance(av, str) and av else None)


def _parse_media(t) -> tuple[Media, list[str]]:
    media, items = Media(), list(getattr(t, "media", None) or ())
    if not items:
        return media, []
    first_vid: str | None = None
    for m in items:
        mt = getattr(m, "type", "photo") or "photo"
        if mt in ("video", "animated_gif"):
            setattr(media, "video_count" if mt == "video" else "gif_count", getattr(media, "video_count" if mt == "video" else "gif_count") + 1)
            first_vid = first_vid or mt
            mp4s = [s for s in (getattr(m, "streams", None) or ()) if getattr(s, "content_type", "") == "video/mp4" and getattr(s, "url", None)]
            if vu := (max(mp4s, key=lambda s: int(getattr(s, "bitrate", 0) or 0)).url if mp4s else getattr(m, "expanded_url", None)):
                media.video_urls.append(vu)
        else:
            media.photo_count += 1
    media.type = first_vid or getattr(items[0], "type", "photo")
    media.urls = [m.media_url_https for m in items if getattr(m, "media_url_https", None)]
    return media, [m.url for m in items if getattr(m, "url", None)]


def _clean_text(t, text: str, strip: list[str], quoted_url: str | None = None) -> str:
    if not text:
        return ""
    for u in getattr(t, "urls", None) or ():
        short, exp = getattr(u, "url", None), getattr(u, "expanded_url", None)
        if short and exp:
            text = text.replace(short, "" if quoted_url and _norm_x(exp) == quoted_url else _norm_x(exp))
    for s in strip:
        text = text.replace(s, "")
    return text.strip()


def _parse_tweet(t, *, by_id: dict[str, object] | None = None) -> Tweet:
    rt = getattr(t, "retweeted_tweet", None) or (by_id.get(str(rt_id)) if by_id and (rt_id := _raw(t, "retweeted_status_id_str")) else None)
    is_rt = bool(getattr(t, "is_retweet", False) or rt is not None or _raw(t, "retweeted_status_id_str"))
    rt_author = rt_url = None
    if rt is not None:
        try:
            rt_author = _parse_user(rt.author)
            rt_url = _norm_x(getattr(rt, "url", None) or f"https://x.com/{rt_author.username}/status/{rt.id}")
        except Exception:
            rt_author = rt_url = None

    src = rt if rt is not None else t
    media, strip = _parse_media(src)
    q = getattr(t, "quoted_tweet", None) or getattr(t, "quote", None)
    if q is None and rt is not None:
        q = getattr(rt, "quoted_tweet", None) or getattr(rt, "quote", None)
    if q is None and by_id and (q_id := _raw(src, "quoted_status_id_str") or _raw(t, "quoted_status_id_str")):
        q = by_id.get(str(q_id))

    q_author = q_text = q_url = None
    q_media = Media()
    if q is not None:
        try:
            q_author = _parse_user(q.author)
            q_media, q_strip = _parse_media(q)
            q_url = _norm_x(getattr(q, "url", None) or f"https://x.com/{q_author.username}/status/{q.id}")
            q_text = _clean_text(q, getattr(q, "text", None) or getattr(q, "rawContent", "") or "", q_strip)
        except Exception:
            q_author, q_text, q_url, q_media = None, None, None, Media()

    author = _parse_user(t.author)
    dt = (t.created_on if t.created_on.tzinfo else t.created_on.replace(tzinfo=UTC)).astimezone(UTC)
    return Tweet(
        str(t.id),
        _clean_text(src, getattr(src, "text", None) or getattr(src, "rawContent", "") or "", strip, quoted_url=q_url),
        author, dt.isoformat(),
        _norm_x(getattr(t, "url", None) or f"https://x.com/{author.username}/status/{t.id}"),
        is_rt, bool(q) and not is_rt, rt_author, rt_url, q_text, q_author, q_url, q_media, media, dt.timestamp(),
    )


class TwitterClient:
    """Single authenticated tweety-ns session + async API facade."""

    def __init__(self, name: str, auth_token: str, sessions_dir: Path, ct0: str = ""):
        from tweety import TwitterAsync

        apply_tweety_patches()
        self.name, self._token, self._ct0, self.connected = name, auth_token.strip(), ct0.strip(), False
        sessions_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(sessions_dir, 0o700)
        except OSError:
            pass
        self._path = sessions_dir / f"{name}.tw_session"
        self._app = TwitterAsync(str(self._path), timeout=10.0)
        self._app.request._retries = 3

    async def connect(self) -> None:
        if self.connected:
            return
        try:
            if await self._app.connect():
                self.connected = True
                if self._path.exists():
                    os.chmod(self._path, 0o600)
                return
        except Exception:
            pass
        try:
            await (self._app.load_cookies({"auth_token": self._token, "ct0": self._ct0}) if self._ct0 else self._app.load_auth_token(self._token))
            self.connected = True
            if self._path.exists():
                os.chmod(self._path, 0o600)
        except Exception as e:
            raise TwitterError(f"account '{self.name}' failed to authenticate: {e}") from e

    @property
    def username(self) -> str | None:
        me = getattr(self._app, "me", None) or getattr(self._app, "user", None)
        return getattr(me, "username", None) if me is not None else None

    async def call(self, method: str, *args):
        from tweety.exceptions import TwitterError as _TweetyErr

        try:
            return await getattr(self._app, method)(*args)
        except (KeyError, _TweetyErr) as e:
            raise TwitterError(f"{method}({', '.join(map(str, args))}) failed: {e}") from e

    async def get_user(self, username: str) -> User:
        return _parse_user(await self.call("get_user_info", username.strip().lstrip("@")))

    async def get_tweet_notifications(self) -> list[Tweet]:
        raw = list(await self.call("get_tweet_notifications") or ())
        by_id = {str(t.id): t for t in raw if getattr(t, "id", None) is not None}
        out: list[Tweet] = []
        for t in raw:
            try:
                out.append(_parse_tweet(t, by_id=by_id))
            except Exception:
                continue
        return out


class AccountManager:
    """Concurrent session pool with per-account locks."""

    def __init__(self, store: Store, data_dir: Path):
        self.store, self.sessions_dir = store, Path(data_dir) / "sessions"
        self._clients: dict[str, TwitterClient] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def load_all(self) -> list[str]:
        rows = list(self.store.conn.execute("SELECT name, auth_token, ct0 FROM account WHERE enabled = 1"))

        async def _one(r) -> None:
            try:
                await self.connect_session(r["name"], r["auth_token"], r["ct0"] or "")
            except Exception:
                log.exception("account '%s' failed to load, skipping", r["name"])

        if rows:
            await asyncio.gather(*(_one(r) for r in rows))
        return list(self._clients)

    async def connect_session(self, name: str, auth_token: str, ct0: str = "", *, replace: bool = False) -> TwitterClient:
        async with self._locks.setdefault(name, asyncio.Lock()):
            if replace:
                self._clients.pop(name, None)
                if (p := self.sessions_dir / f"{name}.tw_session").exists():
                    p.unlink()
            if name not in self._clients:
                c = TwitterClient(name, auth_token, self.sessions_dir, ct0=ct0)
                await c.connect()
                self._clients[name] = c
            return self._clients[name]

    async def remove_session(self, name: str, *, purge_file: bool = False) -> None:
        async with self._locks.setdefault(name, asyncio.Lock()):
            self._clients.pop(name, None)
            if purge_file and (p := self.sessions_dir / f"{name}.tw_session").exists():
                p.unlink()

    def get(self, name: str) -> TwitterClient:
        if c := self._clients.get(name):
            return c
        raise TwitterError(f"account '{name}' has no active session (is it logged in / enabled?)")

    @property
    def names(self) -> list[str]:
        return list(self._clients)
