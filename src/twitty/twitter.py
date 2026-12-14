"""Twitter/X models, tweety-ns 2.4.1 shims, async client, and concurrent account pool."""

from __future__ import annotations

import asyncio
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .db import Store, format_error, setup_logger, validate_name

log = setup_logger("twitty.twitter")
_TWITTER_HOST_RE = re.compile(r"^https?://twitter\.com/")
_ARTICLE_URL_RE = re.compile(r"^https?://(?:x|twitter)\.com/i/article/\d+$")
_CHUNK_ID_RE = re.compile(r"""(\d+):\s*["']ondemand\.s["']""")
_XWEB_ENTRY_RE = re.compile(r"""https://abs\.twimg\.com/x-web/[^"'\s<>]+entry-client[^"'\s<>]+\.js""")
_XWEB_TX_SYM_RE = re.compile(r"""getClientTransactionId:\([^)]*\)=>\s*([A-Za-z0-9_$]+)\(""")
_XWEB_TX_IMP_RE = re.compile(r"""import\(["'`]\./([^"'`]+\.js)["'`]\)""")
_ONDEMAND_TIMEOUT = 15.0
_TX_CACHE_TTL = 600.0
_TX_CACHE_MAX = 16
_PATCHED = False
_HTTPCORE_PATCHED = False
_TX_ASSET_CACHE: dict[str, tuple[float, str]] = {}  # url -> (monotonic_ts, js_text)


def _session_path(sessions_dir: Path, name: str) -> Path:
    clean = validate_name(name, "account name")
    base = sessions_dir.resolve()
    p = (base / f"{clean}.tw_session").resolve()
    if p.parent != base:
        raise ValueError(f"invalid account session path for '{name}'")
    return p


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
    root_id: str | None = None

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

    @property
    def edit_root_id(self) -> str:
        return self.root_id or self.id


def _extract_ondemand_hash(html: str) -> str | None:
    from tweety import transaction as _tx

    if m := _tx.ON_DEMAND_FILE_REGEX.search(html):
        return m.group(1)
    if (id_m := _CHUNK_ID_RE.search(html)) and (hm := re.search(rf"""\b{id_m.group(1)}:\s*["']([a-f0-9]+)["']""", html)):
        return hm.group(1)
    return None


def _ondemand_url(fh: str) -> str:
    return f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{fh}a.js"


async def _cached_get_text(session, url: str) -> str:
    now = time.monotonic()
    if (hit := _TX_ASSET_CACHE.get(url)) and now - hit[0] < _TX_CACHE_TTL:
        return hit[1]
    r = await session.get(url, timeout=_ONDEMAND_TIMEOUT)
    r.raise_for_status()
    # Prune expired entries and cap cache size so rotating X bundle hashes cannot grow RAM unbounded.
    for k in [k for k, (ts, _) in _TX_ASSET_CACHE.items() if now - ts >= _TX_CACHE_TTL]:
        _TX_ASSET_CACHE.pop(k, None)
    while len(_TX_ASSET_CACHE) >= _TX_CACHE_MAX:
        oldest = min(_TX_ASSET_CACHE, key=lambda k: _TX_ASSET_CACHE[k][0])
        _TX_ASSET_CACHE.pop(oldest, None)
    _TX_ASSET_CACHE[url] = (now, r.text)
    return r.text


async def _fetch_xweb_tx_js(session, html: str) -> str | None:
    """Resolve transaction-id JS chunk from X's Vite-bundled x-web layout."""
    if not (m_entry := _XWEB_ENTRY_RE.search(html)):
        return None
    entry_url = m_entry.group(0)
    base = entry_url.rsplit("/", 1)[0]
    entry_js = await _cached_get_text(session, entry_url)
    if not (m_sym := _XWEB_TX_SYM_RE.search(entry_js)):
        return None
    sym = re.escape(m_sym.group(1))
    m_imp = re.search(rf"""import\{{[^}}]*\bas\s+{sym}\b[^}}]*\}}from["']\./assets/([^"']+\.js)["']""", entry_js)
    if not m_imp:
        return None
    mod_js = await _cached_get_text(session, f"{base}/assets/{m_imp.group(1)}")
    if (idx := mod_js.find("x-client-transaction-id")) <= 0:
        return None
    if not (m_tx := _XWEB_TX_IMP_RE.search(mod_js[max(0, idx - 1200) : idx])):
        return None
    return await _cached_get_text(session, f"{base}/assets/{m_tx.group(1)}")


