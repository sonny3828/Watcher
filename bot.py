"""Entrypoint for Watcher Discord Gatekeeper & OSINT bot."""

from __future__ import annotations

import asyncio
import logging
import sys

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.gatekeeper import GatekeeperButton
from config import Config, ConfigError
from database import Database

EXTENSIONS = (
    "cogs.invites",
    "cogs.gatekeeper",
    "cogs.osint",
    "cogs.moderation",
    "cogs.embeds",
)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.getLogger("discord.http").setLevel(logging.WARNING)


class WatcherBot(commands.Bot):
    """Main Discord bot instance holding shared config, DB, and HTTP session."""

    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.guilds = True
        intents.invites = True
        intents.moderation = True

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
        )
        self.config = config
        self.db = Database(config.database_path)
        self._http_session: aiohttp.ClientSession | None = None

    @property
    def http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        return self._http_session

    async def setup_hook(self) -> None:
        self._http_session = aiohttp.ClientSession()
        await self.db.init()

        # Register persistent DynamicItem buttons so cards remain interactive across restarts
        self.add_dynamic_items(GatekeeperButton)

        for ext in EXTENSIONS:
            await self.load_extension(ext)
            logging.getLogger("watcher.bot").info("Extension chargée : %s", ext)

        guild_obj = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild_obj)
        synced = await self.tree.sync(guild=guild_obj)
        logging.getLogger("watcher.bot").info(
            "Slash commands synchronisées sur la guild %s (%d commande(s)).",
            self.config.guild_id,
            len(synced),
        )

    async def on_ready(self) -> None:
        assert self.user is not None
        logging.getLogger("watcher.bot").info(
            "Connecté en tant que %s (ID: %s)", self.user, self.user.id
        )

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        await self.db.close()
        await super().close()


async def _on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.CheckFailure):
        message = str(error) or "Vous n'avez pas la permission d'exécuter cette commande."
    else:
        logging.getLogger("watcher.commands").exception(
            "Erreur non gérée sur la commande /%s",
            interaction.command.name if interaction.command else "unknown",
            exc_info=error,
        )
        message = "Une erreur interne est survenue lors de l'exécution de la commande."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def main() -> None:
    setup_logging()
    logger = logging.getLogger("watcher.bot")

    try:
        config = Config.from_env()
    except ConfigError as exc:
        logger.critical("Erreur de configuration : %s", exc)
        sys.exit(1)

    bot = WatcherBot(config)
    bot.tree.on_error = _on_app_command_error

    async with bot:
        await bot.start(config.discord_token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
