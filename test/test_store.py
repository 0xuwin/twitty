from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from twitty.db import Store


@pytest.fixture
def store(tmp_path: Path):
    st = Store(tmp_path / "t.db")
    st.open()
    yield st
    st.close()


class TestStoreDatabase:
    def test_wal_and_owner_only_permissions(self, tmp_path: Path):
        db_file = tmp_path / "secure.db"
        with Store(db_file) as st:
            row = st.conn.execute("PRAGMA journal_mode").fetchone()
            assert row[0].lower() == "wal"
            assert stat.S_IMODE(os.stat(db_file).st_mode) == 0o600

    def test_store_survives_sql_error_atomically(self, store: Store):
        with pytest.raises(sqlite3.OperationalError):
            store._run("INSERT INTO nonexistent_table VALUES (1)")
        store.account_upsert("main", "tok123", "ct0val")
        assert [r["name"] for r in store.account_list()] == ["main"]

    def test_legacy_account_table_migrates_ct0(self, tmp_path: Path):
        db_file = tmp_path / "legacy.db"
        con = sqlite3.connect(db_file)
        con.execute("CREATE TABLE account (name TEXT PRIMARY KEY, auth_token TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)")
        con.execute("INSERT INTO account (name, auth_token) VALUES ('old', 'tok')")
        con.commit()
        con.close()
        with Store(db_file) as st:
            assert st.account_list() == [{"name": "old", "enabled": True, "has_ct0": False, "active": False}]


class TestSubscriptionsAndWatermarks:
    def test_add_normalizes_and_rejects_duplicate_without_polluting_cache(self, store: Store):
        sub_id = store.sub_add(target=" @Alice ", account_name="main", channel_name="dc", dest={"channel_id": "1"})
        subs = store.sub_list()
        assert len(subs) == 1 and subs[0].id == sub_id and subs[0].target == "alice"

        with pytest.raises(ValueError, match="already subscribed"):
            store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "1"})
        assert len(store.sub_list()) == 1

        sub_id2 = store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "2"})
        assert sub_id2 != sub_id and len(store.sub_list()) == 2

    def test_remove_by_channel_id_and_all(self, store: Store):
        store.sub_add(target="a", account_name="m", channel_name="dc", dest={"channel_id": "1"})
        store.sub_add(target="a", account_name="m", channel_name="dc", dest={"channel_id": "2"})
        assert store.sub_remove_by(target="@A", channel_name="dc", channel_id="1") == 1
        assert len(store.sub_list()) == 1
        assert store.sub_remove_by(target="a", channel_name="dc") == 1
        assert store.sub_list() == []

    def test_watermark_roundtrip_and_batch_persistence(self, tmp_path: Path):
        db_file = tmp_path / "wm.db"
        with Store(db_file) as st:
            assert st.get_watermark("a", "m") is None
            st.set_watermark("@a", "m", "2026-01-01T00:00:00+00:00")
            st.set_watermarks([("A", "m", "2026-01-02T00:00:00+00:00"), ("b", "m", "2026-01-03T00:00:00+00:00")])
            assert st.get_watermark("a", "m") == "2026-01-02T00:00:00+00:00"
            assert st.get_watermark("b", "m") == "2026-01-03T00:00:00+00:00"
        # Re-opening reloads persisted watermarks into cache
        with Store(db_file) as st2:
            assert st2.get_watermark("a", "m") == "2026-01-02T00:00:00+00:00"
            assert st2.get_watermark("b", "m") == "2026-01-03T00:00:00+00:00"

    def test_seed_watermark_on_first_sub_and_seen_ids_persistence(self, tmp_path: Path):
        db_file = tmp_path / "seed.db"
        with Store(db_file) as st:
            st.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "1"}, seed_watermark=True)
            seeded = st.get_watermark("alice", "main")
            assert seeded is not None
            # Second channel subscribing to the same target must not overwrite existing watermark
            st.set_watermark("alice", "main", "2026-01-01T00:00:00+00:00|50")
            st.sub_add(target="alice", account_name="main", channel_name="tg", dest={"channel_id": "2"}, seed_watermark=True)
            assert st.get_watermark("alice", "main") == "2026-01-01T00:00:00+00:00|50"

            st.set_watermarks([], seen_ids=["10", "20", "30"], max_seen=2)
            assert st.load_seen_ids() == ["20", "30"]
            idx = st.conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_seen_tweet_at'").fetchone()
            assert idx is not None

            # Removing all subs and re-subscribing refreshes a stale watermark so historical tweets do not flood
            st.sub_remove_by(target="alice", channel_name="dc")
            st.sub_remove_by(target="alice", channel_name="tg")
            st.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "1"}, seed_watermark=True)
            assert st.get_watermark("alice", "main") != "2026-01-01T00:00:00+00:00|50"
        with Store(db_file) as st2:
            assert st2.load_seen_ids() == ["20", "30"]

    def test_validation_and_defensive_sub_list_copies(self, store: Store):
        with pytest.raises(ValueError, match="invalid account name"):
            store.account_upsert("../escape", "tok")
        with pytest.raises(ValueError, match="invalid channel name"):
            store.channel_add("bad/name", "telegram", {})
        with pytest.raises(ValueError, match="JSON object"):
            store.channel_add("tg", "telegram", ["not-a-dict"])  # type: ignore[arg-type]

        store.sub_add(target="alice", account_name="main", channel_name="dc", dest={"channel_id": "1"})
        copy = store.sub_list()[0]
        copy.dest["channel_id"] = "mutated"
        assert store.sub_list()[0].dest["channel_id"] == "1"


