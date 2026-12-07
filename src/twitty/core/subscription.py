"""Subscription and per-target watermark persistence."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from ..db.database import Database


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

    @staticmethod
    def from_row(row) -> Subscription:
        return Subscription(
            id=row["id"],
            source_type=row["source_type"],
            target=row["target"],
            account_name=row["account_name"],
            channel_name=row["channel_name"],
            dest=json.loads(row["dest_json"] or "{}"),
            filters=json.loads(row["filters_json"] or "null"),
            enabled=bool(row["enabled"]),
        )


def _norm_target(target: str) -> str:
    return target.strip().lstrip("@").lower()


class SubscriptionStore:
    def __init__(self, db: Database):
        self.db = db

    async def add(
        self,
        *,
        target: str,
        account_name: str,
        channel_name: str,
        dest: dict | None = None,
        source_type: str = "notifications",
    ) -> int:
        dest_json = json.dumps(dest or {}, ensure_ascii=False)
        clean_target = _norm_target(target)
        try:
            await self.db.write(
                "INSERT INTO subscription (source_type, target, account_name, channel_name, dest_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (source_type, clean_target, account_name, channel_name, dest_json),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                f"already subscribed to @{clean_target} on channel '{channel_name}'"
            ) from exc
        row = await self.db.execute_fetchone(
            "SELECT id FROM subscription WHERE source_type = ? AND target = ? AND channel_name = ? AND dest_json = ?",
            (source_type, clean_target, channel_name, dest_json),
        )
        return row["id"]

    async def remove(self, sub_id: int) -> None:
        await self.db.write("DELETE FROM subscription WHERE id = ?", (sub_id,))

    async def remove_by(
        self, *, target: str, channel_name: str, channel_id: str | None = None
    ) -> int:
        """Remove subscription(s) matching a target on a channel instance."""
        clean_target = _norm_target(target)
        subs = await self.list_all(channel_name=channel_name)
        removed = 0
        for s in subs:
            if s.target != clean_target:
                continue
            if channel_id is not None and s.dest.get("channel_id") != str(channel_id):
                continue
            await self.remove(s.id)
            removed += 1
        return removed

    async def list_all(
        self, *, channel_name: str | None = None, enabled_only: bool = False
    ) -> list[Subscription]:
        sql = "SELECT * FROM subscription"
        conds: list[str] = []
        params: list = []
        if channel_name:
            conds.append("channel_name = ?")
            params.append(channel_name)
        if enabled_only:
            conds.append("enabled = 1")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        rows = await self.db.execute_fetchall(sql, tuple(params))
        return [Subscription.from_row(r) for r in rows]

    # --- watermark (dedup cursor per target) ---

    async def get_watermark(self, target: str, account_name: str) -> str | None:
        row = await self.db.execute_fetchone(
            "SELECT latest_tweet FROM watermark WHERE target = ? AND account_name = ?",
            (_norm_target(target), account_name),
        )
        return row["latest_tweet"] if row else None

    async def set_watermark(self, target: str, account_name: str, latest: str) -> None:
        await self.db.write(
            "INSERT INTO watermark (target, account_name, latest_tweet) VALUES (?, ?, ?) "
            "ON CONFLICT(target, account_name) DO UPDATE SET latest_tweet = excluded.latest_tweet",
            (_norm_target(target), account_name, latest),
        )
