"""Shared helpers: admin checks, duration parsing, flags, timestamps, and Alt-Check."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord import app_commands

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)

_UNIT_MAP: dict[str, tuple[str, int]] = {
    "m": ("minute", 60),
    "h": ("heure", 3600),
    "d": ("jour", 86400),
    "w": ("semaine", 604800),
}

_FLAG_LABELS: dict[str, str] = {
    "staff": "Staff Discord",
    "partner": "Partenaire",
    "hypesquad": "HypeSquad Events",
    "bug_hunter": "Bug Hunter (Niv. 1)",
    "bug_hunter_level_2": "Bug Hunter (Niv. 2)",
    "hypesquad_bravery": "Bravery",
    "hypesquad_brilliance": "Brilliance",
    "hypesquad_balance": "Balance",
    "early_supporter": "Early Supporter",
    "verified_bot_developer": "Développeur Bot Vérifié",
    "early_verified_bot_developer": "Développeur Bot Vérifié (Early)",
    "discord_certified_moderator": "Modérateur Certifié",
    "active_developer": "Active Developer",
}


def is_admin(
    member: discord.abc.User,
    admin_role_id: int | None = None,
    admin_user_ids: frozenset[int] | set[int] = frozenset(),
) -> bool:
    """Return True if the user is in admin_user_ids, has Administrator perm, or has admin_role_id."""
    if member.id in admin_user_ids:
        return True
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    if admin_role_id is not None:
        return any(role.id == admin_role_id for role in member.roles)
    return False


def admin_only_check() -> Any:
    """App command check restricting slash commands to admins."""

    async def predicate(interaction: discord.Interaction) -> bool:
        config = getattr(interaction.client, "config", None)
        if config is None:
            return False
        if is_admin(interaction.user, config.admin_role_id, config.admin_user_ids):
            return True
        raise app_commands.CheckFailure("Accès refusé : permission administrateur requise.")

    return app_commands.check(predicate)


def parse_duration(raw: str) -> tuple[timedelta | None, str]:
    """Parse durations like '1h', '24h', '7d', '30d', or 'perm' / 'permanent'."""
    cleaned = raw.strip().lower()
    if cleaned in {"perm", "permanent", "inf", "forever"}:
        return None, "Permanent"

    match = _DURATION_RE.match(cleaned)
    if not match:
        raise ValueError(
            "Durée invalide. Exemples acceptés : `1h`, `24h`, `7d`, `30d`, `perm`."
        )

    amount = int(match.group(1))
    unit = match.group(2).lower()
    if amount <= 0:
        raise ValueError("La durée doit être supérieure à 0.")

    unit_name, multiplier = _UNIT_MAP[unit]
    total_seconds = amount * multiplier
    # Discord/reasonable cap: 10 years
    if total_seconds > 10 * 365 * 86400:
        raise ValueError("La durée est trop longue (utilisez `perm` pour un ban permanent).")

    plural = "s" if amount > 1 else ""
    return timedelta(seconds=total_seconds), f"{amount} {unit_name}{plural}"


def format_public_flags(flags: discord.PublicUserFlags) -> list[str]:
    """Return human-readable French labels for active public Discord flags."""
    active: list[str] = []
    for attr, label in _FLAG_LABELS.items():
        if getattr(flags, attr, False):
            active.append(label)
    return active


def format_ts(value: datetime | int | float, style: str = "R") -> str:
    """Format a datetime or UNIX timestamp into Discord dynamic timestamp markup."""
    if isinstance(value, datetime):
        epoch = int(value.timestamp())
    else:
        epoch = int(value)
    return f"<t:{epoch}:{style}>"


def calculate_risk(
    user: discord.abc.User,
    history_summary: dict[str, int],
    inviter_flagged: int,
) -> tuple[str, list[str]]:
    """Compute Alt-Check risk level ('Faible', 'Modéré', 'Élevé') and reasons."""
    score = 0
    reasons: list[str] = []

    now = datetime.now(timezone.utc)
    age = now - user.created_at
    if age < timedelta(days=7):
        score += 3
        reasons.append("Compte < 7 jours")
    elif age < timedelta(days=30):
        score += 1
        reasons.append("Compte < 30 jours")

    if user.avatar is None:
        score += 1
        reasons.append("Avatar par défaut")

    flags = format_public_flags(user.public_flags)
    if not flags:
        score += 1
        reasons.append("Aucun badge")

    kicks = history_summary.get("kicks", 0)
    bans = history_summary.get("bans", 0)
    if kicks > 0 or bans > 0:
        score += 3
        reasons.append(f"Antécédent ({kicks} kick, {bans} ban)")

    if inviter_flagged > 0:
        score += 2
        reasons.append(f"Inviteur lié à {inviter_flagged} compte(s) refusé(s)/banni(s)")

    if score >= 4:
        level = "Élevé"
    elif score >= 2:
        level = "Modéré"
    else:
        level = "Faible"

    return level, reasons


def format_duration_en(delta: timedelta | None) -> str:
    """Format a timedelta into neutral English (e.g. '7 days', 'Permanent')."""
    if delta is None:
        return "Permanent"
    total_seconds = max(60, int(delta.total_seconds()))
    if total_seconds % 604800 == 0:
        amount, unit = total_seconds // 604800, "week"
    elif total_seconds % 86400 == 0:
        amount, unit = total_seconds // 86400, "day"
    elif total_seconds % 3600 == 0:
        amount, unit = total_seconds // 3600, "hour"
    else:
        amount, unit = max(1, total_seconds // 60), "minute"
    plural = "s" if amount > 1 else ""
    return f"{amount} {unit}{plural}"


def format_user_searchable(
    user: discord.abc.User | None = None,
    *,
    user_id: int | None = None,
    fallback_username: str | None = None,
    fallback_global_name: str | None = None,
) -> str:
    """Format a user with plain-text username + mention + ID for Discord searchability."""
    uid = user.id if user is not None else user_id
    uname = user.name if user is not None else fallback_username
    gname = getattr(user, "global_name", None) if user is not None else fallback_global_name

    if uid is None:
        return uname or "Inconnu"

    if uname:
        if gname and gname.strip() and gname != uname:
            return f"{uname} ({gname}) · <@{uid}> (`{uid}`)"
        return f"{uname} · <@{uid}> (`{uid}`)"
    return f"<@{uid}> (`{uid}`)"


async def resolve_user_label(
    bot: Any,
    user_id: int | None,
    guild: discord.Guild | None = None,
) -> str:
    """Resolve a searchable user label from guild cache, bot cache, SQLite, or Discord API."""
    if not user_id:
        return "Inconnu"

    user: discord.abc.User | None = guild.get_member(user_id) if guild is not None else None
    if user is None:
        user = bot.get_user(user_id)

    if user is not None:
        return format_user_searchable(user)

    db = getattr(bot, "db", None)
    if db is not None:
        profile = await db.get_user_profile(user_id)
        if profile is not None:
            return format_user_searchable(
                user_id=user_id,
                fallback_username=profile.get("username"),
                fallback_global_name=profile.get("global_name"),
            )

    try:
        fetched = await bot.fetch_user(user_id)
        if db is not None:
            avatar_hash = fetched.avatar.key if fetched.avatar else None
            await db.upsert_user_profile(
                fetched.id,
                fetched.name,
                getattr(fetched, "global_name", None),
                avatar_hash,
            )
        return format_user_searchable(fetched)
    except (discord.NotFound, discord.HTTPException):
        return format_user_searchable(user_id=user_id)


def has_suspicious_homoglyphs(text: str | None) -> bool:
    """Detect mixed ASCII Latin letters with Cyrillic or Greek lookalike characters."""
    if not text:
        return False
    has_latin = any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in text)
    has_cyrillic = any("\u0400" <= ch <= "\u04FF" for ch in text)
    has_greek = any("\u0370" <= ch <= "\u03FF" for ch in text)
    return has_latin and (has_cyrillic or has_greek)


def truncate(text: str, limit: int = 900) -> str:
    """Truncate text cleanly to fit inside Discord embed limits."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."