def apply_httpcore_proxy_patch() -> None:
    """Close failed HTTP CONNECT tunnel sockets on start_tls errors so httpcore never leaks pool slots."""
    global _HTTPCORE_PATCHED
    if _HTTPCORE_PATCHED:
        return
    from httpcore._async.http_proxy import AsyncTunnelHTTPConnection
    from httpcore._sync.http_proxy import TunnelHTTPConnection

    orig_async = AsyncTunnelHTTPConnection.handle_async_request

    async def _safe_async_handle(self, request):
        try:
            return await orig_async(self, request)
        except BaseException:
            if not self._connected:
                try:
                    await self._connection.aclose()
                except Exception:
                    pass
            raise

    orig_sync = TunnelHTTPConnection.handle_request

    def _safe_sync_handle(self, request):
        try:
            return orig_sync(self, request)
        except BaseException:
            if not self._connected:
                try:
                    self._connection.close()
                except Exception:
                    pass
            raise

    AsyncTunnelHTTPConnection.handle_async_request = _safe_async_handle
    TunnelHTTPConnection.handle_request = _safe_sync_handle
    _HTTPCORE_PATCHED = True


def apply_tweety_patches() -> None:
    apply_httpcore_proxy_patch()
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
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                r = httpx.get(_ondemand_url(fh), timeout=_ONDEMAND_TIMEOUT)
                r.raise_for_status()
                js = r.text
            else:
                raise RuntimeError("ondemand JS was not prefetched asynchronously before get_indices()")
        nums = [int(m.group(2)) for m in _tx.INDICES_REGEX.finditer(str(js or ""))]
        if not nums:
            raise Exception("Couldn't get animation key indices")
        return nums[0], nums[1:]

    async def _init_local_api(self) -> None:
        lock = getattr(self, "_twitty_init_lock", None)
        if lock is None:
            lock = self._twitty_init_lock = asyncio.Lock()
        async with lock:
            if not self._transaction:
                if self._cookie:
                    self._session.cookies.update(self._cookie)
                html = await self.get_home_html()
                html_str = str(html)
                if fh := _extract_ondemand_hash(html_str):
                    html._twitty_ondemand_js = await _cached_get_text(self._session, _ondemand_url(fh))
                elif xweb_js := await _fetch_xweb_tx_js(self._session, html_str):
                    html._twitty_ondemand_js = xweb_js
                self._transaction = _tx.TransactionGenerator(html)
            if not self._guest_token:
                cookies = await self.remove_cookies()
                try:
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
            if mt == "video":
                media.video_count += 1
            else:
                media.gif_count += 1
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


def _is_inline_status_link(src, raw_text: str, strip: list[str], q_url: str, q_id: str) -> bool:
    """Return True when `q_url` is embedded mid-body as an inline link rather than a trailing quote."""
    body = raw_text
    for s in strip:
        body = body.replace(s, "")
    body = body.strip()
    suffix = f"/status/{q_id}"
    for u in getattr(src, "urls", None) or ():
        short, exp = getattr(u, "url", None), getattr(u, "expanded_url", None)
        if not (short and exp):
            continue
        norm = _norm_x(exp).rstrip("/")
        if norm == q_url.rstrip("/") or norm.endswith(suffix):
            pos = body.find(short)
            if pos != -1 and body[pos + len(short) :].strip():
                return True
    return False


def _x_weighted_len(text: str) -> int:
    """Approximate X's weighted character count (CJK/fullwidth/emoji count as 2, others as 1)."""
    return sum(
        2 if (ord(ch) > 0x10FF and unicodedata.east_asian_width(ch) in ("W", "F")) or ord(ch) > 0xFFFF else 1
        for ch in text
    )


def _needs_hydration(text: str | None) -> bool:
    if not text:
        return False
    return (text.endswith("…") and _x_weighted_len(text) >= 220) or bool(_ARTICLE_URL_RE.match(text.strip()))


