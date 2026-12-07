"""twitty CLI: synchronous fast-path control/DB commands + async serve daemon."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer

from .db import Store
from .runtime import send_control_sync

app = typer.Typer(help="twitty: Twitter/X tracking and notification platform.", no_args_is_help=True)
account_app = typer.Typer(help="Manage Twitter/X accounts.", no_args_is_help=True)
channel_app = typer.Typer(help="Manage channel subservices.", no_args_is_help=True)
app.add_typer(account_app, name="account")
app.add_typer(channel_app, name="channel")

DATA_DIR = Path.home() / ".local" / "share" / "twitty"
SOCK, DB_PATH = DATA_DIR / "ctl.sock", DATA_DIR / "twitty.db"


def _die(msg: str) -> None:
    typer.secho(f"error: {msg}", fg=typer.colors.RED)
    raise typer.Exit(1)


def _with_store(fn):
    with Store(DB_PATH) as st:
        return fn(st)


def _ctl_or_fallback(cmd: str, args: dict, fallback) -> None:
    if (resp := send_control_sync(SOCK, cmd, args)) is not None:
        if not resp.get("ok"):
            _die(f"serve returned: {resp.get('error')}")
        typer.secho("applied to running serve", fg=typer.colors.GREEN)
        return
    fallback()
    typer.secho("serve not running; saved to DB, takes effect on next `twitty serve`", fg=typer.colors.YELLOW)


def _query_or_db(cmd: str, db_fn) -> tuple[dict, bool]:
    if (resp := send_control_sync(SOCK, cmd, {})) is not None:
        live = True
    else:
        resp, live = {"ok": True, **(_with_store(db_fn))}, False
    if not resp.get("ok"):
        _die(str(resp.get("error")))
    return resp, live


def _unlink_session(name: str) -> None:
    if (p := DATA_DIR / "sessions" / f"{name}.tw_session").exists():
        p.unlink()


@app.command()
def login(
    name: str = typer.Argument(..., help="Logical account name, e.g. 'main'"),
    token: str | None = typer.Option(None, help="Twitter auth_token cookie", hide_input=True),
    ct0: str | None = typer.Option(None, help="Twitter ct0 cookie", hide_input=True),
    cookies: str | None = typer.Option(None, help="Raw cookie string", hide_input=True),
) -> None:
    """Add or update a Twitter/X account using auth_token (+ optional ct0)."""
    if cookies:
        parsed = dict(p.strip().split("=", 1) for p in cookies.split(";") if "=" in p)
        token, ct0 = token or parsed.get("auth_token"), ct0 or parsed.get("ct0")
    existing = _with_store(lambda st: st.account_get(name)) if DB_PATH.exists() else None
    if token is None:
        if ct0 is not None and existing is not None:
            token = existing["auth_token"]
        else:
            hint = " (Enter to keep existing)" if existing else ""
            token = typer.prompt(f"auth_token for account '{name}'{hint}", default="" if existing else ..., show_default=False, hide_input=True).strip() or (existing["auth_token"] if existing else "")
    if ct0 is None:
        hint = " (Enter to keep existing)" if existing and existing["ct0"] else " (optional, Enter to skip)"
        ct0 = typer.prompt(f"ct0 for account '{name}'{hint}", default="", show_default=False, hide_input=True).strip() or (existing["ct0"] if existing else "")
    token, ct0 = token.strip(), ct0.strip()
    if not token:
        _die("auth_token is required")
    _ctl_or_fallback(
        "account.login", {"name": name, "auth_token": token, "ct0": ct0},
        lambda: (_with_store(lambda st: st.account_upsert(name, token, ct0)), _unlink_session(name)),
    )
    typer.secho(f"account '{name}' saved ({'auth_token + ct0' if ct0 else 'auth_token only'})", fg=typer.colors.GREEN)


@app.command()
def logout(
    name: str = typer.Argument(..., help="Account name to disable or purge"),
    purge: bool = typer.Option(False, "--purge", help="Delete credentials and session file"),
) -> None:
    """Disable a Twitter/X account (or delete credentials with --purge)."""
    _ctl_or_fallback(
        "account.logout", {"name": name, "purge": purge},
        lambda: (_with_store(lambda st: (st.account_delete if purge else st.account_disable)(name)), purge and _unlink_session(name)),
    )
    typer.secho(f"account '{name}' {'purged' if purge else 'disabled'}", fg=typer.colors.GREEN)


@account_app.command("list")
def account_list_cmd() -> None:
    """List configured Twitter/X accounts."""
    resp, live = _query_or_db("account.list", lambda st: {"accounts": st.account_list()})
    typer.echo(f"accounts [{'live' if live else 'db (serve not running)'}]:")
    for a in resp.get("accounts", []):
        state = "active" if a.get("active") else ("enabled" if a["enabled"] else "disabled")
        typer.echo(f"  {a['name']:<20} {'cookie' if a.get('has_ct0') else 'token':<10} {state}")


@app.command()
def serve(
    channel: Annotated[list[str] | None, typer.Option("--channel", help="Only start these channels")] = None,
    poll_interval: float = typer.Option(60.0, help="Twitter poll interval in seconds"),
) -> None:
    """Run the daemon: feed polling + channel subservices + control socket."""
    from .runtime import Supervisor

    try:
        asyncio.run(Supervisor(data_dir=DATA_DIR, poll_interval=poll_interval).run(only_channels=channel))
    except RuntimeError as e:
        _die(str(e))
    except KeyboardInterrupt:
        pass


@app.command()
def status() -> None:
    """Show live status of the running serve daemon."""
    if (resp := send_control_sync(SOCK, "status", {})) is None:
        typer.secho("serve not running", fg=typer.colors.YELLOW)
        return
    typer.echo(json.dumps(resp, indent=2, ensure_ascii=False))


@channel_app.command("add")
def channel_add(
    name: str = typer.Argument(..., help="Instance name, e.g. 'discord-main'"),
    kind: str = typer.Option(..., help="Plugin kind: discord"),
    config: str | None = typer.Option(None, help='Config JSON, e.g. \'{"token": "..."}\''),
) -> None:
    """Register or update a channel instance."""
    try:
        cfg = json.loads(config or "{}")
    except json.JSONDecodeError as e:
        _die(f"invalid config JSON: {e}")
    _ctl_or_fallback("channel.add", {"name": name, "kind": kind, "config": cfg}, lambda: _with_store(lambda st: st.channel_add(name, kind, cfg)))
    typer.secho(f"channel '{name}' ({kind}) ready", fg=typer.colors.GREEN)


@channel_app.command("del")
def channel_del(name: str = typer.Argument(..., help="Instance name")) -> None:
    """Delete a channel instance and its subscriptions."""
    _ctl_or_fallback("channel.del", {"name": name}, lambda: _with_store(lambda st: st.channel_del(name)))
    typer.secho(f"channel '{name}' deleted", fg=typer.colors.GREEN)


def _toggle(names: list[str] | None, all_: bool, enabled: bool) -> None:
    if not names and not all_:
        _die("specify names or --all")

    def _fallback() -> None:
        with Store(DB_PATH) as st:
            existing = {c["name"] for c in st.channel_list()}
            targets = sorted(existing) if all_ else (names or [])
            if missing := [n for n in targets if n not in existing]:
                _die(f"unknown channel(s): {', '.join(missing)}")
            for n in targets:
                st.channel_enable(n, enabled)

    _ctl_or_fallback("channel.enable" if enabled else "channel.disable", {"names": names or [], "all": all_}, _fallback)
    typer.secho(f"channel(s) {'enabled' if enabled else 'disabled'}", fg=typer.colors.GREEN)


@channel_app.command("enable")
def channel_enable(
    names: Annotated[list[str] | None, typer.Argument()] = None,
    all: bool = typer.Option(False, "--all"),
) -> None:
    """Enable channel instance(s)."""
    _toggle(names, all, True)


@channel_app.command("disable")
def channel_disable(
    names: Annotated[list[str] | None, typer.Argument()] = None,
    all: bool = typer.Option(False, "--all"),
) -> None:
    """Disable channel instance(s)."""
    _toggle(names, all, False)


@channel_app.command("list")
def channel_list_cmd() -> None:
    """List channel instances."""
    resp, live = _query_or_db("channel.list", lambda st: {"channels": st.channel_list(), "running": []})
    running = set(resp.get("running", []))
    typer.echo(f"channels [{'live' if live else 'db (serve not running)'}]:")
    for c in resp.get("channels", []):
        state = "running" if c["name"] in running else ("enabled" if c["enabled"] else "disabled")
        typer.echo(f"  {c['name']:<20} {c['kind']:<10} {state}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
