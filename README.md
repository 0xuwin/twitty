<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg">
  <img alt="twitty" src="assets/banner-dark.svg" width="100%">
</picture>

# twitty

Twitter/X tracking and notification platform built on [tweety](https://github.com/mahrtayyab/tweety).

## Quick start

```bash
# 1. Add a Twitter/X account (prompts for auth_token and ct0 cookies)
uv run twitty login main

# 2. Register a Discord channel instance
uv run twitty channel add discord-main --kind discord --config '{"token": "<discord bot token>"}'

# 3. Start the daemon
uv run twitty serve --poll-interval 30

# 4. Hot-manage at runtime (via Unix control socket; falls back to DB when offline)
uv run twitty status
uv run twitty account list
uv run twitty channel list
uv run twitty channel disable discord-main   # or --all
uv run twitty logout main --purge
```

Inside Discord, manage subscriptions per channel with:
- `/twitty add <username> [role] [type] [account]`
- `/twitty remove <username>`
- `/twitty list`

Access control for a Discord channel instance is secure by default (only the bot application owner can run `/twitty` commands) and can be scoped in its config JSON with optional `allowed_channels`, `allowed_guilds`, and `allowed_users` ID lists.

State is stored under `~/.local/share/twitty/` (`twitty.db`, `ctl.sock`, `serve.lock`, `sessions/`). Standard `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` environment variables are respected.

## Architecture

- `cli.py` — Typer CLI with control-socket hot apply and offline DB fallback
- `core/` — `Core` facade, account session pool (`accounts/`), `EventBus` (`events/`), two-level `Deduplicator`, `SubscriptionStore`, shared persistence helpers (`store.py`), plugin registry (`plugins.py`), `tweety-ns` wrapper & compatibility shims (`tweety/`), and daemon runtime (`runtime/`: `Supervisor`, `Registry`, `ControlServer`)
- `sources/` — Polling feeds (`NotificationsFeed`) emitting `NewTweets`
- `channels/` — Delivery subservice plugins (`discord/`: native Embed rendering, slash commands, delivery retries)
- `db/` — Serialized single-writer SQLite (`aiosqlite`, WAL mode)

## Development

```bash
uv run ruff check src test
uv run pytest
```
