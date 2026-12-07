from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from twitty.core.store import (
    account_delete,
    account_disable,
    account_list,
    account_upsert,
    channel_add,
    channel_del,
    channel_enable,
    channel_list,
)
from twitty.core.subscription import SubscriptionStore
from twitty.db.database import Database


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "t.db")
    await database.init()
    yield database
    await database.close()


@pytest.fixture
def store(db: Database):
    return SubscriptionStore(db)


class TestDatabase:
    async def test_wal_and_owner_only_permissions(self, tmp_path: Path):
        db_file = tmp_path / "secure.db"
        database = Database(db_file)
        await database.init()
        try:
            row = await database.execute_fetchone("PRAGMA journal_mode")
            assert row[0].lower() == "wal"
            assert stat.S_IMODE(os.stat(db_file).st_mode) == 0o600
        finally:
            await database.close()

    async def test_writer_survives_sql_error(self, db: Database):
        with pytest.raises(sqlite3.OperationalError):
            await db.write("INSERT INTO nonexistent_table VALUES (1)")
        # Subsequent write must succeed rather than hanging on a dead writer
        await account_upsert(db, "main", "tok123", "ct0val")
        rows = await account_list(db)
        assert [r["name"] for r in rows] == ["main"]

    async def test_legacy_account_table_migrates_ct0(self, tmp_path: Path):
        db_file = tmp_path / "legacy.db"
        con = sqlite3.connect(db_file)
        con.execute(
            "CREATE TABLE account (name TEXT PRIMARY KEY, auth_token TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)"
        )
        con.execute("INSERT INTO account (name, auth_token) VALUES ('old', 'tok')")
        con.commit()
        con.close()

        database = Database(db_file)
        await database.init()
        try:
            rows = await account_list(database)
            assert rows == [
                {"name": "old", "enabled": True, "has_ct0": False, "active": False}
            ]
        finally:
            await database.close()


class TestSubscriptionStore:
    async def test_add_normalizes_and_rejects_duplicate(self, store: SubscriptionStore):
        sub_id = await store.add(
            target=" @Alice ",
            account_name="main",
            channel_name="dc",
            dest={"channel_id": "1"},
        )
        subs = await store.list_all()
        assert len(subs) == 1
        assert subs[0].id == sub_id
        assert subs[0].target == "alice"

        with pytest.raises(ValueError, match="already subscribed"):
            await store.add(
                target="alice",
                account_name="main",
                channel_name="dc",
                dest={"channel_id": "1"},
            )
        # Store remains writable after rejected duplicate
        sub_id2 = await store.add(
            target="alice",
            account_name="main",
            channel_name="dc",
            dest={"channel_id": "2"},
        )
        assert sub_id2 != sub_id

    async def test_remove_by_channel_id_and_all(self, store: SubscriptionStore):
        await store.add(
            target="a", account_name="m", channel_name="dc", dest={"channel_id": "1"}
        )
        await store.add(
            target="a", account_name="m", channel_name="dc", dest={"channel_id": "2"}
        )
        assert await store.remove_by(target="@A", channel_name="dc", channel_id="1") == 1
        assert len(await store.list_all()) == 1
        assert await store.remove_by(target="a", channel_name="dc") == 1
        assert await store.list_all() == []

    async def test_watermark_roundtrip(self, store: SubscriptionStore):
        assert await store.get_watermark("a", "m") is None
        await store.set_watermark("@a", "m", "2026-01-01T00:00:00+00:00")
        await store.set_watermark("A", "m", "2026-01-02T00:00:00+00:00")
        assert await store.get_watermark("a", "m") == "2026-01-02T00:00:00+00:00"


class TestAccountAndChannelStore:
    async def test_account_ops_redact_secrets(self, db: Database):
        await account_upsert(db, "main", "secret_token", "secret_ct0")
        await account_upsert(db, "alt", "secret_token_2")
        rows = {a["name"]: a for a in await account_list(db, active_names={"main"})}
        assert rows["main"] == {
            "name": "main",
            "enabled": True,
            "has_ct0": True,
            "active": True,
        }
        assert rows["alt"] == {
            "name": "alt",
            "enabled": True,
            "has_ct0": False,
            "active": False,
        }
        assert "auth_token" not in rows["main"]
        assert "ct0" not in rows["main"]

        await account_disable(db, "main")
        rows = {a["name"]: a for a in await account_list(db)}
        assert rows["main"]["enabled"] is False

        await account_delete(db, "alt")
        assert [a["name"] for a in await account_list(db)] == ["main"]

    async def test_channel_ops_redact_config_and_cascade(
        self, db: Database, store: SubscriptionStore
    ):
        await channel_add(db, "dc1", "discord", {"token": "super-secret"})
        await channel_add(db, "dc2", "discord", {})
        await channel_enable(db, "dc1", False)

        channels = {c["name"]: c for c in await channel_list(db)}
        assert channels["dc1"] == {"name": "dc1", "kind": "discord", "enabled": False}
        assert "config" not in channels["dc1"]

        # Re-adding an existing disabled channel re-enables it
        await channel_add(db, "dc1", "discord", {"token": "updated"})
        channels = {c["name"]: c for c in await channel_list(db)}
        assert channels["dc1"]["enabled"] is True

        # Deleting a channel cascades its subscriptions
        await store.add(
            target="alice", account_name="main", channel_name="dc1", dest={"channel_id": "1"}
        )
        await channel_del(db, "dc1")
        assert [c["name"] for c in await channel_list(db)] == ["dc2"]
        assert await store.list_all(channel_name="dc1") == []
