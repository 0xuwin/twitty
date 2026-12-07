"""twitty CLI: login / logout / account / serve / channel / status commands.

Write commands talk to the running serve's Unix control socket first for hot
application; if unreachable they fall back to direct SQLite writes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import typer

from .core.runtime.control import send_control
from .core.store import (
    account_delete,
    account_disable,
    account_list,
    account_upsert,
)
from .core.store import (
    channel_add as store_channel_add,
)
from .core.store import (
    channel_del as store_channel_del,
)
from .core.store import (
    channel_enable as store_channel_enable,
)
from .core.store import (
    channel_list as store_channel_list,
)
from .db.database import Database

app = typer.Typer(
    help="twitty: Twitter/X tracking and notification platform.", no_args_is_help=True
)
account_app = typer.Typer(help="Manage Twitter/X accounts.", no_args_is_help=True)
channel_app = typer.Typer(help="Manage channel subservices.", no_args_is_help=True)
app.add_typer(account_app, name="account")
app.add_typer(channel_app, name="channel")

DATA_DIR = Path.home() / ".local" / "share" / "twitty"
SOCK = DATA_DIR / "ctl.sock"
DB_PATH = DATA_DIR / "twitty.db"


def _run(coro):
    return asyncio.run(coro)


@asynccontextmanager
async def _open_db() -> AsyncIterator[Database]:
    db = Database(DB_PATH)
    await db.init()
    try:
        yield db
    finally:
        await db.close()


async def _ctl_or_fallback(cmd: str, args: dict, fallback) -> None:
    """Try control socket; on miss, run local DB fallback."""
    resp = await send_control(SOCK, cmd, args)
    if resp is not None:
        if not resp.get("ok"):
            typer.secho(
                f"error: serve returned: {resp.get('error')}", fg=typer.colors.RED
            )
            raise typer.Exit(1)
        typer.secho("applied to running serve", fg=typer.colors.GREEN)
        return
    await fallback()
    typer.secho(
        "serve not running; saved to DB, takes effect on next `twitty serve`",
        fg=typer.colors.YELLOW,
    )


# --------------------------------------------------------------------------
# login / logout / account
# --------------------------------------------------------------------------


def _parse_cookie_str(raw: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            parsed[k.strip()] = v.strip()
    return parsed


@app.command()
def login(
    name: Annotated[str, typer.Argument(help="Logical account name, e.g. 'main'")],
    token: Annotated[
        str | None,
        typer.Option(
            help="Twitter auth_token cookie; prompted if omitted", hide_input=True
        ),
    ] = None,
    ct0: Annotated[
        str | None,
        typer.Option(
            help="Twitter ct0 cookie (recommended; uses load_cookies directly)",
            hide_input=True,
        ),
    ] = None,
    cookies: Annotated[
        str | None,
        typer.Option(
            help="Raw cookie string containing auth_token and ct0",
            hide_input=True,
        ),
    ] = None,
) -> None:
    """Add or update a Twitter/X account using auth_token (+ optional ct0)."""
    if cookies:
        parsed = _parse_cookie_str(cookies)
        token = token or parsed.get("auth_token")
        ct0 = ct0 or parsed.get("ct0")

    async def _do() -> None:
        nonlocal token, ct0
        existing = None
        if DB_PATH.exists():
            async with _open_db() as db:
                existing = await db.execute_fetchone(
                    "SELECT auth_token, ct0 FROM account WHERE name = ?", (name,)
                )

        if token is None:
            if ct0 is not None and existing is not None:
                token = existing["auth_token"]
            elif existing is not None:
                entered = typer.prompt(
                    f"auth_token for account '{name}' (Enter to keep existing)",
                    default="",
                    show_default=False,
                    hide_input=True,
                ).strip()
                token = entered or existing["auth_token"]
            else:
                token = typer.prompt(
                    f"auth_token for account '{name}'", hide_input=True
                ).strip()
        else:
            token = token.strip()

        if ct0 is None:
            hint = (
                " (Enter to keep existing)"
                if existing and existing["ct0"]
                else " (optional, Enter to skip)"
            )
            entered_ct0 = typer.prompt(
                f"ct0 for account '{name}'{hint}",
                default="",
                show_default=False,
                hide_input=True,
            ).strip()
            ct0 = entered_ct0 or (existing["ct0"] if existing else "")
        else:
            ct0 = ct0.strip()

        if not token:
            typer.secho("error: auth_token is required", fg=typer.colors.RED)
            raise typer.Exit(1)

        async def _fallback() -> None:
            async with _open_db() as db:
                await account_upsert(db, name, token, ct0)
            sess_file = DATA_DIR / "sessions" / f"{name}.tw_session"
            if sess_file.exists():
                sess_file.unlink()

        await _ctl_or_fallback(
            "account.login",
            {"name": name, "auth_token": token, "ct0": ct0},
            _fallback,
        )

    _run(_do())
    mode = "auth_token + ct0" if ct0 else "auth_token only"
    typer.secho(f"account '{name}' saved ({mode})", fg=typer.colors.GREEN)


@app.command()
def logout(
    name: Annotated[str, typer.Argument(help="Account name to disable or purge")],
    purge: Annotated[
        bool,
        typer.Option("--purge", help="Delete stored credentials and session file"),
    ] = False,
) -> None:
    """Disable a Twitter/X account (or delete credentials with --purge)."""

    async def _fallback() -> None:
        async with _open_db() as db:
            if purge:
                await account_delete(db, name)
                sess_file = DATA_DIR / "sessions" / f"{name}.tw_session"
                if sess_file.exists():
                    sess_file.unlink()
            else:
                await account_disable(db, name)

    _run(_ctl_or_fallback("account.logout", {"name": name, "purge": purge}, _fallback))
    action = "purged" if purge else "disabled"
    typer.secho(f"account '{name}' {action}", fg=typer.colors.GREEN)


@account_app.command("list")
def account_list_cmd() -> None:
    """List configured Twitter/X accounts."""

    async def _do() -> None:
        resp = await send_control(SOCK, "account.list", {})
        live = resp is not None
        if not live:
            async with _open_db() as db:
                resp = {"ok": True, "accounts": await account_list(db)}
        if not resp.get("ok"):
            typer.secho(f"error: {resp.get('error')}", fg=typer.colors.RED)
            raise typer.Exit(1)
        mode = "live" if live else "db (serve not running)"
        typer.echo(f"accounts [{mode}]:")
        for a in resp.get("accounts", []):
            state = (
                "active"
                if a.get("active")
                else ("enabled" if a["enabled"] else "disabled")
            )
            auth = "cookie" if a.get("has_ct0") else "token"
            typer.echo(f"  {a['name']:<20} {auth:<10} {state}")

    _run(_do())


# --------------------------------------------------------------------------
# serve / status
# --------------------------------------------------------------------------


@app.command()
def serve(
    channel: Annotated[
        list[str] | None,
        typer.Option("--channel", help="Only start these channel instances this run"),
    ] = None,
    poll_interval: Annotated[
        float, typer.Option(help="Twitter poll interval in seconds")
    ] = 60.0,
) -> None:
    """Run the daemon: feed polling + channel subservices + control socket."""
    from .core.runtime.supervisor import Supervisor

    supervisor = Supervisor(data_dir=DATA_DIR, poll_interval=poll_interval)
    try:
        _run(supervisor.run(only_channels=channel))
    except RuntimeError as e:
        typer.secho(f"error: {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from e
    except KeyboardInterrupt:
        pass


@app.command()
def status() -> None:
    """Show live status of the running serve daemon."""

    async def _do() -> None:
        resp = await send_control(SOCK, "status", {})
        if resp is None:
            typer.secho("serve not running", fg=typer.colors.YELLOW)
            return
        typer.echo(json.dumps(resp, indent=2, ensure_ascii=False))

    _run(_do())


# --------------------------------------------------------------------------
# channel management
# --------------------------------------------------------------------------


@channel_app.command("add")
def channel_add(
    name: Annotated[str, typer.Argument(help="Instance name, e.g. 'discord-main'")],
    kind: Annotated[str, typer.Option(help="Plugin kind: discord")],
    config: Annotated[
        str | None, typer.Option(help='Config JSON, e.g. \'{"token": "..."}\'')
    ] = None,
) -> None:
    """Register or update a channel instance."""
    try:
        cfg = json.loads(config or "{}")
    except json.JSONDecodeError as e:
        typer.secho(f"error: invalid config JSON: {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from e

    async def _fallback() -> None:
        async with _open_db() as db:
            await store_channel_add(db, name, kind, cfg)

    _run(
        _ctl_or_fallback(
            "channel.add", {"name": name, "kind": kind, "config": cfg}, _fallback
        )
    )
    typer.secho(f"channel '{name}' ({kind}) ready", fg=typer.colors.GREEN)


@channel_app.command("del")
def channel_del(name: Annotated[str, typer.Argument(help="Instance name")]) -> None:
    """Delete a channel instance and its subscriptions."""

    async def _fallback() -> None:
        async with _open_db() as db:
            await store_channel_del(db, name)

    _run(_ctl_or_fallback("channel.del", {"name": name}, _fallback))
    typer.secho(f"channel '{name}' deleted", fg=typer.colors.GREEN)


def _toggle(names: list[str] | None, all_: bool, enabled: bool, label: str) -> None:
    async def _fallback() -> None:
        async with _open_db() as db:
            existing = {c["name"] for c in await store_channel_list(db)}
            targets = sorted(existing) if all_ else (names or [])
            missing = [n for n in targets if n not in existing]
            if missing:
                typer.secho(
                    f"error: unknown channel(s): {', '.join(missing)}",
                    fg=typer.colors.RED,
                )
                raise typer.Exit(1)
            for n in targets:
                await store_channel_enable(db, n, enabled)

    args = {"names": names or [], "all": all_}
    cmd = "channel.enable" if enabled else "channel.disable"
    _run(_ctl_or_fallback(cmd, args, _fallback))
    typer.secho(f"channel(s) {label}", fg=typer.colors.GREEN)


@channel_app.command("enable")
def channel_enable(
    names: Annotated[list[str] | None, typer.Argument(help="Instance names")],
    all: Annotated[bool, typer.Option("--all", help="Enable all channels")] = False,
) -> None:
    """Enable channel instance(s)."""
    if not names and not all:
        typer.secho("specify names or --all", fg=typer.colors.RED)
        raise typer.Exit(1)
    _toggle(names, all, True, "enabled")


@channel_app.command("disable")
def channel_disable(
    names: Annotated[list[str] | None, typer.Argument(help="Instance names")],
    all: Annotated[bool, typer.Option("--all", help="Disable all channels")] = False,
) -> None:
    """Disable channel instance(s)."""
    if not names and not all:
        typer.secho("specify names or --all", fg=typer.colors.RED)
        raise typer.Exit(1)
    _toggle(names, all, False, "disabled")


@channel_app.command("list")
def channel_list_cmd() -> None:
    """List channel instances."""

    async def _do() -> None:
        resp = await send_control(SOCK, "channel.list", {})
        live = resp is not None
        if not live:
            async with _open_db() as db:
                resp = {
                    "ok": True,
                    "channels": await store_channel_list(db),
                    "running": [],
                }
        if not resp.get("ok"):
            typer.secho(f"error: {resp.get('error')}", fg=typer.colors.RED)
            raise typer.Exit(1)
        running = set(resp.get("running", []))
        mode = "live" if live else "db (serve not running)"
        typer.echo(f"channels [{mode}]:")
        for c in resp.get("channels", []):
            state = (
                "running"
                if c["name"] in running
                else ("enabled" if c["enabled"] else "disabled")
            )
            typer.echo(f"  {c['name']:<20} {c['kind']:<10} {state}")

    _run(_do())


def main() -> None:
    app()


if __name__ == "__main__":
    main()
