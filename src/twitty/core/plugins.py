"""Channel plugin factory registry: maps channel kind -> Subservice factory."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .api import Core
from .runtime.subservice import Subservice

Factory = Callable[[str, Core, dict[str, Any]], Subservice]


def _discord_factory(name: str, core: Core, config: dict) -> Subservice:
    from ..channels.discord.service import DiscordSubservice

    return DiscordSubservice(name, core, config)


CHANNEL_FACTORIES: dict[str, Factory] = {
    "discord": _discord_factory,
}
