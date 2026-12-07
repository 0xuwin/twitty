from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from pathlib import Path

import pytest

from twitty.core.events import EventBus, NewTweets
from twitty.core.runtime.control import ControlServer, send_control
from twitty.core.runtime.registry import MAX_CONSECUTIVE_FAILURES, Registry
from twitty.core.runtime.supervisor import Supervisor


@pytest.fixture
def sock_dir():
    # Keep AF_UNIX path short: pytest tmp dirs can exceed macOS's 104-byte limit.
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
            assert await send_control(sock, "echo", {"x": 1}) == {
                "ok": True,
                "got": {"x": 1},
            }
            resp = await send_control(sock, "nope", {})
            assert resp["ok"] is False
            resp = await send_control(sock, "boom", {})
            assert resp["ok"] is False
        finally:
            await server.stop()
        assert not sock.exists()

    async def test_malformed_json_returns_error(self, sock_dir: Path):
        sock = sock_dir / "ctl.sock"
        server = ControlServer(sock)
        await server.start()
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock))
            writer.write(b"{not-json\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            writer.close()
            await writer.wait_closed()
            assert b'"ok": false' in line
        finally:
            await server.stop()

    async def test_unreachable_returns_none(self, sock_dir: Path):
        assert await send_control(sock_dir / "missing.sock", "ping", {}) is None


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


class _DummyService:
    def __init__(self, name: str, *, fail: bool = False):
        self.name = name
        self.fail = fail
        self.stopped = False

    async def start(self) -> None:
        if self.fail:
            raise RuntimeError("crash")
        await asyncio.sleep(3600)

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

        # First observation schedules backoff instead of restarting immediately
        assert reg.check_and_restart() == []
        assert reg._failures["bad"] == 1
        assert "bad" in reg._next_retry

        # Exceeding max consecutive failures removes task from auto-restart
        reg._failures["bad"] = MAX_CONSECUTIVE_FAILURES
        reg._next_retry.pop("bad")
        assert reg.check_and_restart() == []
        assert "bad" not in reg._tasks
        await reg.stop_all()

    def test_supervisor_single_instance_lock(self, tmp_path: Path):
        sup1 = Supervisor(data_dir=tmp_path)
        sup2 = Supervisor(data_dir=tmp_path)
        sup1._acquire_lock()
        try:
            with pytest.raises(RuntimeError, match="already running"):
                sup2._acquire_lock()
        finally:
            sup1._release_lock()
        # Lock can be acquired cleanly after release
        sup2._acquire_lock()
        sup2._release_lock()
