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

# 2. Register channel instance(s)
uv run twitty channel add discord-main --kind discord --config '{"token": "<discord bot token>"}'
uv run twitty channel add tg-main --kind telegram --config '{"token": "<telegram bot token>", "allowed_users": ["<your telegram user id>"]}'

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

Inside Telegram (use your DM with the bot as an admin console, or run commands in groups):
- `/add <username> [chat=<id|@channel>] [topic=<id>] [type=all|tweets|retweets|quotes] [account=<alias>]`
- `/remove <username> [chat=<id|@channel>] [topic=<id>]`
- `/list [chat=<id|@channel|all>] [topic=<id>]`
- `/id` (or forward any broadcast channel post to the bot DM to inspect its numeric chat ID and posting permission)

Access control is secure by default:
- Discord: only the bot application owner can run `/twitty` commands unless `allowed_users`, `allowed_guilds`, or `allowed_channels` are configured.
- Telegram: only users in `allowed_users` can run commands; optional `allowed_chats` restricts management and delivery, and `"dm_only_commands": true` limits management strictly to private DMs.

State is stored under `~/.local/share/twitty/` (`twitty.db`, `ctl.sock`, `serve.lock`, `sessions/`), or `$TWITTY_DATA_DIR` / `$XDG_DATA_HOME/twitty` when set. Standard `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` environment variables are respected.

## Docker

Build and run a lightweight non-root container pinned to the project version (`0.1.2`):

```bash
cp .env.example .env  # edit proxy or poll interval if needed
docker compose build
docker tag twitty:0.1.2 twitty:latest
docker compose up -d

# Hot-manage the running container via its Unix control socket
docker compose exec twitty twitty status
docker compose exec twitty twitty login main
docker compose exec twitty twitty channel add tg-main --kind telegram --config-file /data/tg.json
docker compose logs -f twitty
```

To upgrade or roll back versions, build/tag the desired version image and update `TWITTY_VERSION` in `.env`, then run `docker compose up -d`.

## Architecture

- `cli.py` — Synchronous fast-path Typer CLI (Unix control socket hot-apply + direct SQLite fallback)
- `db.py` — Single-connection WAL SQLite store (`sqlite3`) with atomic write-through subscription & watermark caches
- `twitter.py` — Internal models, `tweety-ns` compatibility shims, async client, and concurrent per-account session pool
- `engine.py` — `Core` facade, `EventBus`, O(1) `Deduplicator`, and `NotificationsFeed` poller with batched watermark commits
- `runtime.py` — `Supervisor` (`serve.lock`), `ControlServer`, and `Registry` with exponential crash backoff
- `channels/discord/` — Native Embed rendering, slash commands with `AccessPolicy`, and concurrent per-channel delivery
- `channels/telegram/` — Pure `httpx` Bot API long polling, HTML cards with `<blockquote>` nesting, DM admin console for groups/topics/broadcast channels, and concurrent per-chat delivery

## Development

```bash
uv run ruff check src test
uv run pytest
```

## License

Licensed under the [GNU Affero General Public License v3.0](LICENSE).
