"""Compact, readable Discord embed builders for Watcher."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import discord

from utils.helpers import format_public_flags, format_ts, format_user_searchable, truncate

COLOR_PENDING = discord.Color.from_rgb(88, 101, 242)   # Bleu sobre (en attente)
COLOR_ACCEPTED = discord.Color.from_rgb(46, 204, 113)  # Vert
COLOR_KICKED = discord.Color.from_rgb(149, 165, 166)   # Gris
COLOR_BANNED = discord.Color.from_rgb(231, 76, 60)     # Rouge
COLOR_LEFT = discord.Color.from_rgb(96, 105, 117)      # Gris foncé
COLOR_INFO = discord.Color.from_rgb(52, 152, 219)      # Bleu OSINT / info
COLOR_WARN = discord.Color.from_rgb(230, 126, 34)      # Orange log

_RISK_BADGE = {
    "Low": "🟢 Low",
    "Moderate": "🟠 Moderate",
    "High": "🔴 High",
    "Faible": "🟢 Low",
    "Modéré": "🟠 Moderate",
    "Élevé": "🔴 High",
}

_STATUS_STYLE = {
    "pending": (COLOR_PENDING, "⏳ Pending"),
    "accepted": (COLOR_ACCEPTED, "✅ Accepted"),
    "kicked": (COLOR_KICKED, "👢 Declined (Kick)"),
    "banned": (COLOR_BANNED, "🔨 Banned"),
    "left": (COLOR_LEFT, "🚪 Left before review"),
}


def build_gatekeeper_embed(
    *,
    request_id: int,
    user: discord.abc.User,
    risk_level: str,
    risk_reasons: list[str],
    history_summary: dict[str, int],
    inviter_flagged: int,
    invite_code: str | None = None,
    inviter_id: int | None = None,
    inviter_label: str | None = None,
    status: str = "pending",
    handled_by: int | None = None,
    handled_by_label: str | None = None,
    reason: str | None = None,
    duration: str | None = None,
    dm_status: str | None = None,
    note: str | None = None,
    alerts: list[str] | None = None,
    created_at: int | None = None,
) -> discord.Embed:
    """Build or rebuild a compact Gatekeeper entry embed."""
    color, status_label = _STATUS_STYLE.get(status, (COLOR_PENDING, status))
    user_label = format_user_searchable(user)

    embed = discord.Embed(
        title=f"Request #{request_id} — {user.name}",
        color=color,
        timestamp=datetime.fromtimestamp(created_at, tz=timezone.utc)
        if created_at
        else datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)

    # Identity & Account (compact 2 inline fields)
    avatar_note = "Default Discord avatar" if user.avatar is None else "Custom avatar"
    badges = format_public_flags(user.public_flags)
    badges_str = ", ".join(badges) if badges else "None"

    embed.add_field(
        name="Account",
        value=(
            f"{user_label}\n"
            f"Avatar: {avatar_note}\n"
            f"Badges: {badges_str}"
        ),
        inline=True,
    )

    embed.add_field(
        name="Account Created",
        value=(
            f"{format_ts(user.created_at, 'F')}\n"
            f"({format_ts(user.created_at, 'R')})"
        ),
        inline=True,
    )

    # Invite & Internal History
    if invite_code and inviter_id:
        resolved_inviter = inviter_label or format_user_searchable(user_id=inviter_id)
        invite_line = f"`{invite_code}` by {resolved_inviter}"
    elif invite_code:
        invite_line = f"`{invite_code}` (unknown inviter)"
    else:
        invite_line = "Unknown / Custom vanity link"

    if inviter_flagged > 0:
        invite_line += f"\n⚠️ Inviter linked to **{inviter_flagged}** declined/banned account(s)"

    joins = history_summary.get("joins", 0)
    leaves = history_summary.get("leaves", 0)
    kicks = history_summary.get("kicks", 0)
    bans = history_summary.get("bans", 0)
    if joins <= 1 and leaves == 0 and kicks == 0 and bans == 0:
        history_line = "First known visit"
    else:
        history_line = (
            f"{joins} join(s) · {leaves} leave(s) · "
            f"{kicks} declined · {bans} ban(s)"
        )

    risk_display = _RISK_BADGE.get(risk_level, risk_level)
    reasons_text = f" ({', '.join(risk_reasons)})" if risk_reasons else ""

    embed.add_field(
        name="Analysis & Traceability",
        value=(
            f"**Risk:** {risk_display}{reasons_text}\n"
            f"**Invite:** {invite_line}\n"
            f"**History:** {history_line}"
        ),
        inline=False,
    )

    if alerts:
        embed.add_field(
            name="🚨 Alerts (Watchlist / Alt-Check)",
            value=truncate("\n".join(f"• {a}" for a in alerts), 950),
            inline=False,
        )

    # Status
    status_lines = [status_label]
    if handled_by:
        resolved_actor = handled_by_label or format_user_searchable(user_id=handled_by)
        status_lines[0] += f" by {resolved_actor}"
    if duration:
        status_lines.append(f"**Duration:** {duration}")
    if reason:
        status_lines.append(f"**Reason:** {truncate(reason, 400)}")
    if dm_status:
        status_lines.append(f"**DM:** {dm_status}")

    embed.add_field(name="Status", value="\n".join(status_lines), inline=False)

    if note:
        embed.add_field(name="📝 Admin Note", value=truncate(note, 500), inline=False)

    embed.set_footer(text=f"User ID: {user.id} • Request #{request_id}")
    return embed


def build_invite_log_embed(
    *,
    action: str,
    code: str,
    inviter: discord.abc.User | None,
    inviter_label: str | None = None,
    channel: discord.abc.GuildChannel | None = None,
    max_uses: int | None = None,
    expires_at: datetime | None = None,
) -> discord.Embed:
    """Compact log embed for invite create/delete."""
    is_create = action == "create"
    embed = discord.Embed(
        title="🔗 Invite Created" if is_create else "🗑️ Invite Deleted",
        color=COLOR_INFO if is_create else COLOR_WARN,
        timestamp=datetime.now(timezone.utc),
    )
    if inviter is not None:
        inviter_str = format_user_searchable(inviter)
    elif inviter_label:
        inviter_str = inviter_label
    else:
        inviter_str = "Unknown"
    lines = [f"**Code:** `{code}`", f"**Creator:** {inviter_str}"]
    if channel is not None:
        lines.append(f"**Channel:** {channel.mention}")
    if max_uses is not None:
        lines.append(f"**Max Uses:** {max_uses if max_uses > 0 else 'Unlimited'}")
    if expires_at is not None:
        lines.append(f"**Expires:** {format_ts(expires_at, 'R')} ({format_ts(expires_at, 'F')})")
    elif is_create:
        lines.append("**Expires:** Never")

    embed.description = "\n".join(lines)
    return embed


def build_member_join_log_embed(
    member: discord.Member,
    invite_info: dict[str, Any],
    *,
    inviter_label: str | None = None,
) -> discord.Embed:
    """Compact log embed when a member joins."""
    embed = discord.Embed(
        title="📥 Member Joined",
        color=COLOR_ACCEPTED,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)

    code = invite_info.get("code")
    inviter_id = invite_info.get("inviter_id")
    uses = invite_info.get("uses")
    source = invite_info.get("source", "unknown")

    if code and inviter_id:
        resolved_inviter = inviter_label or format_user_searchable(user_id=inviter_id)
        inv_text = f"`{code}` by {resolved_inviter}"
        if uses is not None:
            inv_text += f" — {uses} use(s)"
    elif source == "vanity":
        inv_text = f"Vanity URL (`{code or 'vanity'}`)"
    else:
        inv_text = "Unknown / Custom link"

    embed.description = (
        f"**Member:** {format_user_searchable(member)}\n"
        f"**Account Created:** {format_ts(member.created_at, 'R')} ({format_ts(member.created_at, 'F')})\n"
        f"**Invite:** {inv_text}"
    )
    return embed


def build_member_leave_log_embed(
    member: discord.Member,
    duration_text: str,
    roles_text: str,
) -> discord.Embed:
    """Compact log embed when a member leaves."""
    embed = discord.Embed(
        title="📤 Member Left",
        color=COLOR_LEFT,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.description = (
        f"**Member:** {format_user_searchable(member)}\n"
        f"**Time in server:** {duration_text}\n"
        f"**Roles:** {roles_text}"
    )
    return embed


def build_unban_log_embed(
    *,
    user_id: int,
    reason: str,
    automatic: bool,
    actor_id: int | None = None,
    target_label: str | None = None,
    actor_label: str | None = None,
) -> discord.Embed:
    """Compact log embed for temp-ban expiration or manual unban."""
    title = "🔓 Automatic Unban" if automatic else "🔓 Manual Unban"
    embed = discord.Embed(
        title=title,
        color=COLOR_INFO,
        timestamp=datetime.now(timezone.utc),
    )
    resolved_target = target_label or format_user_searchable(user_id=user_id)
    lines = [f"**User:** {resolved_target}"]
    if actor_id or actor_label:
        resolved_actor = actor_label or format_user_searchable(user_id=actor_id)
        lines.append(f"**By:** {resolved_actor}")
    lines.append(f"**Reason:** {reason}")
    embed.description = "\n".join(lines)
    return embed


_PROFILE_FIELD_LABELS = {
    "username": "Username",
    "global_name": "Display Name",
    "nick": "Server Nickname",
    "avatar": "Avatar",
}


def build_profile_change_embed(
    user: discord.abc.User,
    changes: list[tuple[str, str | None, str | None]],
    *,
    new_avatar_url: str | None = None,
) -> discord.Embed:
    """Compact log embed for username / global_name / nickname / avatar changes."""
    embed = discord.Embed(
        title="🪪 Identity Change Detected",
        color=COLOR_INFO,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=new_avatar_url or user.display_avatar.url)

    lines = [f"**Member:** {format_user_searchable(user)}"]
    for field, old_val, new_val in changes:
        label = _PROFILE_FIELD_LABELS.get(field, field)
        old_txt = old_val or "*None*"
        new_txt = new_val or "*None*"
        if field == "avatar":
            old_txt = f"`{old_val}`" if old_val else "*Default*"
            new_txt = f"`{new_val}`" if new_val else "*Default*"
        lines.append(f"• **{label}:** {old_txt} → {new_txt}")

    embed.description = truncate("\n".join(lines), 3900)
    return embed


def build_watch_alert_embed(
    *,
    user: discord.abc.User,
    matches: list[dict[str, Any]],
    context: str,
    action_taken: str | None = None,
    dm_status: str | None = None,
) -> discord.Embed:
    """Compact alert embed when a user matches Watchlist or Blacklist."""
    has_blacklist = any(m["list_type"] == "blacklist" for m in matches)
    title = "⛔ Blacklist Alert" if has_blacklist else "🚨 Watchlist Alert"
    color = COLOR_BANNED if has_blacklist else COLOR_WARN

    embed = discord.Embed(
        title=title,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)

    lines = [
        f"**Account:** {format_user_searchable(user)}",
        f"**Context:** {context}",
    ]
    if action_taken:
        lines.append(f"**Automatic Action:** {action_taken}")
    if dm_status:
        lines.append(f"**DM:** {dm_status}")

    match_lines: list[str] = []
    for m in matches[:8]:
        badge = "Blacklist" if m["list_type"] == "blacklist" else "Watchlist"
        reason = m.get("reason") or "No reason provided"
        match_lines.append(
            f"• `#{m['id']}` [{badge}] `{m['match_type']}` = `{m['match_value']}` — {truncate(reason, 120)}"
        )

    embed.description = "\n".join(lines)
    embed.add_field(
        name="Match(es)",
        value=truncate("\n".join(match_lines), 1000),
        inline=False,
    )
    return embed
