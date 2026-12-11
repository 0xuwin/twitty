from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from pathlib import Path

import pytest

from twitty.channels.common import retry_async
from twitty.engine import EventBus, HealthStats, NewTweets
from twitty.runtime import (
    MAX_CONSECUTIVE_FAILURES,
    ControlServer,
    Registry,
    Supervisor,
    send_control,
    send_control_sync,
)


@pytest.fixture
def sock_dir():
    with tempfile.TemporaryDirectory(prefix="tw_", dir="/tmp") as d:
        yield Path(d)


class TestControlSocket:
    async def test_roundtrip_and_permissions(self, sock_dir: Path):
        sock = sock_dir / "ctl.sock"
        server = ControlServer(sock)

        async def async_echo(a: dict) -> dict:
            return {"ok": True, "got": a}

        server.handle("ping", lambda a: {"ok": True, "pong": True})
        server.handle("echo", async_echo)
        server.handle("boom", lambda a: 1 / 0)
        await server.start()
        try:
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
            assert await send_control(sock, "ping", {}) == {"ok": True, "pong": True}
            assert await send_control(sock, "echo", {"x": 1}) == {"ok": True, "got": {"x": 1}}
            assert (await send_control(sock, "nope", {}))["ok"] is False
            assert (await send_control(sock, "boom", {}))["ok"] is False
        finally:
            await server.stop()
        assert not sock.exists()

    async def test_malformed_json_returns_error(self, sock_dir: Path):
        sock = sock_dir / "ctl.sock"
        server = ControlServer(sock)
        server.handle("ping", lambda a: {"ok": True, "pong": True})
        await server.start()
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock))
            writer.write(b"{not-json\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            writer.close()
            await writer.wait_closed()
            assert b'"ok": false' in line

            # Non-dict JSON returns structured error; oversized line closes gracefully without server crash
            r2, w2 = await asyncio.open_unix_connection(str(sock))
            w2.write(b"[]\n")
            await w2.drain()
            line2 = await asyncio.wait_for(r2.readline(), timeout=5)
            assert b'"ok": false' in line2
            w2.write(b"x" * 70_000 + b"\n")
            await w2.drain()
            w2.close()
            await w2.wait_closed()
            assert await send_control(sock, "ping", {}) == {"ok": True, "pong": True}
        finally:
            await server.stop()

    def test_unreachable_returns_none(self, sock_dir: Path):
        assert send_control_sync(sock_dir / "missing.sock", "ping", {}) is None


class TestEventBus:
    async def test_handler_isolation_and_unsubscribe(self):
        bus = EventBus()
        seen: list[str] = []

        async def broken(ev):
            raise RuntimeError("boom")

        async def healthy(ev):
            seen.append(ev.target)

        bus.subscribe(NewTweets, broken)
        unsub = bus.subscribe(NewTweets, healthy)
        await bus.publish(NewTweets(target="alice", account_name="main"))
        assert seen == ["alice"]

        unsub()
        await bus.publish(NewTweets(target="bob", account_name="main"))
        assert seen == ["alice"]

    async def test_publish_nowait_tracks_and_cleans_task(self):
        bus = EventBus()
        done = asyncio.Event()

        async def handler(ev):
            await asyncio.sleep(0.01)
            done.set()

        bus.subscribe(NewTweets, handler)
        bus.publish_nowait(NewTweets(target="alice", account_name="main"))
        assert len(bus._tasks) == 1
        await asyncio.wait_for(done.wait(), timeout=2)
        await asyncio.sleep(0.01)
        assert len(bus._tasks) == 0

    async def test_drain_waits_for_inflight_deliveries(self):
        bus = EventBus()
        completed: list[str] = []

        async def slow_handler(ev):
            await asyncio.sleep(0.05)
            completed.append(ev.target)

        bus.subscribe(NewTweets, slow_handler)
        bus.publish_nowait(NewTweets(target="alice", account_name="main"))
        assert completed == []
        await bus.drain(timeout=2.0)
        assert completed == ["alice"]
        assert len(bus._tasks) == 0


class _DummyService:
    def __init__(self, name: str, *, fail: bool = False, ready_delay: float = 0.0):
        self.name, self.fail, self.ready_delay, self.stopped = name, fail, ready_delay, False
        self._ready = asyncio.Event()

    async def start(self) -> None:
        if self.ready_delay:
            await asyncio.sleep(self.ready_delay)
        if self.fail:
            raise RuntimeError("crash")
        self._ready.set()
        await asyncio.sleep(3600)

    async def wait_ready(self, timeout: float = 15.0) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def stop(self) -> None:
        self.stopped = True

    async def status(self) -> dict:
        return {"name": self.name}


class TestRegistryAndLock:
    async def test_start_running_and_stop(self):
        reg = Registry()
        svc = _DummyService("dc")
        reg.register(svc)
        await reg.start("dc")
        await asyncio.sleep(0.01)
        assert reg.running() == ["dc"]
        assert reg.check_and_restart() == []
        await reg.stop("dc")
        assert reg.running() == []
        assert svc.stopped is True

    async def test_unknown_subservice_raises_key_error(self):
        reg = Registry()
        with pytest.raises(KeyError):
            await reg.start("missing")

    async def test_backoff_and_give_up_after_max_failures(self):
        reg = Registry()
        reg.register(_DummyService("bad", fail=True))
        await reg.start("bad")
        await asyncio.sleep(0.01)

        assert reg.check_and_restart() == []
        entry = reg._entries["bad"]
        assert entry.failures == 1
        assert entry.next_retry is not None

        entry.failures = MAX_CONSECUTIVE_FAILURES
        entry.next_retry = None
        assert reg.check_and_restart() == []
        assert entry.task is None
        await reg.stop_all()

    def test_supervisor_single_instance_lock(self, tmp_path: Path):
        sup1, sup2 = Supervisor(data_dir=tmp_path), Supervisor(data_dir=tmp_path)
        sup1._acquire_lock()
        try:
            with pytest.raises(RuntimeError, match="already running"):
                sup2._acquire_lock()
        finally:
            sup1._release_lock()
        sup2._acquire_lock()
        sup2._release_lock()

    async def test_login_failure_preserves_existing_db_credentials_and_retry_cap(self, tmp_path: Path):
        sup = Supervisor(data_dir=tmp_path)
        sup.store.open()
        try:
            sup.store.account_upsert("main", "good-tok", "good-ct0")

            async def fail_connect(*args, **kwargs):
                raise RuntimeError("invalid credentials")

            sup.core.accounts.connect_session = fail_connect  # type: ignore[method-assign]
            with pytest.raises(RuntimeError, match="invalid credentials"):
                await sup._cmd_account_login({"name": "main", "auth_token": "bad-tok"})
            row = sup.store.account_get("main")
            assert row is not None and row["auth_token"] == "good-tok"

            bad_cfg = await sup._cmd_channel_add({"name": "tg", "kind": "telegram", "config": ["not-dict"]})
            assert bad_cfg["ok"] is False
        finally:
            sup.store.close()

        calls = 0

        async def rate_limited():
            nonlocal calls
            calls += 1
            raise RuntimeError("429")

        ok = await retry_async(
            rate_limited,
            attempts=3,
            retry_on=(RuntimeError,),
            retry_after_fn=lambda _: 3600.0,
            max_retry_after=30.0,
        )
        assert ok is False and calls == 1

    async def test_registry_wait_ready_and_health_error_streaks(self):
        reg = Registry()
        reg.register(_DummyService("slow_ok", ready_delay=0.02))
        reg.register(_DummyService("fast_fail", fail=True, ready_delay=0.01))
        await reg.start("slow_ok")
        await reg.start("fast_fail")
        try:
            assert await reg.wait_ready("slow_ok", timeout=2.0) is True
            # Crashed service aborts wait_ready immediately instead of waiting full timeout
            assert await reg.wait_ready("fast_fail", timeout=5.0) is False
        finally:
            await reg.stop_all()

        stats = HealthStats()
        stats.record_poll_err("main", "PoolTimeout")
        stats.record_poll_err("main", "PoolTimeout")
        stats.record_channel_err("tg", "ReadTimeout")
        snap = stats.snapshot()
        assert snap["polls"]["main"]["error_streak"] == 2
        assert snap["channels"]["tg"]["error_streak"] == 1
        stats.record_poll_ok("main", 1)
        stats.record_channel_ok("tg")
        snap2 = stats.snapshot()
        assert snap2["polls"]["main"]["error_streak"] == 0 and snap2["polls"]["main"]["last_error"] is None
        assert snap2["channels"]["tg"]["error_streak"] == 0 and snap2["channels"]["tg"]["last_error"] is None
