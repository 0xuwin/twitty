"""Account and channel persistence helpers shared by CLI and Supervisor."""

from __future__ import annotations

import json

from ..db.database import Database

# --- accounts ---


async def account_upsert(
    db: Database, name: str, auth_token: str, ct0: str = ""
) -> None:
    await db.write(
        "INSERT INTO account (name, auth_token, ct0, enabled) VALUES (?, ?, ?, 1) "
        "ON CONFLICT(name) DO UPDATE SET "
        "auth_token = excluded.auth_token, ct0 = excluded.ct0, enabled = 1",
        (name, auth_token, ct0),
    )


async def account_disable(db: Database, name: str) -> None:
    await db.write("UPDATE account SET enabled = 0 WHERE name = ?", (name,))


async def account_delete(db: Database, name: str) -> None:
    await db.write("DELETE FROM account WHERE name = ?", (name,))


async def account_list(
    db: Database, *, active_names: set[str] | None = None
) -> list[dict]:
    """List accounts without exposing credentials."""
    active = active_names or set()
    rows = await db.execute_fetchall(
        "SELECT name, enabled, length(ct0) > 0 AS has_ct0 FROM account ORDER BY name"
    )
    return [
        {
            "name": r["name"],
            "enabled": bool(r["enabled"]),
            "has_ct0": bool(r["has_ct0"]),
            "active": r["name"] in active,
        }
        for r in rows
    ]


# --- channels ---


async def channel_add(db: Database, name: str, kind: str, config: dict) -> None:
    await db.write(
        "INSERT INTO channel (name, kind, config_json, enabled) VALUES (?, ?, ?, 1) "
        "ON CONFLICT(name) DO UPDATE SET "
        "kind = excluded.kind, config_json = excluded.config_json, enabled = 1",
        (name, kind, json.dumps(config, ensure_ascii=False)),
    )


async def channel_del(db: Database, name: str) -> None:
    await db.write("DELETE FROM channel WHERE name = ?", (name,))
    await db.write("DELETE FROM subscription WHERE channel_name = ?", (name,))


async def channel_enable(db: Database, name: str, enabled: bool) -> None:
    await db.write(
        "UPDATE channel SET enabled = ? WHERE name = ?", (1 if enabled else 0, name)
    )


async def channel_list(db: Database) -> list[dict]:
    """List channels without exposing secret config payloads."""
    rows = await db.execute_fetchall(
        "SELECT name, kind, enabled FROM channel ORDER BY name"
    )
    return [
        {
            "name": r["name"],
            "kind": r["kind"],
            "enabled": bool(r["enabled"]),
        }
        for r in rows
    ]
