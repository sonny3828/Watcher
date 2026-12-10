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

_RISK_ORDER = {
    "High": 0,
    "Moderate": 1,
    "Low": 2,
    "Élevé": 0,
    "Modéré": 1,
    "Faible": 2,
}
_RISK_LABEL_MAP = {
    "High": "High",
    "Moderate": "Moderate",
    "Low": "Low",
    "Élevé": "High",
    "Modéré": "Moderate",
    "Faible": "Low",
}
_ID_EXTRACT_RE = re.compile(r"(\d{15,22})")
_AVATAR_URL_HASH_RE = re.compile(r"/avatars/\d+/(?P<hash>[a-zA-Z0-9_]+)\.")

_MATCH_TYPE_CHOICES = [
    app_commands.Choice(name="Discord ID (user_id)", value="user_id"),
    app_commands.Choice(name="Username keyword (keyword)", value="keyword"),
    app_commands.Choice(name="Avatar hash (avatar_hash)", value="avatar_hash"),
]

_BLACKLIST_ACTION_CHOICES = [
    app_commands.Choice(name="Auto permanent ban (default)", value="ban"),
    app_commands.Choice(name="Auto kick", value="kick"),
]


def _normalize_watch_value(match_type: str, raw_value: str) -> str:
    cleaned = raw_value.strip()
    if match_type == "user_id":
        m = _ID_EXTRACT_RE.search(cleaned)
        if not m:
            raise ValueError("Invalid Discord ID (expected a numeric ID or mention).")
        return m.group(1)
    if match_type == "keyword":
        if len(cleaned) < 2:
            raise ValueError("Keyword must be at least 2 characters long.")
        return cleaned.lower()
    if match_type == "avatar_hash":
        url_match = _AVATAR_URL_HASH_RE.search(cleaned)
        if url_match:
            return url_match.group("hash")
        if not re.match(r"^[A-Za-z0-9_]{6,64}$", cleaned):
            raise ValueError("Invalid avatar hash (copy it from /osint or the avatar URL).")
        return cleaned
    raise ValueError("Unknown match type.")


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
                logger.error("Failed to send moderation log: %s", exc)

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
                    reason="Automatic temporary ban expiration",
                )
            except discord.NotFound:
                # Already unbanned manually
                pass
            except discord.Forbidden:
                logger.error("Insufficient permission to unban %s.", user_id)
                continue
            except discord.HTTPException as exc:
                logger.error("HTTP error during auto-unban of %s: %s", user_id, exc)
                continue

            await self.bot.db.remove_temp_ban(user_id)
            await self.bot.db.add_history_event(
                user_id,
                "unbanned",
                reason="Automatic temporary ban expiration",
            )
            target_label = await resolve_user_label(self.bot, user_id, guild)
            await self._send_log(
                build_unban_log_embed(
                    user_id=user_id,
                    reason=f"Temporary ban expired (initial: {entry.get('reason') or 'N/A'})",
                    automatic=True,
                    target_label=target_label,
                )
            )
            logger.info("Executed automatic unban for user_id=%s", user_id)

    @check_temp_bans.before_loop
    async def before_check_temp_bans(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="pending",
        description="List members still on the server without the member role.",
    )
    @admin_only_check()
    async def pending_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Server not found.", ephemeral=True)
            return

        member_role = guild.get_role(self.bot.config.member_role_id)
        if member_role is None:
            await interaction.followup.send(
                f"Member role not found (`{self.bot.config.member_role_id}`).",
                ephemeral=True,
            )
            return

        pending_members = [
            m for m in guild.members if not m.bot and member_role not in m.roles
        ]

        if not pending_members:
            await interaction.followup.send(
                "No members are currently pending review.",
                ephemeral=True,
            )
            return

        entries: list[tuple[int, float, str]] = []
        for member in pending_members:
            req = await self.bot.db.get_pending_request_by_user(member.id)
            if req is None:
                req = await self.bot.db.get_latest_request_by_user(member.id)

            raw_risk = req["risk_level"] if req else "Unknown"
            risk_level = _RISK_LABEL_MAP.get(raw_risk, raw_risk)
            joined_ts = format_ts(member.joined_at, "R") if member.joined_at else "Unknown"
            joined_epoch = member.joined_at.timestamp() if member.joined_at else 0.0

            jump_part = ""
            if req and req.get("message_id"):
                jump_url = (
                    f"https://discord.com/channels/{guild.id}/"
                    f"{req['channel_id']}/{req['message_id']}"
                )
                jump_part = f" · [View Card]({jump_url})"

            line = (
                f"• {format_user_searchable(member)} — "
                f"Joined {joined_ts} · Risk: **{risk_level}**{jump_part}"
            )
            entries.append((_RISK_ORDER.get(raw_risk, 99), joined_epoch, line))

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
                f"⏳ Pending Members ({total})"
                if len(chunks) == 1
                else f"⏳ Pending Members ({total}) — {idx}/{len(chunks)}"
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
        description="Display the list of active temporary bans.",
    )
    @admin_only_check()
    async def banlist_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        bans = await self.bot.db.get_active_temp_bans()
        if not bans:
            await interaction.followup.send(
                "No active temporary bans.",
                ephemeral=True,
            )
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in bans[:25]:
            reason = truncate(row.get("reason") or "No reason provided", 120)
            target_label = await resolve_user_label(self.bot, row["user_id"], guild)
            actor_label = await resolve_user_label(self.bot, row["actor_id"], guild)
            lines.append(
                f"• {target_label} — "
                f"Expires {format_ts(row['expires_at'], 'R')} ({format_ts(row['expires_at'], 'F')})\n"
                f"  ↳ By {actor_label} · Reason: {reason}"
            )

        embed = discord.Embed(
            title=f"🔨 Active Temporary Bans ({len(bans)})",
            description=truncate("\n".join(lines), 4000),
            color=COLOR_WARN,
            timestamp=datetime.now(timezone.utc),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="unban",
        description="Manually unban a user by ID and clean up the temp-ban database.",
    )
    @app_commands.describe(user_id="Discord ID (or mention) of the user to unban")
    @admin_only_check()
    async def unban_command(
        self,
        interaction: discord.Interaction,
        user_id: str,
    ) -> None:
        match = _ID_EXTRACT_RE.search(user_id)
        if not match:
            await interaction.response.send_message(
                "Invalid user ID. Please provide a numeric Discord ID.",
                ephemeral=True,
            )
            return

        target_id = int(match.group(1))
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            await interaction.followup.send("Server not found.", ephemeral=True)
            return

        was_banned_on_guild = True
        try:
            await guild.unban(
                discord.Object(id=target_id),
                reason=f"Manual unban by {interaction.user}",
            )
        except discord.NotFound:
            was_banned_on_guild = False
        except discord.Forbidden:
            await interaction.followup.send(
                "Insufficient permission to unban this user.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(f"HTTP error: {exc}", ephemeral=True)
            return

        removed_temp = await self.bot.db.remove_temp_ban(target_id)
        if not was_banned_on_guild and not removed_temp:
            await interaction.followup.send(
                f"User `{target_id}` is neither banned on the server nor in the temp-bans list.",
                ephemeral=True,
            )
            return

        target_label = await resolve_user_label(self.bot, target_id, guild)
        actor_label = format_user_searchable(interaction.user)

        await self.bot.db.add_history_event(
            target_id,
            "unbanned",
            actor_id=interaction.user.id,
            reason="Manual unban (/unban)",
        )
        await self._send_log(
            build_unban_log_embed(
                user_id=target_id,
                reason="Manual unban via /unban",
                automatic=False,
                actor_id=interaction.user.id,
                target_label=target_label,
                actor_label=actor_label,
            )
        )

        status_detail = "unbanned from the server" if was_banned_on_guild else "removed from temp-bans"
        await interaction.followup.send(
            f"User {target_label} {status_detail}.",
            ephemeral=True,
        )

    # ------------------------------------------------------------------
    # Watchlist / Blacklist groups & Inviter audit
    # ------------------------------------------------------------------

    watchlist_group = app_commands.Group(
        name="watchlist",
        description="Manage the Watchlist (red alert on arrival cards without auto-punishment).",
    )
    blacklist_group = app_commands.Group(
        name="blacklist",
        description="Manage the Blacklist (automatic immediate ban or kick upon join).",
    )

    @watchlist_group.command(name="add", description="Add an entry to the Watchlist.")
    @app_commands.describe(
        match_type="Match criteria type",
        value="Discord ID, username keyword, or avatar hash",
        reason="Reason for watching",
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
            f"🚨 Watchlist entry `#{entry_id}` saved: `{match_type.value}` = `{normalized}`\n"
            f"**Reason:** {reason.strip()}",
            ephemeral=True,
        )

    @watchlist_group.command(name="remove", description="Remove an entry from the Watchlist.")
    @app_commands.describe(entry_id="Watchlist entry ID (#ID)")
    @admin_only_check()
    async def watchlist_remove(self, interaction: discord.Interaction, entry_id: int) -> None:
        removed = await self.bot.db.remove_watch_entry(entry_id, list_type="watchlist")
        if removed:
            await interaction.response.send_message(
                f"Watchlist entry `#{entry_id}` removed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"No Watchlist entry found with ID `#{entry_id}`.",
                ephemeral=True,
            )

    @watchlist_group.command(name="list", description="List active Watchlist entries.")
    @admin_only_check()
    async def watchlist_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.list_watch_entries("watchlist")
        if not entries:
            await interaction.followup.send("The Watchlist is empty.", ephemeral=True)
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in entries[:25]:
            val_display = (
                await resolve_user_label(self.bot, int(row["match_value"]), guild)
                if row["match_type"] == "user_id"
                else f"`{row['match_value']}`"
            )
            reason = truncate(row.get("reason") or "No reason provided", 100)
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

    @blacklist_group.command(name="add", description="Add an entry to the Blacklist.")
    @app_commands.describe(
        match_type="Match criteria type",
        value="Discord ID, username keyword, or avatar hash",
        reason="Reason (sent in the DM before action is taken)",
        action="Automatic action to apply (Ban by default)",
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
            f"⛔ Blacklist entry `#{entry_id}` saved (`{selected_action}`): "
            f"`{match_type.value}` = `{normalized}`\n"
            f"**Reason:** {reason.strip()}",
            ephemeral=True,
        )

    @blacklist_group.command(name="remove", description="Remove an entry from the Blacklist.")
    @app_commands.describe(entry_id="Blacklist entry ID (#ID)")
    @admin_only_check()
    async def blacklist_remove(self, interaction: discord.Interaction, entry_id: int) -> None:
        removed = await self.bot.db.remove_watch_entry(entry_id, list_type="blacklist")
        if removed:
            await interaction.response.send_message(
                f"Blacklist entry `#{entry_id}` removed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"No Blacklist entry found with ID `#{entry_id}`.",
                ephemeral=True,
            )

    @blacklist_group.command(name="list", description="List active Blacklist entries.")
    @admin_only_check()
    async def blacklist_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.list_watch_entries("blacklist")
        if not entries:
            await interaction.followup.send("The Blacklist is empty.", ephemeral=True)
            return

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)
        lines: list[str] = []
        for row in entries[:25]:
            val_display = (
                await resolve_user_label(self.bot, int(row["match_value"]), guild)
                if row["match_type"] == "user_id"
                else f"`{row['match_value']}`"
            )
            reason = truncate(row.get("reason") or "No reason provided", 100)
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
        description="Full audit of an inviter (invited accounts, statuses, and reliability rate).",
    )
    @app_commands.describe(user="Member or Discord ID of the inviter to audit")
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
                f"No members recorded as invited by {inviter_label}.",
                ephemeral=True,
            )
            return

        status_badges = {
            "pending": "⏳ Pending",
            "accepted": "✅ Accepted",
            "kicked": "👢 Declined",
            "banned": "🔨 Banned",
            "left": "🚪 Left",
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
                badge = status_badges.get(status or "", status or "Unknown")
                code_txt = f"`{row['invite_code']}`" if row.get("invite_code") else "unknown code"
                lines.append(
                    f"• {label} — {badge} · {code_txt} ({format_ts(row['last_join_at'], 'R')})"
                )

        decided = accepted_cnt + flagged_cnt
        reliability = f"{round((accepted_cnt / decided) * 100)}%" if decided > 0 else "N/A"

        embed = discord.Embed(
            title=f"📊 Inviter Audit — {user.name}",
            color=COLOR_WARN if flagged_cnt > 0 else COLOR_INFO,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(
            name="Summary",
            value=(
                f"**Inviter:** {inviter_label}\n"
                f"**Total Invited:** {len(rows)} · **Reliability:** {reliability}\n"
                f"**Accepted:** {accepted_cnt} · **Pending:** {pending_cnt} · "
                f"**Declined/Banned:** {flagged_cnt}"
            ),
            inline=False,
        )
        if len(rows) > 25:
            lines.append(f"*… and {len(rows) - 25} more account(s).*")
        embed.add_field(
            name="Invited Accounts",
            value=truncate("\n".join(lines), 1000),
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(ModerationCog(bot))
