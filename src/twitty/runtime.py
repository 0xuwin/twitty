"""Daemon runtime: Unix control socket, subservice registry with backoff, and Supervisor."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from inspect import isawaitable
from pathlib import Path
from typing import Any, Protocol

from .db import Store, validate_name
from .engine import Core, EventBus, NotificationsFeed, setup_logger
from .twitter import AccountManager

log = setup_logger("twitty.runtime")

MONITOR_INTERVAL = 30.0
CHANNEL_READY_TIMEOUT = 15.0
HEALTHY_UPTIME = 60.0
MAX_CONSECUTIVE_FAILURES = 5
BASE_BACKOFF = 30.0
MAX_BACKOFF = 300.0


class Subservice(Protocol):
    name: str
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def status(self) -> dict: ...


def _make_discord(name: str, core: Core, config: dict) -> Subservice:
    from .channels.discord.service import DiscordSubservice
    return DiscordSubservice(name=name, core=core, config=config)


def _make_telegram(name: str, core: Core, config: dict) -> Subservice:
    from .channels.telegram.service import TelegramSubservice
    return TelegramSubservice(name=name, core=core, config=config)


CHANNEL_FACTORIES: dict[str, Callable[[str, Core, dict], Subservice]] = {
    "discord": _make_discord,
    "telegram": _make_telegram,
}


class ControlServer:
    def __init__(self, sock_path: Path):
        self.sock_path = Path(sock_path)
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._server: asyncio.Server | None = None

    def handle(self, cmd: str, fn: Callable[[dict[str, Any]], Any]) -> None:
        self._handlers[cmd] = fn

    async def start(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.sock_path.parent, 0o700)
        except OSError:
            pass
        if self.sock_path.exists():
            self.sock_path.unlink()
        self._server = await asyncio.start_unix_server(self._on_client, path=str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        log.info("control socket listening at %s", self.sock_path)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self.sock_path.exists():
            self.sock_path.unlink()

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise ValueError("request must be a JSON object")
                    cmd, args = req.get("cmd", ""), req.get("args", {})
                    if not isinstance(cmd, str) or not isinstance(args, dict):
                        raise ValueError("invalid request format")
                    if (fn := self._handlers.get(cmd)) is None:
                        resp = {"ok": False, "error": f"unknown command '{cmd}'"}
                    else:
                        res = fn(args)
                        resp = await res if isawaitable(res) else res
                except Exception as e:
                    resp = {"ok": False, "error": str(e)}
                writer.write((json.dumps(resp, ensure_ascii=False, default=str) + "\n").encode())
                await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError, ValueError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def send_control_sync(sock_path: Path, cmd: str, args: dict[str, Any], timeout: float = 30.0) -> dict[str, Any] | None:
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall((json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
            with s.makefile("rb") as r:
                line = r.readline()
            return json.loads(line) if line else None
    except OSError:
        return None


async def send_control(sock_path: Path, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
    return await asyncio.to_thread(send_control_sync, sock_path, cmd, args)


@dataclass(slots=True)
class _Entry:
    service: Subservice
    task: asyncio.Task | None = None
    started_at: float = 0.0
    failures: int = 0
    next_retry: float | None = None


class Registry:
    """Subservice lifecycle manager with exponential crash backoff."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._bg: set[asyncio.Task] = set()

    def register(self, service: Subservice) -> None:
        self._entries[service.name] = _Entry(service=service)

    def get(self, name: str) -> Subservice | None:
        return e.service if (e := self._entries.get(name)) else None

    def unregister(self, name: str) -> None:
        self._entries.pop(name, None)

    def running(self) -> list[str]:
        return [n for n, e in self._entries.items() if e.task and not e.task.done()]

    async def start(self, name: str, *, _reset_failures: bool = True) -> None:
        if (e := self._entries.get(name)) is None:
            raise KeyError(f"unknown subservice '{name}'")
        if e.task and not e.task.done():
            return
        if _reset_failures:
            e.failures, e.next_retry = 0, None
        e.started_at = time.monotonic()

        async def _runner() -> None:
            log.info("subservice '%s' starting", name)
            try:
                await e.service.start()
                log.info("subservice '%s' exited", name)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("subservice '%s' crashed", name)
                raise

        e.task = asyncio.create_task(_runner(), name=f"subservice:{name}")

    async def wait_ready(self, name: str, timeout: float = CHANNEL_READY_TIMEOUT) -> bool:
        """Wait for a started subservice to signal readiness, aborting early if its task exits."""
        if (e := self._entries.get(name)) is None or e.task is None:
            return False
        wait_fn = getattr(e.service, "wait_ready", None)
        if wait_fn is None:
            return not e.task.done()
        ready_t = asyncio.create_task(wait_fn(timeout))
        try:
            done, _ = await asyncio.wait({ready_t, e.task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if ready_t in done and not ready_t.cancelled():
                return bool(ready_t.result())
            return False
        finally:
            if not ready_t.done():
                ready_t.cancel()
                try:
                    await ready_t
                except asyncio.CancelledError, Exception:
                    pass

    async def stop(self, name: str) -> None:
        if (e := self._entries.get(name)) is None:
            return
        task, e.task = e.task, None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError, Exception:
                pass
        elif task and task.done() and not task.cancelled():
            task.exception()
        try:
            await e.service.stop()
        except Exception:
            log.exception("subservice '%s' raised during stop", name)
        e.started_at, e.failures, e.next_retry = 0.0, 0, None
        log.info("subservice '%s' stopped", name)

    async def stop_all(self) -> None:
        # Cancel pending restart tasks first so none can race and spawn a new subservice during teardown.
        bg = list(self._bg)
        for t in bg:
            t.cancel()
        if bg:
            await asyncio.gather(*bg, return_exceptions=True)
        self._bg.clear()
        await asyncio.gather(*(self.stop(n) for n in list(self._entries)))

    def check_and_restart(self) -> list[str]:
        now, restarted = time.monotonic(), []
        for name, e in list(self._entries.items()):
            if not (e.task and e.task.done() and not e.task.cancelled()):
                continue
            if e.next_retry is None:
                e.task.exception()
                e.failures = 1 if (now - e.started_at) >= HEALTHY_UPTIME else e.failures + 1
                if e.failures > MAX_CONSECUTIVE_FAILURES:
                    log.error("subservice '%s' failed %d times consecutively; giving up", name, e.failures)
                    e.task = None
                    continue
                delay = min(BASE_BACKOFF * (2 ** (e.failures - 1)), MAX_BACKOFF)
                e.next_retry = now + delay
                log.warning("subservice '%s' died (%d/%d), retrying in %.0fs", name, e.failures, MAX_CONSECUTIVE_FAILURES, delay)
                continue
            if now < e.next_retry:
                continue
            e.next_retry, e.task = None, None
            restarted.append(name)
            bg = asyncio.get_running_loop().create_task(self.start(name, _reset_failures=False), name=f"restart:{name}")
            self._bg.add(bg)
            bg.add_done_callback(self._bg.discard)
        return restarted


class Supervisor:
    def __init__(self, *, data_dir: Path, poll_interval: float = 60.0):
        self.data_dir, self.poll_interval = Path(data_dir), poll_interval
        self.store = Store(self.data_dir / "twitty.db")
        self.core = Core(self.store, AccountManager(self.store, self.data_dir), EventBus())
        self.registry, self.control = Registry(), ControlServer(self.data_dir / "ctl.sock")
        self._feed: NotificationsFeed | None = None
        self._lock_file = None
        self._ctl_lock = asyncio.Lock()

        for cmd, fn in {
            "ping": lambda a: {"ok": True, "pong": True},
            "status": lambda a: {
                "ok": True,
                "accounts": self.core.accounts.names,
                "channels": self.store.channel_list(),
                "running": self.registry.running(),
                "health": self.core.stats.snapshot(),
            },
            "account.login": self._cmd_account_login,
            "account.logout": self._cmd_account_logout,
            "account.list": lambda a: {"ok": True, "accounts": self.store.account_list(active_names=set(self.core.accounts.names))},
            "channel.add": self._cmd_channel_add,
            "channel.del": self._cmd_channel_del,
            "channel.enable": lambda a: self._cmd_channel_toggle(a, True),
            "channel.disable": lambda a: self._cmd_channel_toggle(a, False),
            "channel.list": lambda a: {"ok": True, "channels": self.store.channel_list(), "running": self.registry.running()},
        }.items():
            self.control.handle(cmd, fn)

    async def _cmd_account_login(self, args: dict) -> dict:
        async with self._ctl_lock:
            name = validate_name(str(args.get("name", "")), "account name")
            token, ct0 = str(args.get("auth_token", "")).strip(), str(args.get("ct0", "")).strip()
            if not token:
                return {"ok": False, "error": "account name and auth_token are required"}
            had_feed = bool(self._feed and name in self._feed._tasks)
            if self._feed:
                await self._feed.stop_account(name)
            try:
                await self.core.accounts.connect_session(name, token, ct0, replace=True)
            except Exception:
                # Restore previous poller if an existing session is still active after failed replacement.
                if had_feed and self._feed and name in self.core.accounts.names:
                    self._feed.start_account(name)
                raise
            self.store.account_upsert(name, token, ct0)
            if self._feed:
                self._feed.start_account(name)
            return {"ok": True, "account": name, "connected": True}

    async def _cmd_account_logout(self, args: dict) -> dict:
        async with self._ctl_lock:
            name = validate_name(str(args.get("name", "")), "account name")
            purge = bool(args.get("purge", False))
            if self.store.account_get(name) is None:
                return {"ok": False, "error": f"unknown account '{name}'"}
            if self._feed:
                await self._feed.stop_account(name)
            await self.core.accounts.remove_session(name, purge_file=purge)
            (self.store.account_delete if purge else self.store.account_disable)(name)
            return {"ok": True, "account": name, "purged": purge}

    async def _cmd_channel_add(self, args: dict) -> dict:
        async with self._ctl_lock:
            name = validate_name(str(args.get("name", "")), "channel name")
            kind = str(args.get("kind", "")).strip()
            cfg = args.get("config", {})
            if kind not in CHANNEL_FACTORIES:
                return {"ok": False, "error": f"unknown channel kind '{kind}'"}
            if not isinstance(cfg, dict):
                return {"ok": False, "error": "channel config must be a JSON object"}
            self.store.channel_add(name, kind, cfg)
            await self.registry.stop(name)
            self.registry.unregister(name)
            self._instantiate_channel(name)
            if args.get("start", True):
                await self.registry.start(name)
            return {"ok": True, "saved": True, "started": name in self.registry.running()}

    async def _cmd_channel_del(self, args: dict) -> dict:
        async with self._ctl_lock:
            name = args["name"]
            await self.registry.stop(name)
            self.registry.unregister(name)
            self.store.channel_del(name)
            return {"ok": True}

    async def _cmd_channel_toggle(self, args: dict, enabled: bool) -> dict:
        async with self._ctl_lock:
            existing = {c["name"] for c in self.store.channel_list()}
            names = sorted(existing) if args.get("all") else (list(args["names"]) if args.get("names") else ([args["name"]] if args.get("name") else []))
            if missing := [n for n in names if n not in existing]:
                return {"ok": False, "error": f"unknown channel(s): {', '.join(missing)}"}
            for n in names:
                self.store.channel_enable(n, enabled)
                if enabled:
                    self._instantiate_channel(n)
                    await self.registry.start(n)
                else:
                    await self.registry.stop(n)
            return {"ok": True, "changed": names, "enabled": enabled}

    def _instantiate_channel(self, name: str) -> Subservice | None:
        if svc := self.registry.get(name):
            return svc
        if (row := self.store.channel_get(name)) is None:
            return None
        if (factory := CHANNEL_FACTORIES.get(row["kind"])) is None:
            log.error("channel '%s' has unknown kind '%s'", name, row["kind"])
            return None
        svc = factory(name, self.core, json.loads(row["config_json"] or "{}"))
        self.registry.register(svc)
        return svc

    def _acquire_lock(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        lock_path = self.data_dir / "serve.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        f = os.fdopen(fd, "r+")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            pid = f.read().strip()
            f.close()
            raise RuntimeError(f"another twitty serve instance is already running{f' (pid {pid})' if pid else ''}") from None
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        self._lock_file = f

    def _release_lock(self) -> None:
        if f := self._lock_file:
            self._lock_file = None
            for fn in (lambda: fcntl.flock(f.fileno(), fcntl.LOCK_UN), f.close):
                try:
                    fn()
                except OSError:
                    pass

    async def run(self, *, only_channels: list[str] | None = None) -> None:
        self._acquire_lock()
        try:
            self.store.open()
            await self.control.start()
        except Exception:
            self.store.close()
            self._release_lock()
            raise

        stop_event, loop = asyncio.Event(), asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        try:
            accounts = await self.core.accounts.load_all()
            channels = self.store.channel_list()
            started_channels: list[str] = []
            for c in channels:
                if only_channels is not None and c["name"] not in only_channels:
                    continue
                self._instantiate_channel(c["name"])
                if c["enabled"]:
                    await self.registry.start(c["name"])
                    started_channels.append(c["name"])
            if started_channels:
                # Wait for channels to subscribe to EventBus before polling so startup tweets are not dropped.
                ready_states = await asyncio.gather(
                    *(self.registry.wait_ready(n, CHANNEL_READY_TIMEOUT) for n in started_channels)
                )
                if not_ready := [n for n, ok in zip(started_channels, ready_states, strict=True) if not ok]:
                    log.warning("starting feed before channel(s) reported ready: %s", not_ready)
            self._feed = NotificationsFeed(self.core, self.poll_interval)
            self._feed.start() if accounts else log.warning("no logged-in twitter accounts; run `twitty login` first")
            log.info("serve up: accounts=%s channels=%s running=%s", accounts, [c["name"] for c in channels], self.registry.running())
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=MONITOR_INTERVAL)
                except TimeoutError:
                    if restarted := self.registry.check_and_restart():
                        log.info("monitor restarted subservices: %s", restarted)
            log.info("shutdown requested")
        finally:
            # Close control socket first so no new hot-management requests mutate state during teardown.
            await self.control.stop()
            if self._feed:
                await self._feed.stop()
            await self.core.events.drain(timeout=10.0)
            await self.registry.stop_all()
            self.store.close()
            self._release_lock()
            log.info("bye")
