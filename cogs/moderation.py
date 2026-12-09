"""Temporary ban expiration loop and admin slash commands cog."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.embeds import COLOR_INFO, COLOR_WARN, build_unban_log_embed
from utils.helpers import (
    admin_only_check,
    format_ts,
    format_user_searchable,
    resolve_user_label,
    truncate,
)

if TYPE_CHECKING:
    from bot import WatcherBot

logger = logging.getLogger("watcher.moderation")

_RISK_ORDER = {"Élevé": 0, "Modéré": 1, "Faible": 2}
_ID_EXTRACT_RE = re.compile(r"(\d{15,22})")
_AVATAR_URL_HASH_RE = re.compile(r"/avatars/\d+/(?P<hash>[a-zA-Z0-9_]+)\.")

_MATCH_TYPE_CHOICES = [
    app_commands.Choice(name="ID Discord (user_id)", value="user_id"),
    app_commands.Choice(name="Mot-clé pseudo (keyword)", value="keyword"),
    app_commands.Choice(name="Hash avatar (avatar_hash)", value="avatar_hash"),
]

_BLACKLIST_ACTION_CHOICES = [
    app_commands.Choice(name="Ban permanent auto (défaut)", value="ban"),
    app_commands.Choice(name="Kick auto", value="kick"),
]


def _normalize_watch_value(match_type: str, raw_value: str) -> str:
    cleaned = raw_value.strip()
    if match_type == "user_id":
        m = _ID_EXTRACT_RE.search(cleaned)
        if not m:
            raise ValueError("ID Discord invalide (attendu : un identifiant numérique ou une mention).")
        return m.group(1)
    if match_type == "keyword":
        if len(cleaned) < 2:
            raise ValueError("Le mot-clé doit contenir au moins 2 caractères.")
        return cleaned.lower()
    if match_type == "avatar_hash":
        url_match = _AVATAR_URL_HASH_RE.search(cleaned)
        if url_match:
            return url_match.group("hash")
        if not re.match(r"^[A-Za-z0-9_]{6,64}$", cleaned):
            raise ValueError("Hash d'avatar invalide (copiez le hash depuis /osint ou l'URL d'avatar).")
        return cleaned
    raise ValueError("Type de critère inconnu.")


class ModerationCog(commands.Cog):
    """Handles automatic temp-ban expirations and admin moderation commands."""

    def __init__(self, bot: WatcherBot) -> None:
        self.bot = bot
        self.check_temp_bans.start()

    async def cog_unload(self) -> None:
        self.check_temp_bans.cancel()

    async def _send_log(self, embed: discord.Embed) -> None:
        channel = self.bot.get_channel(self.bot.config.logs_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.bot.config.logs_channel_id)
            except (discord.Forbidden, discord.HTTPException):
                return
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(embed=embed)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.error("Impossible d'envoyer le log de modération : %s", exc)

    @tasks.loop(minutes=1)
    async def check_temp_bans(self) -> None:
        """Check SQLite every minute for expired temporary bans."""
        now_ts = int(time.time())
        expired = await self.bot.db.get_expired_temp_bans(now_ts)
        if not expired:
            return

        guild = self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            return

        for entry in expired:
            user_id = entry["user_id"]
            try:
                await guild.unban(
                    discord.Object(id=user_id),
                    reason="Expiration automatique du bannissement temporaire",
                )
            except discord.NotFound:
                # Already unbanned manually
                pass
            except discord.Forbidden:
                logger.error("Permission insuffisante pour débannir %s.", user_id)
                continue
            except discord.HTTPException as exc:
                logger.error("Erreur HTTP lors du débannissement auto de %s : %s", user_id, exc)
                continue

            await self.bot.db.remove_temp_ban(user_id)
            await self.bot.db.add_history_event(
                user_id,
                "unbanned",
                reason="Expiration automatique du ban temporaire",
            )
            target_label = await resolve_user_label(self.bot, user_id, guild)
            await self._send_log(
                build_unban_log_embed(
                    user_id=user_id,
                    reason=f"Expiration du ban temporaire (initial : {entry.get('reason') or 'N/A'})",
                    automatic=True,
                    target_label=target_label,
                )
            )
            logger.info("Débannissement automatique exécuté pour user_id=%s", user_id)

    @check_temp_bans.before_loop
    async def before_check_temp_bans(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="pending",
        description="Liste les membres toujours présents sans le rôle membre.",
    )
    @admin_only_check()
    async def pending_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Serveur introuvable.", ephemeral=True)
            return

        member_role = guild.get_role(self.bot.config.member_role_id)
        if member_role is None:
            await interaction.followup.send(
                f"Rôle membre introuvable (`{self.bot.config.member_role_id}`).",
                ephemeral=True,
            )
            return

        pending_members = [
            m for m in guild.members if not m.bot and member_role not in m.roles
        ]

        if not pending_members:
            await interaction.followup.send(
                "Aucun membre en attente de validation actuellement.",
                ephemeral=True,
            )
            return

        entries: list[tuple[int, float, str]] = []
        for member in pending_members:
            req = await self.bot.db.get_pending_request_by_user(member.id)
            if req is None:
                req = await self.bot.db.get_latest_request_by_user(member.id)

            risk_level = req["risk_level"] if req else "Inconnu"
            joined_ts = format_ts(member.joined_at, "R") if member.joined_at else "Inconnu"
            joined_epoch = member.joined_at.timestamp() if member.joined_at else 0.0

            jump_part = ""
            if req and req.get("message_id"):
                jump_url = (
                    f"https://discord.com/channels/{guild.id}/"
                    f"{req['channel_id']}/{req['message_id']}"
                )
                jump_part = f" · [Voir la fiche]({jump_url})"

            line = (
                f"• {format_user_searchable(member)} — "
                f"Arrivée {joined_ts} · Risque : **{risk_level}**{jump_part}"
            )
            entries.append((_RISK_ORDER.get(risk_level, 99), joined_epoch, line))

        entries.sort(key=lambda item: (item[0], item[1]))
        lines = [item[2] for item in entries]

        # Split safely to stay under Discord 4096 description limit
        chunks: list[str] = []
        current = ""
        for line in lines:
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > 3800:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)

        embeds = []
        total = len(pending_members)
        for idx, chunk in enumerate(chunks[:5], start=1):
            title = (
                f"⏳ Membres en attente ({total})"
                if len(chunks) == 1
                else f"⏳ Membres en attente ({total}) — {idx}/{len(chunks)}"
            )
            embeds.append(
                discord.Embed(
                    title=title,
                    description=chunk,
                    color=COLOR_INFO,
                    timestamp=datetime.now(timezone.utc),
                )
            )

        await interaction.followup.send(embeds=embeds, ephemeral=True)

    @app_commands.command(
        name="banlist",
        description="Affiche la liste des bannissements temporaires actifs.",
    )
    @admin_only_check()
    async def banlist_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        bans = await self.bot.db.get_active_temp_bans()
        if not bans:
            await interaction.followup.send(
                "Aucun bannissement temporaire actif.",
                ephemeral=True,
            )
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in bans[:25]:
            reason = truncate(row.get("reason") or "Aucune raison", 120)
            target_label = await resolve_user_label(self.bot, row["user_id"], guild)
            actor_label = await resolve_user_label(self.bot, row["actor_id"], guild)
            lines.append(
                f"• {target_label} — "
                f"Expire {format_ts(row['expires_at'], 'R')} ({format_ts(row['expires_at'], 'F')})\n"
                f"  ↳ Par {actor_label} · Raison : {reason}"
            )

        embed = discord.Embed(
            title=f"🔨 Bannissements temporaires actifs ({len(bans)})",
            description=truncate("\n".join(lines), 4000),
            color=COLOR_WARN,
            timestamp=datetime.now(timezone.utc),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="unban",
        description="Débannit manuellement un utilisateur par son ID et nettoie la base.",
    )
    @app_commands.describe(user_id="ID Discord (ou mention) de l'utilisateur à débannir")
    @admin_only_check()
    async def unban_command(
        self,
        interaction: discord.Interaction,
        user_id: str,
    ) -> None:
        match = _ID_EXTRACT_RE.search(user_id)
        if not match:
            await interaction.response.send_message(
                "ID utilisateur invalide. Fournissez un identifiant Discord numérique.",
                ephemeral=True,
            )
            return

        target_id = int(match.group(1))
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Serveur introuvable.", ephemeral=True)
            return

        was_banned_on_guild = True
        try:
            await guild.unban(
                discord.Object(id=target_id),
                reason=f"Débannissement manuel par {interaction.user}",
            )
        except discord.NotFound:
            was_banned_on_guild = False
        except discord.Forbidden:
            await interaction.followup.send(
                "Permission insuffisante pour débannir cet utilisateur.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Erreur HTTP : {exc}", ephemeral=True)
            return

        removed_temp = await self.bot.db.remove_temp_ban(target_id)
        if not was_banned_on_guild and not removed_temp:
            await interaction.followup.send(
                f"L'utilisateur `{target_id}` n'est ni banni sur le serveur, ni présent dans les temp-bans.",
                ephemeral=True,
            )
            return

        target_label = await resolve_user_label(self.bot, target_id, guild)
        actor_label = format_user_searchable(interaction.user)

        await self.bot.db.add_history_event(
            target_id,
            "unbanned",
            actor_id=interaction.user.id,
            reason="Débannissement manuel (/unban)",
        )
        await self._send_log(
            build_unban_log_embed(
                user_id=target_id,
                reason="Débannissement manuel via /unban",
                automatic=False,
                actor_id=interaction.user.id,
                target_label=target_label,
                actor_label=actor_label,
            )
        )

        status_detail = "débanni du serveur" if was_banned_on_guild else "retiré de la base temp-bans"
        await interaction.followup.send(
            f"Utilisateur {target_label} {status_detail}.",
            ephemeral=True,
        )

    # ------------------------------------------------------------------
    # Watchlist / Blacklist groups & Inviter audit
    # ------------------------------------------------------------------

    watchlist_group = app_commands.Group(
        name="watchlist",
        description="Gère la Watchlist (alerte rouge sur la fiche sans sanction auto).",
    )
    blacklist_group = app_commands.Group(
        name="blacklist",
        description="Gère la Blacklist (ban ou kick automatique immédiat à l'arrivée).",
    )

    @watchlist_group.command(name="add", description="Ajoute une entrée à la Watchlist.")
    @app_commands.describe(
        match_type="Type de critère",
        value="ID Discord, mot-clé de pseudo, ou hash d'avatar",
        reason="Raison de la surveillance",
    )
    @app_commands.choices(match_type=_MATCH_TYPE_CHOICES)
    @admin_only_check()
    async def watchlist_add(
        self,
        interaction: discord.Interaction,
        match_type: app_commands.Choice[str],
        value: str,
        reason: str,
    ) -> None:
        try:
            normalized = _normalize_watch_value(match_type.value, value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        entry_id = await self.bot.db.add_watch_entry(
            list_type="watchlist",
            match_type=match_type.value,
            match_value=normalized,
            action="alert",
            reason=reason.strip(),
            added_by=interaction.user.id,
        )
        await interaction.followup.send(
            f"🚨 Entrée Watchlist `#{entry_id}` enregistrée : `{match_type.value}` = `{normalized}`\n"
            f"**Raison :** {reason.strip()}",
            ephemeral=True,
        )

    @watchlist_group.command(name="remove", description="Supprime une entrée de la Watchlist.")
    @app_commands.describe(entry_id="Numéro de l'entrée Watchlist (#ID)")
    @admin_only_check()
    async def watchlist_remove(self, interaction: discord.Interaction, entry_id: int) -> None:
        removed = await self.bot.db.remove_watch_entry(entry_id, list_type="watchlist")
        if removed:
            await interaction.response.send_message(
                f"Entrée Watchlist `#{entry_id}` supprimée.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"Aucune entrée Watchlist trouvée avec l'ID `#{entry_id}`.",
                ephemeral=True,
            )

    @watchlist_group.command(name="list", description="Liste les entrées actives de la Watchlist.")
    @admin_only_check()
    async def watchlist_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.list_watch_entries("watchlist")
        if not entries:
            await interaction.followup.send("La Watchlist est vide.", ephemeral=True)
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in entries[:25]:
            val_display = (
                await resolve_user_label(self.bot, int(row["match_value"]), guild)
                if row["match_type"] == "user_id"
                else f"`{row['match_value']}`"
            )
            reason = truncate(row.get("reason") or "Aucune raison", 100)
            lines.append(
                f"• `#{row['id']}` [`{row['match_type']}`] {val_display} — {reason} ({format_ts(row['created_at'], 'R')})"
            )

        embed = discord.Embed(
            title=f"🚨 Watchlist ({len(entries)})",
            description=truncate("\n".join(lines), 4000),
            color=COLOR_WARN,
            timestamp=datetime.now(timezone.utc),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @blacklist_group.command(name="add", description="Ajoute une entrée à la Blacklist.")
    @app_commands.describe(
        match_type="Type de critère",
        value="ID Discord, mot-clé de pseudo, ou hash d'avatar",
        reason="Raison (envoyée en anglais dans le MP avant la sanction)",
        action="Sanction automatique à appliquer (Ban par défaut)",
    )
    @app_commands.choices(match_type=_MATCH_TYPE_CHOICES, action=_BLACKLIST_ACTION_CHOICES)
    @admin_only_check()
    async def blacklist_add(
        self,
        interaction: discord.Interaction,
        match_type: app_commands.Choice[str],
        value: str,
        reason: str,
        action: app_commands.Choice[str] | None = None,
    ) -> None:
        try:
            normalized = _normalize_watch_value(match_type.value, value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        selected_action = action.value if action else "ban"
        entry_id = await self.bot.db.add_watch_entry(
            list_type="blacklist",
            match_type=match_type.value,
            match_value=normalized,
            action=selected_action,
            reason=reason.strip(),
            added_by=interaction.user.id,
        )
        await interaction.followup.send(
            f"⛔ Entrée Blacklist `#{entry_id}` enregistrée (`{selected_action}`) : "
            f"`{match_type.value}` = `{normalized}`\n"
            f"**Raison :** {reason.strip()}",
            ephemeral=True,
        )

    @blacklist_group.command(name="remove", description="Supprime une entrée de la Blacklist.")
    @app_commands.describe(entry_id="Numéro de l'entrée Blacklist (#ID)")
    @admin_only_check()
    async def blacklist_remove(self, interaction: discord.Interaction, entry_id: int) -> None:
        removed = await self.bot.db.remove_watch_entry(entry_id, list_type="blacklist")
        if removed:
            await interaction.response.send_message(
                f"Entrée Blacklist `#{entry_id}` supprimée.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"Aucune entrée Blacklist trouvée avec l'ID `#{entry_id}`.",
                ephemeral=True,
            )

    @blacklist_group.command(name="list", description="Liste les entrées actives de la Blacklist.")
    @admin_only_check()
    async def blacklist_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.list_watch_entries("blacklist")
        if not entries:
            await interaction.followup.send("La Blacklist est vide.", ephemeral=True)
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in entries[:25]:
            val_display = (
                await resolve_user_label(self.bot, int(row["match_value"]), guild)
                if row["match_type"] == "user_id"
                else f"`{row['match_value']}`"
            )
            reason = truncate(row.get("reason") or "Aucune raison", 100)
            lines.append(
                f"• `#{row['id']}` [`{row['action'].upper()}` · `{row['match_type']}`] "
                f"{val_display} — {reason} ({format_ts(row['created_at'], 'R')})"
            )

        embed = discord.Embed(
            title=f"⛔ Blacklist ({len(entries)})",
            description=truncate("\n".join(lines), 4000),
            color=discord.Color.from_rgb(231, 76, 60),
            timestamp=datetime.now(timezone.utc),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="inviter",
        description="Audit complet d'un inviteur (comptes amenés, statuts et taux de fiabilité).",
    )
    @app_commands.describe(user="Membre ou ID Discord de l'inviteur à auditer")
    @admin_only_check()
    async def inviter_command(
        self,
        interaction: discord.Interaction,
        user: discord.User,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        rows = await self.bot.db.get_inviter_audit(user.id)
        inviter_label = format_user_searchable(user)

        if not rows:
            await interaction.followup.send(
                f"Aucun membre enregistré comme ayant été invité par {inviter_label}.",
                ephemeral=True,
            )
            return

        status_badges = {
            "pending": "⏳ En attente",
            "accepted": "✅ Accepté",
            "kicked": "👢 Refusé",
            "banned": "🔨 Banni",
            "left": "🚪 Parti",
        }

        accepted_cnt = 0
        flagged_cnt = 0
        pending_cnt = 0
        lines: list[str] = []

        for row in rows:
            status = row.get("latest_status")
            if row.get("ever_banned") or status == "banned":
                flagged_cnt += 1
            elif row.get("ever_kicked") or status == "kicked":
                flagged_cnt += 1
            elif row.get("ever_accepted") or status == "accepted":
                accepted_cnt += 1
            elif status == "pending":
                pending_cnt += 1

            if len(lines) < 25:
                label = await resolve_user_label(self.bot, row["user_id"], guild)
                badge = status_badges.get(status or "", status or "Inconnu")
                code_txt = f"`{row['invite_code']}`" if row.get("invite_code") else "code inconnu"
                lines.append(
                    f"• {label} — {badge} · {code_txt} ({format_ts(row['last_join_at'], 'R')})"
                )

        decided = accepted_cnt + flagged_cnt
        reliability = f"{round((accepted_cnt / decided) * 100)}%" if decided > 0 else "N/A"

        embed = discord.Embed(
            title=f"📊 Audit inviteur — {user.name}",
            color=COLOR_WARN if flagged_cnt > 0 else COLOR_INFO,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(
            name="Résumé",
            value=(
                f"**Inviteur :** {inviter_label}\n"
                f"**Total amenés :** {len(rows)} · **Fiabilité :** {reliability}\n"
                f"**Acceptés :** {accepted_cnt} · **En attente :** {pending_cnt} · "
                f"**Refusés/Bannis :** {flagged_cnt}"
            ),
            inline=False,
        )
        if len(rows) > 25:
            lines.append(f"*… et {len(rows) - 25} autre(s) compte(s).*")
        embed.add_field(
            name="Comptes invités",
            value=truncate("\n".join(lines), 1000),
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(ModerationCog(bot))