def _extract_edit_root_id(t) -> str | None:
    """Return initial tweet ID only when edit_control explicitly includes `t.id` (prevents nested-tweet leakage)."""
    tid = str(getattr(t, "id", "") or "")
    if not tid:
        return None

    def _from_ids(ids) -> str | None:
        if not ids:
            return None
        norm = [str(x) for x in ids]
        return norm[0] if tid in norm else None

    if (ec := getattr(t, "edit_control", None)) is not None:
        if root := _from_ids(getattr(ec, "tweet_ids", None)):
            return root

    raw = getattr(t, "_raw", None)
    if not isinstance(raw, dict):
        return None
    # GraphQL tweet_detail layout (including TweetWithVisibilityResults wrapper)
    res = (((raw.get("content") or {}).get("itemContent") or {}).get("tweet_results") or {}).get("result")
    if isinstance(res, dict) and isinstance(res.get("tweet"), dict):
        res = res["tweet"]
    ec_d = res.get("edit_control") if isinstance(res, dict) else raw.get("edit_control")
    if isinstance(ec_d, dict):
        init = ec_d.get("edit_control_initial") or ec_d
        if isinstance(init, dict) and (root := _from_ids(init.get("edit_tweet_ids"))):
            return root
    # v1.1 notifications ext.editControl layout (camelCase)
    ext_ec = (((raw.get("ext") or {}).get("editControl") or {}).get("r") or {}).get("ok")
    if isinstance(ext_ec, dict):
        init = ext_ec.get("initial") or ext_ec
        if isinstance(init, dict) and (root := _from_ids(init.get("editTweetIds"))):
            return root
    return None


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
    raw_body = getattr(src, "text", None) or getattr(src, "rawContent", "") or ""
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
            q_url = _norm_x(getattr(q, "url", None) or f"https://x.com/{q_author.username}/status/{q.id}")
            if _is_inline_status_link(src, raw_body, strip, q_url, str(q.id)):
                q, q_author, q_url = None, None, None
            else:
                q_media, q_strip = _parse_media(q)
                q_text = _clean_text(q, getattr(q, "text", None) or getattr(q, "rawContent", "") or "", q_strip)
        except Exception:
            q, q_author, q_text, q_url, q_media = None, None, None, None, Media()

    author = _parse_user(t.author)
    dt = (t.created_on if t.created_on.tzinfo else t.created_on.replace(tzinfo=UTC)).astimezone(UTC)
    return Tweet(
        str(t.id),
        _clean_text(src, raw_body, strip, quoted_url=q_url),
        author, dt.isoformat(),
        _norm_x(getattr(t, "url", None) or f"https://x.com/{author.username}/status/{t.id}"),
        is_rt, bool(q) and not is_rt, rt_author, rt_url, q_text, q_author, q_url, q_media, media, dt.timestamp(),
        None if is_rt else _extract_edit_root_id(t),
    )


