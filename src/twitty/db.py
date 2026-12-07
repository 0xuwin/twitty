"""SQLite WAL storage with transactional write-through in-memory caches."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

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
)


def norm_target(target: str) -> str:
    return target.strip().lstrip("@").lower()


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
    """WAL SQLite store with atomic write-through caches for subscriptions and watermarks."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._subs: list[Subscription] = []
        self._watermarks: dict[tuple[str, str], str] = {}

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
        if self.path != ":memory:" and Path(self.path).exists():
            _chmod(Path(self.path), 0o600)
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

    def account_get(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT name, auth_token, ct0, enabled FROM account WHERE name = ?", (name,)).fetchone()

    def account_upsert(self, name: str, auth_token: str, ct0: str = "") -> None:
        self._run(
            "INSERT INTO account (name, auth_token, ct0, enabled) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(name) DO UPDATE SET auth_token=excluded.auth_token, ct0=excluded.ct0, enabled=1",
            (name, auth_token, ct0),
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

    def channel_get(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT name, kind, config_json, enabled FROM channel WHERE name = ?", (name,)).fetchone()

    def channel_add(self, name: str, kind: str, config: dict) -> None:
        self._run(
            "INSERT INTO channel (name, kind, config_json, enabled) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, config_json=excluded.config_json, enabled=1",
            (name, kind, json.dumps(config, ensure_ascii=False)),
        )

    def channel_del(self, name: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM channel WHERE name = ?", (name,))
            self.conn.execute("DELETE FROM subscription WHERE channel_name = ?", (name,))
        self._subs = [s for s in self._subs if s.channel_name != name]

    def channel_enable(self, name: str, enabled: bool) -> None:
        self._run("UPDATE channel SET enabled = ? WHERE name = ?", (int(enabled), name))

    def channel_list(self) -> list[dict]:
        return [
            {"name": r["name"], "kind": r["kind"], "enabled": bool(r["enabled"])}
            for r in self.conn.execute("SELECT name, kind, enabled FROM channel ORDER BY name")
        ]

    def sub_add(
        self, *, target: str, account_name: str, channel_name: str, dest: dict | None = None, source_type: str = "notifications"
    ) -> int:
        clean, dest_d = norm_target(target), dict(dest or {})
        try:
            cur = self._run(
                "INSERT INTO subscription (source_type, target, account_name, channel_name, dest_json) VALUES (?, ?, ?, ?, ?)",
                (source_type, clean, account_name, channel_name, json.dumps(dest_d, ensure_ascii=False)),
            )
            sub_id = int(cur.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"already subscribed to @{clean} on channel '{channel_name}'") from exc
        self._subs.append(Subscription(sub_id, source_type, clean, account_name, channel_name, dest_d, None, True))
        return sub_id

    def sub_remove_by(self, *, target: str, channel_name: str, channel_id: str | None = None) -> int:
        clean = norm_target(target)
        ids = [
            s.id for s in self._subs
            if s.channel_name == channel_name and s.target == clean
            and (channel_id is None or s.dest.get("channel_id") == str(channel_id))
        ]
        if not ids:
            return 0
        with self.conn:
            self.conn.executemany("DELETE FROM subscription WHERE id = ?", [(i,) for i in ids])
        drop = set(ids)
        self._subs = [s for s in self._subs if s.id not in drop]
        return len(ids)

    def sub_list(self, *, channel_name: str | None = None, enabled_only: bool = False) -> list[Subscription]:
        if channel_name is None and not enabled_only:
            return list(self._subs)
        return [
            s for s in self._subs
            if (channel_name is None or s.channel_name == channel_name) and (not enabled_only or s.enabled)
        ]

    def get_watermark(self, target: str, account_name: str) -> str | None:
        return self._watermarks.get((norm_target(target), account_name))

    def set_watermark(self, target: str, account_name: str, latest: str) -> None:
        self.set_watermarks([(target, account_name, latest)])

    def set_watermarks(self, updates: list[tuple[str, str, str]]) -> None:
        if not updates:
            return
        rows = [(norm_target(t), a, ts) for t, a, ts in updates]
        with self.conn:
            self.conn.executemany(
                "INSERT INTO watermark (target, account_name, latest_tweet) VALUES (?, ?, ?) "
                "ON CONFLICT(target, account_name) DO UPDATE SET latest_tweet = excluded.latest_tweet",
                rows,
            )
        for t, a, ts in rows:
            self._watermarks[(t, a)] = ts
