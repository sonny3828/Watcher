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
    "Faible": "🟢 Faible",
    "Modéré": "🟠 Modéré",
    "Élevé": "🔴 Élevé",
}

_STATUS_STYLE = {
    "pending": (COLOR_PENDING, "⏳ En attente"),
    "accepted": (COLOR_ACCEPTED, "✅ Accepté"),
    "kicked": (COLOR_KICKED, "👢 Refusé (Kick)"),
    "banned": (COLOR_BANNED, "🔨 Banni"),
    "left": (COLOR_LEFT, "🚪 A quitté avant validation"),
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
        title=f"Demande #{request_id} — {user.name}",
        color=color,
        timestamp=datetime.fromtimestamp(created_at, tz=timezone.utc)
        if created_at
        else datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)

    # Identité & Compte (compact sur 2 blocs inline)
    avatar_note = "Avatar par défaut Discord" if user.avatar is None else "Avatar personnalisé"
    badges = format_public_flags(user.public_flags)
    badges_str = ", ".join(badges) if badges else "Aucun"

    embed.add_field(
        name="Compte",
        value=(
            f"{user_label}\n"
            f"Avatar : {avatar_note}\n"
            f"Badges : {badges_str}"
        ),
        inline=True,
    )

    embed.add_field(
        name="Création du compte",
        value=(
            f"{format_ts(user.created_at, 'F')}\n"
            f"({format_ts(user.created_at, 'R')})"
        ),
        inline=True,
    )

    # Invitation & Historique interne
    if invite_code and inviter_id:
        resolved_inviter = inviter_label or format_user_searchable(user_id=inviter_id)
        invite_line = f"`{invite_code}` par {resolved_inviter}"
    elif invite_code:
        invite_line = f"`{invite_code}` (inviteur inconnu)"
    else:
        invite_line = "Inconnue / Lien personnalisé"

    if inviter_flagged > 0:
        invite_line += f"\n⚠️ Inviteur lié à **{inviter_flagged}** compte(s) refusé(s)/banni(s)"

    joins = history_summary.get("joins", 0)
    leaves = history_summary.get("leaves", 0)
    kicks = history_summary.get("kicks", 0)
    bans = history_summary.get("bans", 0)
    if joins <= 1 and leaves == 0 and kicks == 0 and bans == 0:
        history_line = "Première venue connue"
    else:
        history_line = (
            f"{joins} arrivée(s) · {leaves} départ(s) · "
            f"{kicks} refus · {bans} ban(s)"
        )

    risk_display = _RISK_BADGE.get(risk_level, risk_level)
    reasons_text = f" ({', '.join(risk_reasons)})" if risk_reasons else ""

    embed.add_field(
        name="Analyse & Traçabilité",
        value=(
            f"**Risque :** {risk_display}{reasons_text}\n"
            f"**Invitation :** {invite_line}\n"
            f"**Historique :** {history_line}"
        ),
        inline=False,
    )

    if alerts:
        embed.add_field(
            name="🚨 Alertes (Watchlist / Alt-Check)",
            value=truncate("\n".join(f"• {a}" for a in alerts), 950),
            inline=False,
        )

    # Statut
    status_lines = [status_label]
    if handled_by:
        resolved_actor = handled_by_label or format_user_searchable(user_id=handled_by)
        status_lines[0] += f" par {resolved_actor}"
    if duration:
        status_lines.append(f"**Durée :** {duration}")
    if reason:
        status_lines.append(f"**Raison :** {truncate(reason, 400)}")
    if dm_status:
        status_lines.append(f"**MP :** {dm_status}")

    embed.add_field(name="Statut", value="\n".join(status_lines), inline=False)

    if note:
        embed.add_field(name="📝 Note admin", value=truncate(note, 500), inline=False)

    embed.set_footer(text=f"User ID: {user.id} • Demande #{request_id}")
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
        title="🔗 Invitation créée" if is_create else "🗑️ Invitation supprimée",
        color=COLOR_INFO if is_create else COLOR_WARN,
        timestamp=datetime.now(timezone.utc),
    )
    if inviter is not None:
        inviter_str = format_user_searchable(inviter)
    elif inviter_label:
        inviter_str = inviter_label
    else:
        inviter_str = "Inconnu"
    lines = [f"**Code :** `{code}`", f"**Créateur :** {inviter_str}"]
    if channel is not None:
        lines.append(f"**Salon :** {channel.mention}")
    if max_uses is not None:
        lines.append(f"**Max utilisations :** {max_uses if max_uses > 0 else 'Illimité'}")
    if expires_at is not None:
        lines.append(f"**Expire :** {format_ts(expires_at, 'R')} ({format_ts(expires_at, 'F')})")
    elif is_create:
        lines.append("**Expire :** Jamais")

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
        title="📥 Arrivée d'un membre",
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
        inv_text = f"`{code}` par {resolved_inviter}"
        if uses is not None:
            inv_text += f" — {uses} utilisation(s)"
    elif source == "vanity":
        inv_text = f"URL personnalisée (`{code or 'vanity'}`)"
    else:
        inv_text = "Inconnue / Lien personnalisé"

    embed.description = (
        f"**Membre :** {format_user_searchable(member)}\n"
        f"**Compte créé :** {format_ts(member.created_at, 'R')} ({format_ts(member.created_at, 'F')})\n"
        f"**Invitation :** {inv_text}"
    )
    return embed