class TwitterClient:
    """Single authenticated tweety-ns session + async API facade."""

    def __init__(self, name: str, auth_token: str, sessions_dir: Path, ct0: str = ""):
        from tweety import TwitterAsync

        apply_tweety_patches()
        self.name, self._token, self._ct0, self.connected = validate_name(name, "account name"), auth_token.strip(), ct0.strip(), False
        sessions_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(sessions_dir, 0o700)
        except OSError:
            pass
        self._path = _session_path(sessions_dir, self.name)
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
            raise TwitterError(f"account '{self.name}' failed to authenticate: {format_error(e)}") from e

    @property
    def username(self) -> str | None:
        me = getattr(self._app, "me", None) or getattr(self._app, "user", None)
        return getattr(me, "username", None) if me is not None else None

    def reset_transaction(self) -> None:
        """Invalidate cached transaction generator so the next request re-bootstraps X keys."""
        _TX_ASSET_CACHE.clear()
        if req := getattr(self._app, "request", None):
            req._transaction = None

    async def reset_session(self) -> None:
        """Invalidate transaction keys and recycle tweety's httpx.AsyncClient connection pool."""
        self.reset_transaction()
        req = getattr(self._app, "request", None)
        if req is None:
            return
        lock = getattr(req, "_twitty_init_lock", None)
        if lock is None:
            lock = req._twitty_init_lock = asyncio.Lock()
        async with lock:
            old = getattr(req, "_session", None)
            if old is None:
                return
            import httpx

            req._session = httpx.AsyncClient(
                headers=dict(old.headers),
                cookies=old.cookies,
                http2=True,
                timeout=old.timeout,
                follow_redirects=old.follow_redirects,
            )
        try:
            await old.aclose()
        except Exception:
            pass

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

    async def hydrate_long_tweet(self, tweet: Tweet, *, check_edit: bool = False) -> Tweet:
        """Fetch full note_tweet / X Article text (and edit_control root ID when within X's edit window)."""
        need_main = _needs_hydration(tweet.text) or (check_edit and not tweet.is_retweet and tweet.root_id is None)
        need_quote = _needs_hydration(tweet.quoted_text)
        if not (need_main or need_quote):
            return tweet

        if need_main:
            main_id = tweet.canonical_url.rstrip("/").rsplit("/", 1)[-1]
            try:
                full = _parse_tweet(await self.call("tweet_detail", main_id))
                if not tweet.is_retweet and full.root_id:
                    tweet.root_id = full.root_id
                if len(full.text) > len(tweet.text):
                    tweet.text = full.text
                if full.quoted_text and len(full.quoted_text) > len(tweet.quoted_text or ""):
                    tweet.quoted_text = full.quoted_text
                    need_quote = False
            except Exception:
                log.debug("failed to hydrate long tweet %s", main_id)

        if need_quote and tweet.quoted_url:
            q_id = tweet.quoted_url.rstrip("/").rsplit("/", 1)[-1]
            try:
                q_full = _parse_tweet(await self.call("tweet_detail", q_id))
                if len(q_full.text) > len(tweet.quoted_text or ""):
                    tweet.quoted_text = q_full.text
            except Exception:
                log.debug("failed to hydrate long quoted tweet %s", q_id)

        return tweet


class AccountManager:
    """Concurrent session pool with per-account locks."""

    def __init__(self, store: Store, data_dir: Path):
        self.store, self.sessions_dir = store, Path(data_dir) / "sessions"
        self._clients: dict[str, TwitterClient] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def load_all(self) -> list[str]:
        rows = list(self.store.conn.execute("SELECT name, auth_token, ct0 FROM account WHERE enabled = 1"))

        async def _one(r) -> None:
            for attempt in range(1, 4):
                try:
                    await self.connect_session(r["name"], r["auth_token"], r["ct0"] or "")
                    return
                except Exception as exc:
                    if attempt >= 3:
                        log.exception("account '%s' failed to load after 3 attempts, skipping", r["name"])
                        return
                    log.warning("account '%s' load failed (%d/3): %s (retrying in %ds)", r["name"], attempt, format_error(exc), 2 * attempt)
                    await asyncio.sleep(2.0 * attempt)

        if rows:
            await asyncio.gather(*(_one(r) for r in rows))
        return list(self._clients)

    async def connect_session(self, name: str, auth_token: str, ct0: str = "", *, replace: bool = False) -> TwitterClient:
        clean = validate_name(name, "account name")
        async with self._locks.setdefault(clean, asyncio.Lock()):
            if not replace and clean in self._clients:
                return self._clients[clean]
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            sess_path = _session_path(self.sessions_dir, clean)
            backup = sess_path.read_bytes() if (replace and sess_path.exists()) else None
            if replace and sess_path.exists():
                sess_path.unlink()
            try:
                c = TwitterClient(clean, auth_token, self.sessions_dir, ct0=ct0)
                await c.connect()
            except Exception:
                if backup is not None:
                    sess_path.write_bytes(backup)
                    try:
                        os.chmod(sess_path, 0o600)
                    except OSError:
                        pass
                raise
            self._clients[clean] = c
            return c

    async def remove_session(self, name: str, *, purge_file: bool = False) -> None:
        clean = validate_name(name, "account name")
        async with self._locks.setdefault(clean, asyncio.Lock()):
            self._clients.pop(clean, None)
            if purge_file and self.sessions_dir.exists():
                p = _session_path(self.sessions_dir, clean)
                if p.exists():
                    p.unlink()

    def get(self, name: str) -> TwitterClient:
        if c := self._clients.get(name):
            return c
        raise TwitterError(f"account '{name}' has no active session (is it logged in / enabled?)")

    @property
    def names(self) -> list[str]:
        return list(self._clients)
