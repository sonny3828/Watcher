"""Invite tracking and member join/leave logging cog."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from utils.embeds import (
    build_invite_log_embed,
    build_member_join_log_embed,
    build_member_leave_log_embed,
    build_profile_change_embed,
    build_watch_alert_embed,
)
from utils.helpers import format_ts, resolve_user_label

if TYPE_CHECKING:
    from bot import WatcherBot

logger = logging.getLogger("watcher.invites")


def _format_duration_delta(joined_at: datetime | None) -> str:
    if joined_at is None:
        return "Inconnu"
    delta = datetime.now(timezone.utc) - joined_at
    total_seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append(f"{days}j")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{seconds}s")
    return f"{' '.join(parts)} (arrivé {format_ts(joined_at, 'R')})"


class InvitesCog(commands.Cog):
    """Tracks server invites and logs all member joins/leaves."""

    def __init__(self, bot: WatcherBot) -> None:
        self.bot = bot
        self._invites: dict[int, dict[str, dict[str, Any]]] = {}
        self._vanity_uses: dict[int, int] = {}

    async def _send_log(self, embed: discord.Embed) -> None:
        channel = self.bot.get_channel(self.bot.config.logs_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.bot.config.logs_channel_id)
            except (discord.HTTPException, discord.Forbidden):
                logger.warning("Impossible de récupérer LOGS_CHANNEL_ID=%s", self.bot.config.logs_channel_id)
                return
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(embed=embed)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.error("Échec d'envoi du log dans LOGS_CHANNEL_ID : %s", exc)

    async def refresh_guild_invites(self, guild: discord.Guild) -> None:
        """Load or refresh invite cache for the given guild."""
        if guild.id != self.bot.config.guild_id:
            return
        try:
            invites = await guild.invites()
        except discord.Forbidden:
            logger.warning("Permission 'Manage Guild' manquante pour lire les invitations.")
            return
        except discord.HTTPException as exc:
            logger.error("Erreur HTTP lors du chargement des invitations : %s", exc)
            return

        self._invites[guild.id] = {
            inv.code: {
                "uses": inv.uses or 0,
                "inviter_id": inv.inviter.id if inv.inviter else None,
                "max_uses": inv.max_uses,
                "channel_id": inv.channel.id if inv.channel else None,
            }
            for inv in invites
        }

        if "VANITY_URL" in guild.features:
            try:
                vanity = await guild.vanity_invite()
                self._vanity_uses[guild.id] = vanity.uses or 0
            except (discord.Forbidden, discord.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if guild is not None:
            await self.refresh_guild_invites(guild)
            logger.info(
                "Cache d'invitations initialisé (%d invitation(s)).",
                len(self._invites.get(guild.id, {})),
            )

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild is None or invite.guild.id != self.bot.config.guild_id:
            return
        guild_cache = self._invites.setdefault(invite.guild.id, {})
        guild_cache[invite.code] = {
            "uses": invite.uses or 0,
            "inviter_id": invite.inviter.id if invite.inviter else None,
            "max_uses": invite.max_uses,
            "channel_id": invite.channel.id if invite.channel else None,
        }

        if invite.inviter is not None:
            avatar_hash = invite.inviter.avatar.key if invite.inviter.avatar else None
            await self.bot.db.upsert_user_profile(
                invite.inviter.id,
                invite.inviter.name,
                getattr(invite.inviter, "global_name", None),
                avatar_hash,
            )

        channel_obj = invite.channel if isinstance(invite.channel, discord.abc.GuildChannel) else None
        embed = build_invite_log_embed(
            action="create",
            code=invite.code,
            inviter=invite.inviter,
            channel=channel_obj,
            max_uses=invite.max_uses,
            expires_at=invite.expires_at,
        )
        await self._send_log(embed)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild is None or invite.guild.id != self.bot.config.guild_id:
            return
        guild_cache = self._invites.setdefault(invite.guild.id, {})
        cached = guild_cache.pop(invite.code, None)

        inviter: discord.abc.User | None = invite.inviter
        inviter_label: str | None = None
        if inviter is None and cached and cached.get("inviter_id"):
            inviter_label = await resolve_user_label(
                self.bot, cached["inviter_id"], invite.guild
            )

        embed = build_invite_log_embed(
            action="delete",
            code=invite.code,
            inviter=inviter,
            inviter_label=inviter_label,
        )
        await self._send_log(embed)

    async def _resolve_used_invite(self, guild: discord.Guild) -> dict[str, Any]:
        """Compare current guild invites with cached invites to identify the one used."""
        old_cache = self._invites.get(guild.id, {})
        resolved: dict[str, Any] = {
            "code": None,
            "inviter_id": None,
            "uses": None,
            "source": "unknown",
        }

        try:
            current_invites = await guild.invites()
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Impossible de comparer les invitations à l'arrivée : %s", exc)
            return resolved

        new_cache: dict[str, dict[str, Any]] = {}
        matched_invite: discord.Invite | None = None

        for inv in current_invites:
            uses = inv.uses or 0
            new_cache[inv.code] = {
                "uses": uses,
                "inviter_id": inv.inviter.id if inv.inviter else None,
                "max_uses": inv.max_uses,
                "channel_id": inv.channel.id if inv.channel else None,
            }
            old_entry = old_cache.get(inv.code)
            if old_entry is not None and uses > old_entry["uses"]:
                matched_invite = inv
            elif old_entry is None and uses == 1:
                matched_invite = inv

        if matched_invite is not None:
            resolved = {
                "code": matched_invite.code,
                "inviter_id": matched_invite.inviter.id if matched_invite.inviter else None,
                "uses": matched_invite.uses,
                "source": "invite",
            }
        else:
            # Handle 1-use / expiring invite that disappeared immediately upon use
            disappeared = [
                (code, data)
                for code, data in old_cache.items()
                if code not in new_cache and data.get("max_uses") and data["uses"] + 1 >= data["max_uses"]
            ]
            if len(disappeared) == 1:
                code, data = disappeared[0]
                resolved = {
                    "code": code,
                    "inviter_id": data.get("inviter_id"),
                    "uses": data["uses"] + 1,
                    "source": "invite",
                }
            elif "VANITY_URL" in guild.features:
                try:
                    vanity = await guild.vanity_invite()
                    prev_vanity = self._vanity_uses.get(guild.id, 0)
                    current_vanity = vanity.uses or 0
                    self._vanity_uses[guild.id] = current_vanity
                    if current_vanity > prev_vanity:
                        resolved = {
                            "code": vanity.code,
                            "inviter_id": None,
                            "uses": current_vanity,
                            "source": "vanity",
                        }
                except (discord.Forbidden, discord.HTTPException):
                    pass

        self._invites[guild.id] = new_cache
        return resolved

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self.bot.config.guild_id or member.bot:
            return

        avatar_hash = member.avatar.key if member.avatar else None
        await self.bot.db.upsert_user_profile(
            member.id,
            member.name,
            getattr(member, "global_name", None),
            avatar_hash,
        )

        invite_info = await self._resolve_used_invite(member.guild)

        await self.bot.db.add_history_event(
            member.id,
            "join",
            invite_code=invite_info.get("code"),
            inviter_id=invite_info.get("inviter_id"),
        )

        inviter_label: str | None = None
        if invite_info.get("inviter_id"):
            inviter_label = await resolve_user_label(
                self.bot, invite_info["inviter_id"], member.guild
            )

        await self._send_log(
            build_member_join_log_embed(member, invite_info, inviter_label=inviter_label)
        )

        # Hand off resolved invite context cleanly to GatekeeperCog
        self.bot.dispatch("member_join_resolved", member, invite_info)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.guild.id != self.bot.config.guild_id or member.bot:
            return

        avatar_hash = member.avatar.key if member.avatar else None
        await self.bot.db.upsert_user_profile(
            member.id,
            member.name,
            getattr(member, "global_name", None),
            avatar_hash,
        )
        await self.bot.db.add_history_event(member.id, "leave")

        roles = [role.mention for role in member.roles if role != member.guild.default_role]
        roles_text = ", ".join(roles) if roles else "Aucun"
        duration_text = _format_duration_delta(member.joined_at)

        await self._send_log(build_member_leave_log_embed(member, duration_text, roles_text))

    async def _process_profile_changes(
        self,
        *,
        user: discord.abc.User,
        guild: discord.Guild,
        changes: list[tuple[str, str | None, str | None]],
        nick: str | None = None,
    ) -> None:
        if not changes:
            return

        avatar_hash = user.avatar.key if user.avatar else None
        await self.bot.db.upsert_user_profile(
            user.id,
            user.name,
            getattr(user, "global_name", None),
            avatar_hash,
        )

        for field, old_val, new_val in changes:
            await self.bot.db.add_profile_change(user.id, field, old_val, new_val)

        await self._send_log(
            build_profile_change_embed(
                user,
                changes,
                new_avatar_url=user.display_avatar.url,
            )
        )

        matches = await self.bot.db.match_watch_entries(
            user_id=user.id,
            username=user.name,
            global_name=getattr(user, "global_name", None),
            nick=nick,
            avatar_hash=avatar_hash,
        )
        if matches:
            await self._send_log(
                build_watch_alert_embed(
                    user=user,
                    matches=matches,
                    context="Changement d'identité détecté sur un membre déjà présent (alerte uniquement).",
                )
            )

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if after.bot:
            return
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            return
        member = guild.get_member(after.id)
        if member is None:
            return

        changes: list[tuple[str, str | None, str | None]] = []
        if before.name != after.name:
            changes.append(("username", before.name, after.name))
        if getattr(before, "global_name", None) != getattr(after, "global_name", None):
            changes.append(
                (
                    "global_name",
                    getattr(before, "global_name", None),
                    getattr(after, "global_name", None),
                )
            )
        old_av = before.avatar.key if before.avatar else None
        new_av = after.avatar.key if after.avatar else None
        if old_av != new_av:
            changes.append(("avatar", old_av, new_av))

        await self._process_profile_changes(
            user=after,
            guild=guild,
            changes=changes,
            nick=member.nick,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.guild.id != self.bot.config.guild_id or after.bot:
            return
        if before.nick == after.nick:
            return

        await self._process_profile_changes(
            user=after,
            guild=after.guild,
            changes=[("nick", before.nick, after.nick)],
            nick=after.nick,
        )


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(InvitesCog(bot))