def build_member_leave_log_embed(
    member: discord.Member,
    duration_text: str,
    roles_text: str,
) -> discord.Embed:
    """Compact log embed when a member leaves."""
    embed = discord.Embed(
        title="📤 Départ d'un membre",
        color=COLOR_LEFT,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.description = (
        f"**Membre :** {format_user_searchable(member)}\n"
        f"**Temps passé :** {duration_text}\n"
        f"**Rôles :** {roles_text}"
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
    title = "🔓 Débannissement automatique" if automatic else "🔓 Débannissement manuel"
    embed = discord.Embed(
        title=title,
        color=COLOR_INFO,
        timestamp=datetime.now(timezone.utc),
    )
    resolved_target = target_label or format_user_searchable(user_id=user_id)
    lines = [f"**Utilisateur :** {resolved_target}"]
    if actor_id or actor_label:
        resolved_actor = actor_label or format_user_searchable(user_id=actor_id)
        lines.append(f"**Par :** {resolved_actor}")
    lines.append(f"**Raison :** {reason}")
    embed.description = "\n".join(lines)
    return embed


_PROFILE_FIELD_LABELS = {
    "username": "Username",
    "global_name": "Nom d'affichage",
    "nick": "Pseudo serveur",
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
        title="🪪 Changement d'identité détecté",
        color=COLOR_INFO,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=new_avatar_url or user.display_avatar.url)

    lines = [f"**Membre :** {format_user_searchable(user)}"]
    for field, old_val, new_val in changes:
        label = _PROFILE_FIELD_LABELS.get(field, field)
        old_txt = old_val or "*Aucun*"
        new_txt = new_val or "*Aucun*"
        if field == "avatar":
            old_txt = f"`{old_val}`" if old_val else "*Défaut*"
            new_txt = f"`{new_val}`" if new_val else "*Défaut*"
        lines.append(f"• **{label} :** {old_txt} → {new_txt}")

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
    title = "⛔ Alerte Blacklist" if has_blacklist else "🚨 Alerte Watchlist"
    color = COLOR_BANNED if has_blacklist else COLOR_WARN

    embed = discord.Embed(
        title=title,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)

    lines = [
        f"**Compte :** {format_user_searchable(user)}",
        f"**Contexte :** {context}",
    ]
    if action_taken:
        lines.append(f"**Action automatique :** {action_taken}")
    if dm_status:
        lines.append(f"**MP :** {dm_status}")

    match_lines: list[str] = []
    for m in matches[:8]:
        badge = "Blacklist" if m["list_type"] == "blacklist" else "Watchlist"
        reason = m.get("reason") or "Aucune raison"
        match_lines.append(
            f"• `#{m['id']}` [{badge}] `{m['match_type']}` = `{m['match_value']}` — {truncate(reason, 120)}"
        )

    embed.description = "\n".join(lines)
    embed.add_field(
        name="Correspondance(s)",
        value=truncate("\n".join(match_lines), 1000),
        inline=False,
    )
    return embed