class TestAccountAndChannelStore:
    def test_account_ops_redact_secrets(self, store: Store):
        store.account_upsert("main", "secret_token", "secret_ct0")
        store.account_upsert("alt", "secret_token_2")
        rows = {a["name"]: a for a in store.account_list(active_names={"main"})}
        assert rows["main"] == {"name": "main", "enabled": True, "has_ct0": True, "active": True}
        assert rows["alt"] == {"name": "alt", "enabled": True, "has_ct0": False, "active": False}
        assert "auth_token" not in rows["main"] and "ct0" not in rows["main"]

        store.account_disable("main")
        assert {a["name"]: a for a in store.account_list()}["main"]["enabled"] is False
        store.account_delete("alt")
        assert [a["name"] for a in store.account_list()] == ["main"]

    def test_channel_ops_redact_config_and_cascade(self, store: Store):
        store.channel_add("dc1", "discord", {"token": "super-secret"})
        store.channel_add("dc2", "discord", {})
        store.channel_enable("dc1", False)
        channels = {c["name"]: c for c in store.channel_list()}
        assert channels["dc1"] == {"name": "dc1", "kind": "discord", "enabled": False}
        assert "config" not in channels["dc1"]

        store.channel_add("dc1", "discord", {"token": "updated"})
        assert {c["name"]: c for c in store.channel_list()}["dc1"]["enabled"] is True

        store.sub_add(target="alice", account_name="main", channel_name="dc1", dest={"channel_id": "1"})
        store.delivery_save("dc1", "1", "100", "msg-1", mode="text")
        store.channel_del("dc1")
        assert [c["name"] for c in store.channel_list()] == ["dc2"]
        assert store.sub_list(channel_name="dc1") == []
        assert store.delivery_get("dc1", "1", "100") is None

    def test_delivered_message_roundtrip_and_dual_bound_pruning(self, store: Store):
        store.delivery_save("tg", "-1001", "10", "m1", mode="text", max_rows=2, prune_interval=0.0)
        store.delivery_save("tg", "-1001", "20", "m2", mode="photo", max_rows=2, prune_interval=0.0)
        store.delivery_save("tg", "-1001", "30", "m3", mode="text", max_rows=2, prune_interval=0.0)
        assert store.delivery_get("tg", "-1001", "10") is None  # evicted by max_rows=2
        assert store.delivery_get("tg", "-1001", "20") == ("m2", "photo")
        assert store.delivery_get("tg", "-1001", "30") == ("m3", "text")

        # Update existing root_tweet_id in place, then expire deterministically via negative TTL margin
        store.delivery_save("tg", "-1001", "30", "m3-new", mode="preview")
        assert store.delivery_get("tg", "-1001", "30") == ("m3-new", "preview")
        store.prune_deliveries(ttl_ns=-1_000_000_000)
        assert store.delivery_get("tg", "-1001", "30") is None
