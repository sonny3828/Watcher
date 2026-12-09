"""Gatekeeper entry validation cog with persistent DynamicItem buttons and modals."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from utils.embeds import build_gatekeeper_embed, build_watch_alert_embed
from utils.helpers import (
    calculate_risk,
    format_duration_en,
    format_user_searchable,
    is_admin,
    parse_duration,
    resolve_user_label,
)

if TYPE_CHECKING:
    from bot import WatcherBot
    from cogs.osint import OSINTCog

logger = logging.getLogger("watcher.gatekeeper")

_BUTTON_STYLES: dict[str, tuple[str, discord.ButtonStyle, str]] = {
    "accept": ("Accepter", discord.ButtonStyle.success, "✅"),
    "kick": ("Refuser / Kick", discord.ButtonStyle.secondary, "👢"),
    "ban": ("Bannir", discord.ButtonStyle.danger, "🔨"),
    "osint": ("OSINT / Enquête", discord.ButtonStyle.primary, "🔍"),
    "note": ("Note", discord.ButtonStyle.secondary, "📝"),
}


async def _resolve_user(bot: WatcherBot, guild: discord.Guild | None, user_id: int) -> discord.abc.User | None:
    if guild is not None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
    user = bot.get_user(user_id)
    if user is not None:
        return user
    try:
        return await bot.fetch_user(user_id)
    except (discord.NotFound, discord.HTTPException):
        return None


async def _send_dm_safe(user: discord.abc.User | None, message: str) -> str:
    """Attempt to send a DM and return a short French status string."""
    if user is None:
        return "Non envoyé (utilisateur introuvable)"
    try:
        await user.send(message)
        return "Envoyé"
    except discord.Forbidden:
        return "Bloqué (MPs fermés)"
    except discord.HTTPException:
        return "Échec d'envoi"


async def _collect_entry_alerts(
    bot: WatcherBot,
    user: discord.abc.User,
    guild: discord.Guild | None,
    avatar_hash: str | None,
) -> tuple[list[str], bool]:
    """Collect Watchlist hits and automatic Alt-Check alerts for an entry."""
    alerts: list[str] = []
    force_high_risk = False

    nick = user.nick if isinstance(user, discord.Member) else None
    matches = await bot.db.match_watch_entries(
        user_id=user.id,
        username=user.name,
        global_name=getattr(user, "global_name", None),
        nick=nick,
        avatar_hash=avatar_hash,
    )
    for m in matches:
        if m["list_type"] == "watchlist":
            force_high_risk = True
            reason_txt = m.get("reason") or "Aucune raison"
            alerts.append(
                f"**Watchlist #{m['id']}** (`{m['match_type']}` = `{m['match_value']}`) — {reason_txt}"
            )

    same_avatar = await bot.db.find_users_by_avatar_hash(avatar_hash, user.id)
    if same_avatar:
        force_high_risk = True
        labels = [
            format_user_searchable(
                user_id=r["user_id"],
                fallback_username=r.get("username"),
                fallback_global_name=r.get("global_name"),
            )
            for r in same_avatar[:3]
        ]
        alerts.append("**Même hash d'avatar que :** " + ", ".join(labels))

    similar_flagged = await bot.db.find_similar_flagged_users(user.name, user.id)
    if similar_flagged:
        force_high_risk = True
        labels = [
            f"{format_user_searchable(user_id=r['user_id'], fallback_username=r['username'], fallback_global_name=r['global_name'])} "
            f"({r['event_type']}, {int(r['similarity'] * 100)}%)"
            for r in similar_flagged[:3]
        ]
        alerts.append("**Pseudo proche d'un compte refusé/banni :** " + " ; ".join(labels))

    return alerts, force_high_risk


async def _refresh_request_message(
    bot: WatcherBot,
    request_row: dict[str, Any],
    *,
    duration: str | None = None,
    interaction_message: discord.Message | None = None,
) -> None:
    """Rebuild embed + view from SQLite row and update the Discord message."""
    guild = bot.get_guild(request_row["guild_id"])
    user = await _resolve_user(bot, guild, request_row["user_id"])
    if user is None:
        return

    history_summary = await bot.db.get_user_history_summary(request_row["user_id"])
    inviter_flagged = await bot.db.get_inviter_flagged_count(request_row.get("inviter_id"))

    try:
        risk_reasons = json.loads(request_row.get("risk_reasons") or "[]")
    except json.JSONDecodeError:
        risk_reasons = []

    inviter_id = request_row.get("inviter_id")
    handled_by = request_row.get("handled_by")
    inviter_label = await resolve_user_label(bot, inviter_id, guild) if inviter_id else None
    handled_by_label = await resolve_user_label(bot, handled_by, guild) if handled_by else None
    avatar_hash = user.avatar.key if user.avatar else None
    alerts, _ = await _collect_entry_alerts(bot, user, guild, avatar_hash)

    embed = build_gatekeeper_embed(
        request_id=request_row["id"],
        user=user,
        risk_level=request_row["risk_level"],
        risk_reasons=risk_reasons,
        history_summary=history_summary,
        inviter_flagged=inviter_flagged,
        invite_code=request_row.get("invite_code"),
        inviter_id=inviter_id,
        inviter_label=inviter_label,
        status=request_row["status"],
        handled_by=handled_by,
        handled_by_label=handled_by_label,
        reason=request_row.get("reason"),
        duration=duration,
        dm_status=request_row.get("dm_status"),
        note=request_row.get("note"),
        alerts=alerts,
        created_at=request_row.get("created_at"),
    )
    resolved = request_row["status"] != "pending"
    view = GatekeeperView(request_id=request_row["id"], user_id=request_row["user_id"], resolved=resolved)

    msg = interaction_message
    if msg is None and request_row.get("message_id"):
        channel = bot.get_channel(request_row["channel_id"])
        if channel is None:
            try:
                channel = await bot.fetch_channel(request_row["channel_id"])
            except (discord.HTTPException, discord.Forbidden):
                channel = None
        if isinstance(channel, discord.abc.Messageable):
            try:
                msg = await channel.fetch_message(request_row["message_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                msg = None

    if msg is not None:
        try:
            await msg.edit(embed=embed, view=view)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Impossible de mettre à jour la fiche #%s : %s", request_row["id"], exc)


class KickReasonModal(discord.ui.Modal, title="Refuser et expulser le membre"):
    """Modal asking for kick reason before sending DM and kicking."""

    reason_input = discord.ui.TextInput(
        label="Raison du refus / kick",
        style=discord.TextStyle.paragraph,
        placeholder="Ex : Profil suspect ou non conforme aux critères du serveur.",
        required=True,
        max_length=500,
    )

    def __init__(self, request_id: int) -> None:
        super().__init__(timeout=None)
        self.request_id = request_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True)

        req = await bot.db.get_request(self.request_id)
        if req is None:
            await interaction.followup.send("Demande introuvable en base de données.", ephemeral=True)
            return
        if req["status"] != "pending":
            await interaction.followup.send(
                f"Cette demande a déjà été traitée (statut : `{req['status']}`).",
                ephemeral=True,
            )
            return

        guild = interaction.guild or bot.get_guild(bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Serveur introuvable.", ephemeral=True)
            return

        reason = self.reason_input.value.strip()
        user_id = req["user_id"]
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.HTTPException):
                member = None

        await bot.db.upsert_user_profile(
            interaction.user.id,
            interaction.user.name,
            getattr(interaction.user, "global_name", None),
            interaction.user.avatar.key if interaction.user.avatar else None,
        )

        dm_target: discord.abc.User | None = member or await _resolve_user(bot, guild, user_id)
        dm_status = await _send_dm_safe(
            dm_target,
            f"Your access request for **{guild.name}** has been declined.\n"
            f"**Reason:** {reason}",
        )

        kick_note = ""
        if member is not None:
            try:
                await member.kick(reason=f"Refus Gatekeeper par {interaction.user} : {reason}")
            except discord.Forbidden:
                await interaction.followup.send(
                    "Permission insuffisante pour expulser ce membre (vérifiez la hiérarchie des rôles).",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as exc:
                await interaction.followup.send(f"Erreur lors du kick : {exc}", ephemeral=True)
                return
        else:
            kick_note = " (membre déjà absent du serveur)"

        await bot.db.update_request_status(
            self.request_id,
            "kicked",
            handled_by=interaction.user.id,
            reason=reason,
            dm_status=dm_status,
        )
        await bot.db.add_history_event(
            user_id,
            "kicked",
            actor_id=interaction.user.id,
            reason=reason,
        )

        updated = await bot.db.get_request(self.request_id)
        if updated:
            await _refresh_request_message(bot, updated, interaction_message=interaction.message)

        await interaction.followup.send(
            f"Demande #{self.request_id} refusée{kick_note}. MP : **{dm_status}**.",
            ephemeral=True,
        )


class BanModal(discord.ui.Modal, title="Bannir le membre"):
    """Modal asking for ban duration and reason."""

    duration_input = discord.ui.TextInput(
        label="Durée (1h, 24h, 7d, 30d, ou perm)",
        placeholder="Ex : 7d ou perm",
        default="perm",
        required=True,
        max_length=20,
    )
    reason_input = discord.ui.TextInput(
        label="Raison du bannissement",
        style=discord.TextStyle.paragraph,
        placeholder="Ex : Double compte avéré / comportement malveillant.",
        required=True,
        max_length=500,
    )

    def __init__(self, request_id: int) -> None:
        super().__init__(timeout=None)
        self.request_id = request_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]
        try:
            delta, duration_label = parse_duration(self.duration_input.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        req = await bot.db.get_request(self.request_id)
        if req is None:
            await interaction.followup.send("Demande introuvable en base de données.", ephemeral=True)
            return
        if req["status"] != "pending":
            await interaction.followup.send(
                f"Cette demande a déjà été traitée (statut : `{req['status']}`).",
                ephemeral=True,
            )
            return

        guild = interaction.guild or bot.get_guild(bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Serveur introuvable.", ephemeral=True)
            return

        await bot.db.upsert_user_profile(
            interaction.user.id,
            interaction.user.name,
            getattr(interaction.user, "global_name", None),
            interaction.user.avatar.key if interaction.user.avatar else None,
        )

        reason = self.reason_input.value.strip()
        user_id = req["user_id"]
        user_obj = await _resolve_user(bot, guild, user_id)
        duration_en = format_duration_en(delta)

        dm_status = await _send_dm_safe(
            user_obj,
            f"You have been banned from **{guild.name}**.\n"
            f"**Duration:** {duration_en}\n"
            f"**Reason:** {reason}",
        )

        try:
            await guild.ban(
                discord.Object(id=user_id),
                reason=f"Ban Gatekeeper ({duration_label}) par {interaction.user} : {reason}",
                delete_message_seconds=0,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "Permission insuffisante pour bannir cet utilisateur (vérifiez la hiérarchie des rôles).",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Erreur lors du bannissement : {exc}", ephemeral=True)
            return

        if delta is not None:
            expires_at = int(time.time() + delta.total_seconds())
            await bot.db.add_temp_ban(
                user_id=user_id,
                guild_id=guild.id,
                actor_id=interaction.user.id,
                reason=reason,
                expires_at=expires_at,
            )
        else:
            await bot.db.remove_temp_ban(user_id)

        await bot.db.update_request_status(
            self.request_id,
            "banned",
            handled_by=interaction.user.id,
            reason=reason,
            dm_status=dm_status,
        )
        await bot.db.add_history_event(
            user_id,
            "banned",
            actor_id=interaction.user.id,
            reason=reason,
            duration=duration_label,
        )

        updated = await bot.db.get_request(self.request_id)
        if updated:
            await _refresh_request_message(
                bot,
                updated,
                duration=duration_label,
                interaction_message=interaction.message,
            )

        await interaction.followup.send(
            f"Utilisateur <@{user_id}> banni (**{duration_label}**). MP : **{dm_status}**.",
            ephemeral=True,
        )


class NoteModal(discord.ui.Modal, title="Note admin sur la demande"):
    """Modal allowing admins to add, edit, or clear a private note on a pending request."""

    note_input = discord.ui.TextInput(
        label="Note privée (laisser vide pour effacer)",
        style=discord.TextStyle.paragraph,
        placeholder="Ex : En attente de vérification vocale ou confirmation d'un membre.",
        required=False,
        max_length=500,
    )

    def __init__(self, request_id: int, current_note: str = "") -> None:
        super().__init__(timeout=None)
        self.request_id = request_id
        self.note_input.default = current_note

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True)

        req = await bot.db.get_request(self.request_id)
        if req is None:
            await interaction.followup.send("Demande introuvable.", ephemeral=True)
            return

        await bot.db.update_request_note(self.request_id, self.note_input.value)
        updated = await bot.db.get_request(self.request_id)
        if updated:
            await _refresh_request_message(bot, updated, interaction_message=interaction.message)

        await interaction.followup.send("Note mise à jour sur la fiche.", ephemeral=True)


class GatekeeperButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gk:(?P<action>accept|kick|ban|osint|note):(?P<target_id>\d+)",
):
    """Persistent DynamicItem button surviving bot restarts indefinitely."""

    def __init__(
        self,
        action: str,
        target_id: int,
        *,
        disabled: bool = False,
    ) -> None:
        label, style, emoji = _BUTTON_STYLES[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"gk:{action}:{target_id}",
                disabled=disabled,
            )
        )
        self.action = action
        self.target_id = target_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> GatekeeperButton:
        action = match.group("action")
        target_id = int(match.group("target_id"))
        disabled = getattr(item, "disabled", False)
        return cls(action=action, target_id=target_id, disabled=disabled)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]
        if is_admin(interaction.user, bot.config.admin_role_id, bot.config.admin_user_ids):
            return True
        await interaction.response.send_message(
            "Accès refusé : vous devez être administrateur pour utiliser ces contrôles.",
            ephemeral=True,
        )
        return False

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]

        if self.action == "osint":
            osint_cog: OSINTCog | None = bot.get_cog("OSINTCog")  # type: ignore[assignment]
            if osint_cog is None:
                await interaction.response.send_message(
                    "Module OSINT indisponible.", ephemeral=True
                )
                return
            await osint_cog.run_osint_report(interaction, self.target_id)
            return

        req = await bot.db.get_request(self.target_id)
        if req is None:
            await interaction.response.send_message(
                "Demande introuvable en base de données.", ephemeral=True
            )
            return

        if self.action == "note":
            await interaction.response.send_modal(
                NoteModal(request_id=req["id"], current_note=req.get("note") or "")
            )
            return

        if req["status"] != "pending":
            await interaction.response.send_message(
                f"Cette demande a déjà été clôturée (`{req['status']}`).",
                ephemeral=True,
            )
            return

        if self.action == "kick":
            await interaction.response.send_modal(KickReasonModal(request_id=req["id"]))
            return

        if self.action == "ban":
            await interaction.response.send_modal(BanModal(request_id=req["id"]))
            return

        if self.action == "accept":
            await self._handle_accept(interaction, bot, req)

    async def _handle_accept(
        self,
        interaction: discord.Interaction,
        bot: WatcherBot,
        req: dict[str, Any],
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or bot.get_guild(bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Serveur introuvable.", ephemeral=True)
            return

        user_id = req["user_id"]
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.HTTPException):
                member = None

        if member is None:
            await bot.db.update_request_status(
                req["id"],
                "left",
                handled_by=interaction.user.id,
            )
            updated = await bot.db.get_request(req["id"])
            if updated:
                await _refresh_request_message(bot, updated, interaction_message=interaction.message)
            await interaction.followup.send(
                "Ce membre a quitté le serveur avant d'être validé.",
                ephemeral=True,
            )
            return

        role = guild.get_role(bot.config.member_role_id)
        if role is None:
            await interaction.followup.send(
                f"Rôle membre introuvable (`MEMBER_ROLE_ID={bot.config.member_role_id}`).",
                ephemeral=True,
            )
            return

        try:
            await member.add_roles(role, reason=f"Validé par {interaction.user}")
        except discord.Forbidden:
            await interaction.followup.send(
                "Permission insuffisante pour attribuer le rôle membre (vérifiez la position du rôle du bot).",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Erreur lors de l'attribution du rôle : {exc}", ephemeral=True
            )
            return

        await bot.db.upsert_user_profile(
            interaction.user.id,
            interaction.user.name,
            getattr(interaction.user, "global_name", None),
            interaction.user.avatar.key if interaction.user.avatar else None,
        )

        dm_status = await _send_dm_safe(
            member,
            f"Your access to **{guild.name}** has been approved.",
        )

        await bot.db.update_request_status(
            req["id"],
            "accepted",
            handled_by=interaction.user.id,
            dm_status=dm_status,
        )
        await bot.db.add_history_event(
            user_id,
            "accepted",
            actor_id=interaction.user.id,
        )

        updated = await bot.db.get_request(req["id"])
        if updated:
            await _refresh_request_message(bot, updated, interaction_message=interaction.message)

        await interaction.followup.send(
            f"{member.mention} a été accepté et a reçu le rôle {role.mention}. MP : **{dm_status}**.",
            ephemeral=True,
        )


class GatekeeperView(discord.ui.View):
    """Persistent action bar attached to each Gatekeeper entry embed."""

    def __init__(self, *, request_id: int, user_id: int, resolved: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(GatekeeperButton("accept", request_id, disabled=resolved))
        self.add_item(GatekeeperButton("kick", request_id, disabled=resolved))
        self.add_item(GatekeeperButton("ban", request_id, disabled=resolved))
        # OSINT remains available even after the request is resolved
        self.add_item(GatekeeperButton("osint", user_id, disabled=False))
        self.add_item(GatekeeperButton("note", request_id, disabled=resolved))


class GatekeeperCog(commands.Cog):
    """Manages arrival validation embeds in GATEKEEPER_CHANNEL_ID."""

    def __init__(self, bot: WatcherBot) -> None:
        self.bot = bot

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
                logger.error("Impossible d'envoyer le log gatekeeper : %s", exc)

    @commands.Cog.listener("on_member_join_resolved")
    async def on_member_join_resolved(
        self,
        member: discord.Member,
        invite_info: dict[str, Any],
    ) -> None:
        if member.guild.id != self.bot.config.guild_id or member.bot:
            return

        avatar_hash = member.avatar.key if member.avatar else None
        await self.bot.db.upsert_user_profile(
            member.id,
            member.name,
            getattr(member, "global_name", None),
            avatar_hash,
        )

        # Check Blacklist first for immediate automatic ban or kick
        matches = await self.bot.db.match_watch_entries(
            user_id=member.id,
            username=member.name,
            global_name=getattr(member, "global_name", None),
            nick=member.nick,
            avatar_hash=avatar_hash,
        )
        blacklist_matches = [m for m in matches if m["list_type"] == "blacklist"]
        if blacklist_matches:
            action = "ban" if any(m.get("action") == "ban" for m in blacklist_matches) else "kick"
            reasons = [m["reason"] for m in blacklist_matches if m.get("reason")]
            combined_reason = "; ".join(reasons) if reasons else "Blacklisted account"

            if action == "ban":
                dm_status = await _send_dm_safe(
                    member,
                    f"You have been banned from **{member.guild.name}**.\n"
                    f"**Duration:** Permanent\n"
                    f"**Reason:** {combined_reason}",
                )
                try:
                    await member.guild.ban(
                        member,
                        reason=f"Blacklist auto-ban : {combined_reason}",
                        delete_message_seconds=0,
                    )
                    action_taken = "Ban permanent automatique"
                    await self.bot.db.add_history_event(
                        member.id,
                        "banned",
                        reason=f"[Blacklist] {combined_reason}",
                        duration="Permanent",
                    )
                except (discord.Forbidden, discord.HTTPException) as exc:
                    action_taken = f"Échec du ban auto ({exc})"
                    logger.error("Échec blacklist auto-ban pour %s : %s", member.id, exc)
            else:
                dm_status = await _send_dm_safe(
                    member,
                    f"Your access request for **{member.guild.name}** has been declined.\n"
                    f"**Reason:** {combined_reason}",
                )
                try:
                    await member.kick(reason=f"Blacklist auto-kick : {combined_reason}")
                    action_taken = "Kick automatique"
                    await self.bot.db.add_history_event(
                        member.id,
                        "kicked",
                        reason=f"[Blacklist] {combined_reason}",
                    )
                except (discord.Forbidden, discord.HTTPException) as exc:
                    action_taken = f"Échec du kick auto ({exc})"
                    logger.error("Échec blacklist auto-kick pour %s : %s", member.id, exc)

            await self._send_log(
                build_watch_alert_embed(
                    user=member,
                    matches=blacklist_matches,
                    context="Arrivée sur le serveur (sanction automatique appliquée).",
                    action_taken=action_taken,
                    dm_status=dm_status,
                )
            )
            return

        channel = self.bot.get_channel(self.bot.config.gatekeeper_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.bot.config.gatekeeper_channel_id)
            except (discord.Forbidden, discord.HTTPException):
                logger.error(
                    "Impossible d'accéder à GATEKEEPER_CHANNEL_ID=%s",
                    self.bot.config.gatekeeper_channel_id,
                )
                return

        if not isinstance(channel, discord.abc.Messageable):
            return

        invite_code = invite_info.get("code")
        inviter_id = invite_info.get("inviter_id")

        history_summary = await self.bot.db.get_user_history_summary(member.id)
        inviter_flagged = await self.bot.db.get_inviter_flagged_count(inviter_id)
        risk_level, risk_reasons = calculate_risk(member, history_summary, inviter_flagged)
        alerts, force_high_risk = await _collect_entry_alerts(
            self.bot, member, member.guild, avatar_hash
        )
        if force_high_risk:
            risk_level = "Élevé"
            if "Alerte Watchlist / Alt-Check" not in risk_reasons:
                risk_reasons.append("Alerte Watchlist / Alt-Check")

        inviter_label = (
            await resolve_user_label(self.bot, inviter_id, member.guild) if inviter_id else None
        )

        request_id = await self.bot.db.create_gatekeeper_request(
            guild_id=member.guild.id,
            user_id=member.id,
            channel_id=self.bot.config.gatekeeper_channel_id,
            risk_level=risk_level,
            risk_reasons=risk_reasons,
            invite_code=invite_code,
            inviter_id=inviter_id,
        )

        embed = build_gatekeeper_embed(
            request_id=request_id,
            user=member,
            risk_level=risk_level,
            risk_reasons=risk_reasons,
            history_summary=history_summary,
            inviter_flagged=inviter_flagged,
            invite_code=invite_code,
            inviter_id=inviter_id,
            inviter_label=inviter_label,
            status="pending",
            alerts=alerts,
        )
        view = GatekeeperView(request_id=request_id, user_id=member.id, resolved=False)

        try:
            message = await channel.send(embed=embed, view=view)
            await self.bot.db.set_request_message_id(request_id, message.id)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.error("Impossible de poster la fiche #%s : %s", request_id, exc)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.guild.id != self.bot.config.guild_id or member.bot:
            return

        pending = await self.bot.db.get_pending_request_by_user(member.id)
        if pending is None:
            return

        await self.bot.db.update_request_status(pending["id"], "left")
        updated = await self.bot.db.get_request(pending["id"])
        if updated:
            await _refresh_request_message(self.bot, updated)


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(GatekeeperCog(bot))
