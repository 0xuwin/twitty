"""Supervisor: `twitty serve` main loop.

Wires core services, enforces single-instance locking, runs feed polling,
manages channel subservices, and exposes the Unix-socket control server.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
from pathlib import Path

from ...db.database import Database
from ...sources.notifications import NotificationsFeed
from ...utils.log import setup_logger
from ..accounts.manager import AccountManager
from ..api import Core
from ..events import EventBus
from ..plugins import CHANNEL_FACTORIES
from ..store import (
    account_delete,
    account_disable,
    account_list,
    account_upsert,
    channel_add,
    channel_del,
    channel_enable,
    channel_list,
)
from ..subscription import SubscriptionStore
from .control import ControlServer
from .registry import Registry
from .subservice import Subservice

log = setup_logger("twitty.supervisor")

MONITOR_INTERVAL = 30.0


class Supervisor:
    def __init__(self, *, data_dir: Path, poll_interval: float = 60.0):
        self.data_dir = Path(data_dir)
        self.poll_interval = poll_interval

        self.db = Database(self.data_dir / "twitty.db")
        self.core = Core(
            db=self.db,
            accounts=AccountManager(self.db, self.data_dir),
            events=EventBus(),
            subs=SubscriptionStore(self.db),
        )
        self.registry = Registry()
        self.control = ControlServer(self.data_dir / "ctl.sock")
        self._feed: NotificationsFeed | None = None
        self._channel_factories = CHANNEL_FACTORIES
        self._lock_file = None

        self.control.handle("ping", lambda a: {"ok": True, "pong": True})
        self.control.handle("status", self._cmd_status)
        self.control.handle("account.login", self._cmd_account_login)
        self.control.handle("account.logout", self._cmd_account_logout)
        self.control.handle("account.list", self._cmd_account_list)
        self.control.handle("channel.add", self._cmd_channel_add)
        self.control.handle("channel.del", self._cmd_channel_del)
        self.control.handle(
            "channel.enable", lambda a: self._cmd_channel_toggle(a, True)
        )
        self.control.handle(
            "channel.disable", lambda a: self._cmd_channel_toggle(a, False)
        )
        self.control.handle("channel.list", self._cmd_channel_list)

    @staticmethod
    def _ok(**kw) -> dict:
        return {"ok": True, **kw}

    # ---- control handlers ----

    async def _cmd_status(self, args: dict) -> dict:
        return self._ok(
            accounts=self.core.accounts.names,
            channels=await channel_list(self.db),
            running=self.registry.running(),
        )

    async def _cmd_account_login(self, args: dict) -> dict:
        name = str(args["name"]).strip()
        token = str(args["auth_token"]).strip()
        ct0 = str(args.get("ct0", "")).strip()
        if not name or not token:
            return {"ok": False, "error": "account name and auth_token are required"}
        await account_upsert(self.db, name, token, ct0)
        if self._feed:
            await self._feed.stop_account(name)
        await self.core.accounts.replace_session(name, token, ct0)
        if self._feed:
            self._feed.start_account(name)
        return self._ok(account=name, connected=True)

    async def _cmd_account_logout(self, args: dict) -> dict:
        name = str(args["name"]).strip()
        purge = bool(args.get("purge", False))
        row = await self.db.execute_fetchone(
            "SELECT name FROM account WHERE name = ?", (name,)
        )
        if row is None:
            return {"ok": False, "error": f"unknown account '{name}'"}
        if self._feed:
            await self._feed.stop_account(name)
        await self.core.accounts.remove_session(name, purge_file=purge)
        if purge:
            await account_delete(self.db, name)
        else:
            await account_disable(self.db, name)
        return self._ok(account=name, purged=purge)

    async def _cmd_account_list(self, args: dict) -> dict:
        return self._ok(
            accounts=await account_list(
                self.db, active_names=set(self.core.accounts.names)
            )
        )

    async def _cmd_channel_add(self, args: dict) -> dict:
        name, kind = args["name"], args["kind"]
        if kind not in self._channel_factories:
            return {"ok": False, "error": f"unknown channel kind '{kind}'"}
        await channel_add(self.db, name, kind, args.get("config", {}))
        if name in self.registry.running():
            await self.registry.stop(name)
        self.registry.unregister(name)
        await self._instantiate_channel(name)
        if args.get("start", True):
            await self.registry.start(name)
        return self._ok(saved=True, started=name in self.registry.running())

    async def _cmd_channel_del(self, args: dict) -> dict:
        name = args["name"]
        if name in self.registry.running():
            await self.registry.stop(name)
        self.registry.unregister(name)
        await channel_del(self.db, name)
        return self._ok()

    async def _cmd_channel_toggle(self, args: dict, enabled: bool) -> dict:
        existing = {c["name"] for c in await channel_list(self.db)}
        if args.get("all"):
            names = sorted(existing)
        elif args.get("names"):
            names = list(args["names"])
        else:
            names = [args["name"]] if args.get("name") else []

        missing = [n for n in names if n not in existing]
        if missing:
            return {"ok": False, "error": f"unknown channel(s): {', '.join(missing)}"}

        for n in names:
            await channel_enable(self.db, n, enabled)
            if enabled:
                await self._instantiate_channel(n)
                await self.registry.start(n)
            else:
                await self.registry.stop(n)
        return self._ok(changed=names, enabled=enabled)

    async def _cmd_channel_list(self, args: dict) -> dict:
        return self._ok(
            channels=await channel_list(self.db), running=self.registry.running()
        )

    # ---- channel instantiation & process lock ----

    async def _instantiate_channel(self, name: str) -> Subservice | None:
        if self.registry.get(name):
            return self.registry.get(name)
        row = await self.db.execute_fetchone(
            "SELECT name, kind, config_json FROM channel WHERE name = ?", (name,)
        )
        if row is None:
            return None
        factory = self._channel_factories.get(row["kind"])
        if factory is None:
            log.error("channel '%s' has unknown kind '%s'", name, row["kind"])
            return None
        service = factory(name, self.core, json.loads(row["config_json"] or "{}"))
        self.registry.register(service)
        return service

    def _acquire_lock(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.data_dir / "serve.lock"
        f = open(lock_path, "a+")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            existing_pid = f.read().strip()
            f.close()
            pid_info = f" (pid {existing_pid})" if existing_pid else ""
            raise RuntimeError(
                f"another twitty serve instance is already running{pid_info}"
            ) from None
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        self._lock_file = f

    def _release_lock(self) -> None:
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._lock_file.close()
            except OSError:
                pass
            self._lock_file = None

    # ---- main loop ----

    async def run(self, *, only_channels: list[str] | None = None) -> None:
        self._acquire_lock()
        try:
            await self.db.init()
            await self.control.start()
        except Exception:
            self._release_lock()
            raise

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        try:
            accounts = await self.core.accounts.load_all()
            self._feed = NotificationsFeed(self.core, self.poll_interval)
            if not accounts:
                log.warning("no logged-in twitter accounts; run `twitty login` first")
            else:
                self._feed.start()

            channels = await channel_list(self.db)
            for c in channels:
                if only_channels is not None and c["name"] not in only_channels:
                    continue
                await self._instantiate_channel(c["name"])
                if c["enabled"]:
                    await self.registry.start(c["name"])

            log.info(
                "serve up: accounts=%s channels=%s running=%s",
                accounts,
                [c["name"] for c in channels],
                self.registry.running(),
            )

            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=MONITOR_INTERVAL)
                except TimeoutError:
                    restarted = self.registry.check_and_restart()
                    if restarted:
                        log.info("monitor restarted subservices: %s", restarted)
            log.info("shutdown requested")
        finally:
            await self._shutdown()

    async def _shutdown(self) -> None:
        log.info("shutting down...")
        if self._feed:
            await self._feed.stop()
        await self.registry.stop_all()
        await self.control.stop()
        await self.db.close()
        self._release_lock()
        log.info("bye")
