"""SQLite WAL storage with transactional write-through caches and restart-safe dedup state."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS account (name TEXT PRIMARY KEY, auth_token TEXT NOT NULL, "
    "ct0 TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, "
    "added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')));"
    "CREATE TABLE IF NOT EXISTS channel (name TEXT PRIMARY KEY, kind TEXT NOT NULL, "
    "config_json TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1, "
    "added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')));"
    "CREATE TABLE IF NOT EXISTS subscription (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "source_type TEXT NOT NULL DEFAULT 'notifications', target TEXT NOT NULL, "
    "account_name TEXT NOT NULL, channel_name TEXT NOT NULL, dest_json TEXT NOT NULL DEFAULT '{}', "
    "filters_json TEXT NOT NULL DEFAULT 'null', enabled INTEGER NOT NULL DEFAULT 1, "
    "added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
    "UNIQUE (source_type, target, channel_name, dest_json));"
    "CREATE TABLE IF NOT EXISTS watermark (target TEXT NOT NULL, account_name TEXT NOT NULL, "
    "latest_tweet TEXT NOT NULL, PRIMARY KEY (target, account_name));"
    "CREATE TABLE IF NOT EXISTS seen_tweet (tweet_id TEXT PRIMARY KEY, seen_at INTEGER NOT NULL);"
    "CREATE INDEX IF NOT EXISTS idx_seen_tweet_at ON seen_tweet(seen_at DESC);"
    "CREATE TABLE IF NOT EXISTS delivered_message ("
    "channel_name TEXT NOT NULL, dest_key TEXT NOT NULL, root_tweet_id TEXT NOT NULL, "
    "message_id TEXT NOT NULL, mode TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL, "
    "PRIMARY KEY (channel_name, dest_key, root_tweet_id));"
    "CREATE INDEX IF NOT EXISTS idx_delivered_updated ON delivered_message(updated_at DESC);"
)

_DELIVERY_TTL_NS = 48 * 3600 * 1_000_000_000
_DELIVERY_MAX_ROWS = 5000
_DELIVERY_PRUNE_INTERVAL = 3600.0


def setup_logger(name: str = "twitty", level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(h)
        logger.setLevel(level)
        logger.propagate = False
    return logger


def validate_name(name: str, label: str = "name") -> str:
    clean = str(name).strip()
    if not _NAME_RE.match(clean):
        raise ValueError(f"invalid {label} '{name}': use 1-64 alphanumeric, '.', '_', or '-' characters")
    return clean


def norm_target(target: str) -> str:
    return target.strip().lstrip("@").lower()


def format_error(exc: BaseException) -> str:
    """Format exceptions so empty-message timeouts (e.g. httpx.ReadTimeout/PoolTimeout) keep their type name."""
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


@dataclass(slots=True)
class Subscription:
    id: int
    source_type: str
    target: str
    account_name: str
    channel_name: str
    dest: dict
    filters: dict | None
    enabled: bool


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class Store:
    """WAL SQLite store with atomic write-through caches for subscriptions, watermarks, and seen IDs."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._subs: list[Subscription] = []
        self._watermarks: dict[tuple[str, str], str] = {}
        self._last_delivery_prune: float = 0.0

    def __enter__(self) -> Store:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        if self.path != ":memory:":
            p = Path(self.path)
            p.parent.mkdir(parents=True, exist_ok=True)
            _chmod(p.parent, 0o700)
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;" + _SCHEMA)
        if "ct0" not in {r["name"] for r in conn.execute("PRAGMA table_info(account)")}:
            conn.execute("ALTER TABLE account ADD COLUMN ct0 TEXT NOT NULL DEFAULT ''")
        conn.commit()
        if self.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                f = Path(f"{self.path}{suffix}")
                if f.exists():
                    _chmod(f, 0o600)
        self._conn = conn
        self._subs = [
            Subscription(
                r["id"], r["source_type"], r["target"], r["account_name"], r["channel_name"],
                json.loads(r["dest_json"] or "{}"), json.loads(r["filters_json"] or "null"), bool(r["enabled"]),
            )
            for r in conn.execute("SELECT * FROM subscription ORDER BY id")
        ]
        self._watermarks = {
            (r["target"], r["account_name"]): r["latest_tweet"]
            for r in conn.execute("SELECT target, account_name, latest_tweet FROM watermark")
        }
        self.prune_deliveries()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._subs.clear()
        self._watermarks.clear()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store is not open")
        return self._conn

    def _run(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.conn:
            return self.conn.execute(sql, params)

    # --- accounts ---

    def account_get(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT name, auth_token, ct0, enabled FROM account WHERE name = ?", (name,)).fetchone()

    def account_upsert(self, name: str, auth_token: str, ct0: str = "") -> None:
        clean = validate_name(name, "account name")
        self._run(
            "INSERT INTO account (name, auth_token, ct0, enabled) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(name) DO UPDATE SET auth_token=excluded.auth_token, ct0=excluded.ct0, enabled=1",
            (clean, auth_token, ct0),
        )

    def account_disable(self, name: str) -> None:
        self._run("UPDATE account SET enabled = 0 WHERE name = ?", (name,))

    def account_delete(self, name: str) -> None:
        self._run("DELETE FROM account WHERE name = ?", (name,))

    def account_list(self, *, active_names: set[str] | None = None) -> list[dict]:
        active = active_names or set()
        return [
            {"name": r["name"], "enabled": bool(r["enabled"]), "has_ct0": bool(r["has_ct0"]), "active": r["name"] in active}
            for r in self.conn.execute("SELECT name, enabled, length(ct0) > 0 AS has_ct0 FROM account ORDER BY name")
        ]

    # --- channels ---

    def channel_get(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT name, kind, config_json, enabled FROM channel WHERE name = ?", (name,)).fetchone()

    def channel_add(self, name: str, kind: str, config: dict) -> None:
        clean = validate_name(name, "channel name")
        if not isinstance(config, dict):
            raise ValueError("channel config must be a JSON object")
        self._run(
            "INSERT INTO channel (name, kind, config_json, enabled) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, config_json=excluded.config_json, enabled=1",
            (clean, kind, json.dumps(config, ensure_ascii=False)),
        )

    def channel_del(self, name: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM channel WHERE name = ?", (name,))
            self.conn.execute("DELETE FROM subscription WHERE channel_name = ?", (name,))
            self.conn.execute("DELETE FROM delivered_message WHERE channel_name = ?", (name,))
        self._subs = [s for s in self._subs if s.channel_name != name]

    def channel_enable(self, name: str, enabled: bool) -> None:
        self._run("UPDATE channel SET enabled = ? WHERE name = ?", (int(enabled), name))

    def channel_list(self) -> list[dict]:
        return [
            {"name": r["name"], "kind": r["kind"], "enabled": bool(r["enabled"])}
            for r in self.conn.execute("SELECT name, kind, enabled FROM channel ORDER BY name")
        ]

    # --- subscriptions, watermarks & persistent seen IDs ---

    def sub_exists(
        self, *, target: str, channel_name: str, dest: dict | None = None, source_type: str = "notifications"
    ) -> bool:
        clean, dest_s = norm_target(target), json.dumps(dict(dest or {}), ensure_ascii=False)
        return any(
            s.source_type == source_type
            and s.target == clean
            and s.channel_name == channel_name
            and json.dumps(s.dest, ensure_ascii=False) == dest_s
            for s in self._subs
        )

    def sub_add(
        self,
        *,
        target: str,
        account_name: str,
        channel_name: str,
        dest: dict | None = None,
        source_type: str = "notifications",
        seed_watermark: bool = False,
    ) -> int:
        clean, dest_d = norm_target(target), dict(dest or {})
        now_iso = datetime.now(UTC).isoformat() if seed_watermark else None
        had_enabled = any(s.target == clean and s.account_name == account_name and s.enabled for s in self._subs)
        should_seed = bool(now_iso and not had_enabled)
        try:
            with self.conn:
                cur = self.conn.execute(
                    "INSERT INTO subscription (source_type, target, account_name, channel_name, dest_json) VALUES (?, ?, ?, ?, ?)",
                    (source_type, clean, account_name, channel_name, json.dumps(dest_d, ensure_ascii=False)),
                )
                sub_id = int(cur.lastrowid)
                if should_seed:
                    self.conn.execute(
                        "INSERT INTO watermark (target, account_name, latest_tweet) VALUES (?, ?, ?) "
                        "ON CONFLICT(target, account_name) DO UPDATE SET latest_tweet = excluded.latest_tweet",
                        (clean, account_name, now_iso),
                    )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"already subscribed to @{clean} on channel '{channel_name}'") from exc
        if should_seed and now_iso is not None:
            self._watermarks[(clean, account_name)] = now_iso
        self._subs.append(Subscription(sub_id, source_type, clean, account_name, channel_name, dest_d, None, True))
        return sub_id

    def sub_remove_by(
        self, *, target: str, channel_name: str, channel_id: str | None = None, thread_id: str | None = None
    ) -> int:
        clean = norm_target(target)
        ids = [
            s.id for s in self._subs
            if s.channel_name == channel_name and s.target == clean
            and (channel_id is None or s.dest.get("channel_id") == str(channel_id))
            and (thread_id is None or str(s.dest.get("thread_id") or "") == str(thread_id))
        ]
        if not ids:
            return 0
        with self.conn:
            self.conn.executemany("DELETE FROM subscription WHERE id = ?", [(i,) for i in ids])
        drop = set(ids)
        self._subs = [s for s in self._subs if s.id not in drop]
        return len(ids)

    def sub_list(self, *, channel_name: str | None = None, enabled_only: bool = False) -> list[Subscription]:
        return [
            Subscription(
                s.id, s.source_type, s.target, s.account_name, s.channel_name,
                dict(s.dest), dict(s.filters) if s.filters is not None else None, s.enabled,
            )
            for s in self._subs
            if (channel_name is None or s.channel_name == channel_name) and (not enabled_only or s.enabled)
        ]

    def get_watermark(self, target: str, account_name: str) -> str | None:
        return self._watermarks.get((norm_target(target), account_name))

    def set_watermark(self, target: str, account_name: str, latest: str) -> None:
        self.set_watermarks([(target, account_name, latest)])

    def set_watermarks(
        self, updates: list[tuple[str, str, str]], *, seen_ids: list[str] | None = None, max_seen: int = 5000
    ) -> None:
        """Atomically persist watermark cursors and newly emitted tweet IDs in one transaction."""
        if not updates and not seen_ids:
            return
        wm_rows = [(norm_target(t), a, ts) for t, a, ts in updates]
        now_ns = time.time_ns()
        with self.conn:
            if wm_rows:
                self.conn.executemany(
                    "INSERT INTO watermark (target, account_name, latest_tweet) VALUES (?, ?, ?) "
                    "ON CONFLICT(target, account_name) DO UPDATE SET latest_tweet = excluded.latest_tweet",
                    wm_rows,
                )
            if seen_ids:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO seen_tweet (tweet_id, seen_at) VALUES (?, ?)",
                    [(tid, now_ns + i) for i, tid in enumerate(seen_ids)],
                )
                if max_seen <= 0:
                    self.conn.execute("DELETE FROM seen_tweet")
                else:
                    self.conn.execute(
                        "DELETE FROM seen_tweet WHERE seen_at < COALESCE("
                        "(SELECT seen_at FROM seen_tweet ORDER BY seen_at DESC LIMIT 1 OFFSET ?), -1)",
                        (max_seen - 1,),
                    )
        for t, a, ts in wm_rows:
            self._watermarks[(t, a)] = ts

    def load_seen_ids(self, limit: int = 5000) -> list[str]:
        """Return persisted tweet IDs ordered oldest -> newest for Deduplicator warm-start."""
        rows = list(
            self.conn.execute("SELECT tweet_id FROM seen_tweet ORDER BY seen_at DESC LIMIT ?", (limit,))
        )
        return [r["tweet_id"] for r in reversed(rows)]

    # --- delivered message mapping (for in-place tweet edit updates) ---

    def delivery_get(self, channel_name: str, dest_key: str, root_tweet_id: str) -> tuple[str, str] | None:
        row = self.conn.execute(
            "SELECT message_id, mode FROM delivered_message WHERE channel_name = ? AND dest_key = ? AND root_tweet_id = ?",
            (channel_name, dest_key, root_tweet_id),
        ).fetchone()
        return (row["message_id"], row["mode"]) if row is not None else None

    def delivery_save(
        self,
        channel_name: str,
        dest_key: str,
        root_tweet_id: str,
        message_id: str,
        *,
        mode: str = "",
        ttl_ns: int = _DELIVERY_TTL_NS,
        max_rows: int = _DELIVERY_MAX_ROWS,
        prune_interval: float = _DELIVERY_PRUNE_INTERVAL,
    ) -> None:
        now_ns, now_mono = time.time_ns(), time.monotonic()
        should_prune = (now_mono - self._last_delivery_prune) >= prune_interval
        with self.conn:
            self.conn.execute(
                "INSERT INTO delivered_message (channel_name, dest_key, root_tweet_id, message_id, mode, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(channel_name, dest_key, root_tweet_id) DO UPDATE SET "
                "message_id = excluded.message_id, mode = excluded.mode, updated_at = excluded.updated_at",
                (channel_name, dest_key, root_tweet_id, message_id, mode, now_ns),
            )
            if should_prune:
                self._prune_deliveries_in_tx(now_ns, ttl_ns=ttl_ns, max_rows=max_rows)
        if should_prune:
            self._last_delivery_prune = now_mono

    def prune_deliveries(self, *, ttl_ns: int = _DELIVERY_TTL_NS, max_rows: int = _DELIVERY_MAX_ROWS) -> None:
        with self.conn:
            self._prune_deliveries_in_tx(time.time_ns(), ttl_ns=ttl_ns, max_rows=max_rows)
        self._last_delivery_prune = time.monotonic()

    def _prune_deliveries_in_tx(self, now_ns: int, *, ttl_ns: int, max_rows: int) -> None:
        self.conn.execute("DELETE FROM delivered_message WHERE updated_at < ?", (now_ns - ttl_ns,))
        if max_rows <= 0:
            self.conn.execute("DELETE FROM delivered_message")
        else:
            self.conn.execute(
                "DELETE FROM delivered_message WHERE rowid NOT IN "
                "(SELECT rowid FROM delivered_message ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
                (max_rows,),
            )
