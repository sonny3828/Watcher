"""Deep OSINT & Discord profile analysis cog."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import COLOR_INFO
from utils.helpers import (
    admin_only_check,
    format_public_flags,
    format_ts,
    format_user_searchable,
    has_suspicious_homoglyphs,
    is_admin,
    resolve_user_label,
    truncate,
)

if TYPE_CHECKING:
    from bot import WatcherBot

logger = logging.getLogger("watcher.osint")

_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{2,32}$")
_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,fr;q=0.8",
}


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    name: str
    url_template: str
    check_url_template: str | None = None
    not_found_markers: tuple[str, ...] = ()
    treat_blocked_as_potential: bool = False


_PASSIVE_PLATFORMS: tuple[PlatformSpec, ...] = (
    PlatformSpec(
        name="Steam",
        url_template="https://steamcommunity.com/id/{h}",
        not_found_markers=("the specified profile could not be found",),
    ),
    PlatformSpec(
        name="GitLab",
        url_template="https://gitlab.com/{h}",
        not_found_markers=("sign in · gitlab",),
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="Twitch",
        url_template="https://www.twitch.tv/{h}",
        check_url_template="https://m.twitch.tv/{h}",
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="Kick",
        url_template="https://kick.com/{h}",
        check_url_template="https://kick.com/api/v2/channels/{h}",
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="YouTube",
        url_template="https://www.youtube.com/@{h}",
        not_found_markers=("this page isn't available", "cette page n'est pas disponible"),
    ),
    PlatformSpec(
        name="TikTok",
        url_template="https://www.tiktok.com/@{h}",
        not_found_markers=("couldn't find this account", "couldn’t find this account"),
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="Instagram",
        url_template="https://www.instagram.com/{h}/",
        not_found_markers=("sorry, this page isn't available",),
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="X / Twitter",
        url_template="https://x.com/{h}",
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="Linktree",
        url_template="https://linktr.ee/{h}",
        not_found_markers=("the page you’re looking for doesn’t exist", "page not found"),
    ),
    PlatformSpec(
        name="Telegram",
        url_template="https://t.me/{h}",
        not_found_markers=("if you have <strong>telegram</strong>, you can contact",),
    ),
    PlatformSpec(
        name="SoundCloud",
        url_template="https://soundcloud.com/{h}",
        not_found_markers=("we can’t find that user", "we can't find that user"),
    ),
    PlatformSpec(
        name="Pinterest",
        url_template="https://www.pinterest.com/{h}/",
        not_found_markers=("user not found",),
        treat_blocked_as_potential=True,
    ),
    PlatformSpec(
        name="Keybase",
        url_template="https://keybase.io/{h}",
    ),
)

_EVENT_LABELS = {
    "join": "📥 Arrivée",
    "leave": "📤 Départ",
    "accepted": "✅ Accepté",
    "kicked": "👢 Refusé (Kick)",
    "banned": "🔨 Banni",
    "unbanned": "🔓 Débanni",
}

_CHANGE_LABELS = {
    "username": "Username",
    "global_name": "Nom global",
    "nick": "Pseudo serveur",
    "avatar": "Avatar",
}


class OSINTExportView(discord.ui.View):
    """Ephemeral view allowing admins to download the full OSINT report as .txt."""

    def __init__(self, *, dossier_text: str, filename: str) -> None:
        super().__init__(timeout=900)
        self.dossier_text = dossier_text
        self.filename = filename

    @discord.ui.button(label="Exporter (.txt)", style=discord.ButtonStyle.secondary, emoji="📄")
    async def export_txt(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[OSINTExportView],
    ) -> None:
        bot: WatcherBot = interaction.client  # type: ignore[assignment]
        if not is_admin(interaction.user, bot.config.admin_role_id, bot.config.admin_user_ids):
            await interaction.response.send_message(
                "Accès refusé : permission administrateur requise.",
                ephemeral=True,
            )
            return

        payload = io.BytesIO(self.dossier_text.encode("utf-8"))
        file = discord.File(payload, filename=self.filename)
        await interaction.response.send_message(
            f"Export généré : `{self.filename}`",
            file=file,
            ephemeral=True,
        )


async def _probe_github_api(session: aiohttp.ClientSession, handle: str) -> str | None:
    """Query GitHub public REST API for rich profile metadata."""
    url = f"https://api.github.com/users/{handle}"
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with session.get(
            url,
            headers={**_REQUEST_HEADERS, "Accept": "application/vnd.github+json"},
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            if not isinstance(data, dict) or not data.get("login"):
                return None
            parts: list[str] = []
            if data.get("name"):
                parts.append(str(data["name"]))
            if data.get("location"):
                parts.append(f"📍 {data['location']}")
            repos = data.get("public_repos")
            if repos is not None:
                parts.append(f"{repos} repo(s)")
            if data.get("created_at"):
                parts.append(f"créé en {str(data['created_at'])[:4]}")
            if data.get("bio"):
                parts.append(f"« {truncate(str(data['bio']).replace(chr(10), ' '), 60)} »")
            details = f" ({' · '.join(parts)})" if parts else ""
            return f"• [GitHub](https://github.com/{handle}){details}"
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _probe_reddit_api(session: aiohttp.ClientSession, handle: str) -> str | None:
    """Query Reddit public JSON endpoint for karma and creation year."""
    url = f"https://www.reddit.com/user/{handle}/about.json"
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with session.get(url, headers=_REQUEST_HEADERS, timeout=timeout) as resp:
            if resp.status == 404:
                return None
            if resp.status in (401, 403, 429):
                return f"• [Reddit](https://www.reddit.com/user/{handle}) *(⚠️ accès limité, à vérifier)*"
            if resp.status != 200:
                return None
            payload = await resp.json(content_type=None)
            if not isinstance(payload, dict) or payload.get("kind") != "t2":
                return None
            data = payload.get("data", {})
            if data.get("is_suspended"):
                return f"• [Reddit](https://www.reddit.com/user/{handle}) *(compte suspendu)*"
            karma = data.get("total_karma")
            created_utc = data.get("created_utc")
            meta: list[str] = []
            if karma is not None:
                meta.append(f"{karma} karma")
            if created_utc:
                year = datetime.fromtimestamp(float(created_utc), tz=timezone.utc).year
                meta.append(f"créé en {year}")
            details = f" ({' · '.join(meta)})" if meta else ""
            return f"• [Reddit](https://www.reddit.com/user/{handle}){details}"
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _probe_mojang_api(session: aiohttp.ClientSession, handle: str) -> str | None:
    """Check Minecraft Java username via Mojang public API."""
    if not re.match(r"^[A-Za-z0-9_]{3,16}$", handle):
        return None
    url = f"https://api.mojang.com/users/profiles/minecraft/{handle}"
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with session.get(url, headers=_REQUEST_HEADERS, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            if not isinstance(data, dict) or not data.get("id"):
                return None
            mc_name = data.get("name", handle)
            return f"• [Minecraft / NameMC](https://namemc.com/profile/{mc_name}) (pseudo `{mc_name}`)"
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _probe_chess_api(session: aiohttp.ClientSession, handle: str) -> str | None:
    """Check Chess.com public player API."""
    url = f"https://api.chess.com/pub/player/{handle.lower()}"
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with session.get(url, headers=_REQUEST_HEADERS, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            if not isinstance(data, dict) or not data.get("username"):
                return None
            country = str(data.get("country", "")).rsplit("/", 1)[-1]
            suffix = f" ({country})" if country else ""
            return f"• [Chess.com](https://www.chess.com/member/{data['username']}){suffix}"
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _probe_passive_platform(
    session: aiohttp.ClientSession,
    spec: PlatformSpec,
    handle: str,
) -> tuple[str, str, str] | None:
    """Check a public platform URL with a strict 3s timeout."""
    public_url = spec.url_template.format(h=handle)
    probe_url = (spec.check_url_template or spec.url_template).format(h=handle)
    timeout = aiohttp.ClientTimeout(total=3)

    try:
        async with session.get(
            probe_url,
            headers=_REQUEST_HEADERS,
            timeout=timeout,
            allow_redirects=True,
        ) as resp:
            if resp.status == 404:
                return None

            if resp.status == 200:
                if spec.not_found_markers:
                    raw = await resp.content.read(65536)
                    body_lower = raw.decode("utf-8", errors="ignore").lower()
                    if any(marker in body_lower for marker in spec.not_found_markers):
                        return None
                if spec.name == "Telegram":
                    raw = await resp.content.read(65536)
                    body_lower = raw.decode("utf-8", errors="ignore").lower()
                    if "tgme_page_title" not in body_lower:
                        return None
                return (spec.name, "found", public_url)

            if resp.status in (401, 403, 429, 999) and spec.treat_blocked_as_potential:
                return (spec.name, "potential", public_url)

            return None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None
    except Exception:
        return None


def _build_reverse_image_links(avatar_url: str) -> str:
    encoded = quote_plus(avatar_url)
    lens = f"https://lens.google.com/uploadbyurl?url={encoded}"
    yandex = f"https://yandex.com/images/search?rpt=imageview&url={encoded}"
    tineye = f"https://tineye.com/search?url={encoded}"
    bing = f"https://www.bing.com/images/search?view=detailv2&iss=sbi&q=imgurl:{encoded}"
    return (
        f"[Google Lens]({lens}) · "
        f"[Yandex Images]({yandex}) · "
        f"[TinEye]({tineye}) · "
        f"[Bing Visual]({bing})"
    )


def _build_google_dorks(username: str, user_id: int) -> str:
    q_name = quote_plus(f'"{username}"')
    q_id = quote_plus(f'"{user_id}"')
    q_discord = quote_plus(f'"{username}" discord')
    return (
        f"[Google `\"{username}\"`](https://www.google.com/search?q={q_name}) · "
        f"[Google ID `{user_id}`](https://www.google.com/search?q={q_id}) · "
        f"[Google `{username} discord`](https://www.google.com/search?q={q_discord}) · "
        f"[Discord.id Lookup](https://discord.id/?prefill={user_id})"
    )


class OSINTCog(commands.Cog):
    """Provides deep passive OSINT & Discord profile inspection."""

    def __init__(self, bot: WatcherBot) -> None:
        self.bot = bot

    async def _format_history_lines(
        self,
        history: list[dict[str, Any]],
        guild: discord.Guild | None,
    ) -> str:
        if not history:
            return "Aucun événement enregistré."

        lines: list[str] = []
        for row in history[:10]:
            label = _EVENT_LABELS.get(row["event_type"], row["event_type"])
            ts = format_ts(row["created_at"], "R")
            details: list[str] = []
            if row.get("invite_code"):
                inv_part = f"invite `{row['invite_code']}`"
                if row.get("inviter_id"):
                    inv_label = await resolve_user_label(self.bot, row["inviter_id"], guild)
                    inv_part += f" par {inv_label}"
                details.append(inv_part)
            if row.get("actor_id"):
                actor_label = await resolve_user_label(self.bot, row["actor_id"], guild)
                details.append(f"par {actor_label}")
            if row.get("duration"):
                details.append(f"durée: {row['duration']}")
            if row.get("reason"):
                details.append(f"raison: {truncate(row['reason'], 70)}")
            extra = f" — {' | '.join(details)}" if details else ""
            lines.append(f"• {label} ({ts}){extra}")

        if len(history) > 10:
            lines.append(f"*… et {len(history) - 10} autre(s) événement(s).*")
        return truncate("\n".join(lines), 1000)

    def _format_profile_changes(self, changes: list[dict[str, Any]]) -> str:
        if not changes:
            return "Aucun changement enregistré."

        lines: list[str] = []
        for row in changes[:8]:
            label = _CHANGE_LABELS.get(row["field"], row["field"])
            old_val = row.get("old_value") or "Aucun"
            new_val = row.get("new_value") or "Aucun"
            ts = format_ts(row["created_at"], "R")
            lines.append(f"• **{label}** ({ts}) : {truncate(old_val, 35)} → {truncate(new_val, 35)}")
        if len(changes) > 8:
            lines.append(f"*… et {len(changes) - 8} autre(s) changement(s).*")
        return truncate("\n".join(lines), 950)

    def _build_txt_dossier(
        self,
        *,
        user: discord.User,
        global_name: str | None,
        age_days: int,
        badges_str: str,
        nitro_str: str,
        homoglyph_str: str,
        accent_str: str,
        full_avatar_url: str,
        avatar_hash: str | None,
        banner_url: str | None,
        mutual_str: str,
        watch_matches: list[dict[str, Any]],
        same_avatar_users: list[dict[str, Any]],
        similar_flagged: list[dict[str, Any]],
        profile_changes: list[dict[str, Any]],
        history: list[dict[str, Any]],
        handle_scans: list[dict[str, Any]],
    ) -> str:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        created_str = user.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        lines = [
            "============================================================",
            f"DOSSIER OSINT WATCHER — {user.name} (ID: {user.id})",
            f"Généré le : {now_str}",
            "============================================================",
            "",
            "[1] PROFIL DISCORD",
            f"Username         : {user.name}",
            f"Global Name      : {global_name or 'Aucun'}",
            f"ID               : {user.id}",
            f"Créé le          : {created_str} ({age_days} jours)",
            f"Badges           : {badges_str}",
            f"Nitro/Cosmétique : {nitro_str}",
            f"Homoglyphes      : {homoglyph_str}",
            f"Couleur accent   : {accent_str}",
            f"Avatar Hash      : {avatar_hash or 'Défaut Discord'}",
            f"Avatar URL       : {full_avatar_url}",
            f"Bannière URL     : {banner_url or 'Aucune'}",
            f"Serveurs communs : {mutual_str}",
            "",
            "[2] CORRÉLATION & WATCHLIST / BLACKLIST",
        ]
        if watch_matches:
            for m in watch_matches:
                lines.append(
                    f"- [{m['list_type'].upper()}] #{m['id']} ({m['match_type']}={m['match_value']}, "
                    f"action={m['action']}) — {m.get('reason') or 'Aucune raison'}"
                )
        else:
            lines.append("- Aucune correspondance Watchlist/Blacklist.")

        if same_avatar_users:
            for r in same_avatar_users:
                lines.append(
                    f"- Même avatar hash que : {r.get('username')} (ID: {r['user_id']})"
                )
        else:
            lines.append("- Aucun autre compte connu avec le même avatar.")

        if similar_flagged:
            for r in similar_flagged:
                lines.append(
                    f"- Pseudo similaire à compte sanctionné : {r.get('username')} "
                    f"(ID: {r['user_id']}, {r['event_type']}, {int(r['similarity'] * 100)}%)"
                )
        else:
            lines.append("- Aucun pseudo proche parmi les comptes refusés/bannis.")

        lines.extend(["", "[3] CHANGEMENTS D'IDENTITÉ (SQLITE)"])
        if profile_changes:
            for ch in profile_changes:
                ts_str = datetime.fromtimestamp(ch["created_at"], tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )
                lines.append(
                    f"- [{ts_str}] {ch['field']} : {ch.get('old_value') or 'Aucun'} -> "
                    f"{ch.get('new_value') or 'Aucun'}"
                )
        else:
            lines.append("- Aucun changement enregistré.")

        lines.extend(["", "[4] HISTORIQUE INTERNE (SQLITE)"])
        if history:
            for row in history:
                ts_str = datetime.fromtimestamp(row["created_at"], tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )
                lines.append(
                    f"- [{ts_str}] {row['event_type']} | invite={row.get('invite_code')} | "
                    f"inviter_id={row.get('inviter_id')} | actor_id={row.get('actor_id')} | "
                    f"duration={row.get('duration')} | reason={row.get('reason')}"
                )
        else:
            lines.append("- Aucun événement enregistré.")

        lines.extend(["", "[5] OSINT EXTERNE & PIVOTS"])
        if user.avatar is not None:
            enc = quote_plus(full_avatar_url)
            lines.extend(
                [
                    f"Reverse Google Lens : https://lens.google.com/uploadbyurl?url={enc}",
                    f"Reverse Yandex      : https://yandex.com/images/search?rpt=imageview&url={enc}",
                    f"Reverse TinEye      : https://tineye.com/search?url={enc}",
                    f"Reverse Bing        : https://www.bing.com/images/search?view=detailv2&iss=sbi&q=imgurl:{enc}",
                ]
            )
        for scan in handle_scans:
            lines.append(f"\nPseudo testé : {scan['handle']}")
            for hit in scan["rich_hits"]:
                lines.append(f"  {hit}")
            for link in scan["found_links"]:
                lines.append(f"  [TROUVÉ] {link}")
            for link in scan["potential_links"]:
                lines.append(f"  [POTENTIEL] {link}")

        lines.extend(
            [
                "",
                f"Google \"username\" : https://www.google.com/search?q={quote_plus(chr(34) + user.name + chr(34))}",
                f"Google ID         : https://www.google.com/search?q={quote_plus(chr(34) + str(user.id) + chr(34))}",
                f"Discord.id Lookup : https://discord.id/?prefill={user.id}",
                "",
            ]
        )
        return "\n".join(lines)

    async def _scan_handle(self, handle: str) -> dict[str, Any]:
        session = self.bot.http_session
        api_coros = [
            _probe_github_api(session, handle),
            _probe_reddit_api(session, handle),
            _probe_mojang_api(session, handle),
            _probe_chess_api(session, handle),
        ]
        passive_coros = [_probe_passive_platform(session, spec, handle) for spec in _PASSIVE_PLATFORMS]

        api_results, passive_results = await asyncio.gather(
            asyncio.gather(*api_coros, return_exceptions=True),
            asyncio.gather(*passive_coros, return_exceptions=True),
        )

        rich_hits = [res for res in api_results if isinstance(res, str)]
        found_links: list[str] = []
        potential_links: list[str] = []
        for res in passive_results:
            if isinstance(res, tuple):
                name, tag, url = res
                if tag == "found":
                    found_links.append(f"[{name}]({url})")
                elif tag == "potential":
                    potential_links.append(f"[{name}]({url})")

        return {
            "handle": handle,
            "rich_hits": rich_hits,
            "found_links": found_links,
            "potential_links": potential_links,
        }

    async def run_osint_report(
        self,
        interaction: discord.Interaction,
        user_id: int,
    ) -> None:
        """Execute deep OSINT checks and reply ephemerally with 2 structured embeds."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        try:
            user = await self.bot.fetch_user(user_id)
        except discord.NotFound:
            await interaction.followup.send(
                f"Utilisateur introuvable sur Discord (`{user_id}`).",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Impossible de récupérer le profil Discord : {exc}",
                ephemeral=True,
            )
            return

        avatar_hash = user.avatar.key if user.avatar else None
        await self.bot.db.upsert_user_profile(
            user.id,
            user.name,
            getattr(user, "global_name", None),
            avatar_hash,
        )

        handles: list[str] = []
        if _HANDLE_RE.match(user.name):
            handles.append(user.name)
        global_name = getattr(user, "global_name", None)
        if (
            global_name
            and " " not in global_name
            and global_name.lower() != user.name.lower()
            and _HANDLE_RE.match(global_name)
        ):
            handles.append(global_name)

        (
            handle_scans,
            history,
            same_avatar_users,
            similar_flagged,
            profile_changes,
            watch_matches,
        ) = await asyncio.gather(
            asyncio.gather(*(self._scan_handle(h) for h in handles))
            if handles
            else asyncio.sleep(0, result=[]),
            self.bot.db.get_user_history(user.id, limit=25),
            self.bot.db.find_users_by_avatar_hash(avatar_hash, user.id),
            self.bot.db.find_similar_flagged_users(user.name, user.id),
            self.bot.db.get_profile_changes(user.id, limit=20),
            self.bot.db.match_watch_entries(
                user_id=user.id,
                username=user.name,
                global_name=global_name,
                avatar_hash=avatar_hash,
            ),
        )

        guild = interaction.guild or self.bot.get_guild(self.bot.config.guild_id)

        # --- Embed 1: Discord Profile & Internal Correlation ---
        full_avatar_url = user.display_avatar.with_size(1024).url
        badges = format_public_flags(user.public_flags)
        badges_str = ", ".join(badges) if badges else "Aucun"
        accent_str = f"`#{user.accent_color.value:06X}`" if user.accent_color else "Aucune"
        banner_str = (
            f"[Voir la bannière]({user.banner.with_size(1024).url})"
            if user.banner
            else "Aucune"
        )
        age_days = max(0, (datetime.now(timezone.utc) - user.created_at).days)

        nitro_signals: list[str] = []
        if user.avatar and user.avatar.is_animated():
            nitro_signals.append("Avatar animé")
        if user.banner:
            nitro_signals.append("Bannière")
        if getattr(user, "avatar_decoration_data", None) or getattr(user, "avatar_decoration", None):
            nitro_signals.append("Décoration d'avatar")
        nitro_str = ", ".join(nitro_signals) if nitro_signals else "Aucun indice visible"

        homoglyph_alerts: list[str] = []
        if has_suspicious_homoglyphs(user.name):
            homoglyph_alerts.append("username")
        if has_suspicious_homoglyphs(global_name):
            homoglyph_alerts.append("nom global")
        homoglyph_str = (
            f"⚠️ Mixte Latin/Cyrillique-Grec détecté ({', '.join(homoglyph_alerts)})"
            if homoglyph_alerts
            else "RAS"
        )

        mutual_guilds = [g.name for g in self.bot.guilds if g.get_member(user.id) is not None]
        mutual_str = ", ".join(mutual_guilds) if mutual_guilds else "Aucun (en commun avec le bot)"

        embed_discord = discord.Embed(
            title=f"🔍 Rapport OSINT (1/2) — {user.name}",
            color=user.accent_color or COLOR_INFO,
            timestamp=datetime.now(timezone.utc),
        )
        embed_discord.set_thumbnail(url=full_avatar_url)
        if user.banner:
            embed_discord.set_image(url=user.banner.with_size(1024).url)

        avatar_hash_str = f"`{avatar_hash}`" if avatar_hash else "Défaut Discord"
        embed_discord.add_field(
            name="Profil Discord",
            value=(
                f"**Identité :** {format_user_searchable(user)}\n"
                f"**Créé le :** {format_ts(user.created_at, 'F')} ({format_ts(user.created_at, 'R')} · {age_days} j)\n"
                f"**Badges :** {badges_str}\n"
                f"**Nitro / Cosmétiques :** {nitro_str}\n"
                f"**Homoglyphes :** {homoglyph_str}\n"
                f"**Couleur d'accent :** {accent_str} · **Bannière :** {banner_str}\n"
                f"**Avatar HD :** [Pleine résolution]({full_avatar_url}) (hash : {avatar_hash_str})\n"
                f"**Serveurs communs (bot) :** {truncate(mutual_str, 220)}"
            ),
            inline=False,
        )

        # Internal correlation
        corr_lines: list[str] = []
        if watch_matches:
            watch_parts = [
                f"[{m['list_type'].upper()} #{m['id']}] `{m['match_type']}`=`{m['match_value']}`"
                for m in watch_matches[:4]
            ]
            corr_lines.append("🚨 **Watchlist / Blacklist :** " + ", ".join(watch_parts))

        if same_avatar_users:
            matched_avatars = [
                format_user_searchable(
                    user_id=row["user_id"],
                    fallback_username=row.get("username"),
                    fallback_global_name=row.get("global_name"),
                )
                for row in same_avatar_users[:5]
            ]
            corr_lines.append("⚠️ **Même hash d'avatar que :** " + ", ".join(matched_avatars))
        else:
            corr_lines.append("• Aucun autre compte connu avec le même avatar.")

        if similar_flagged:
            sim_parts = [
                f"{format_user_searchable(user_id=r['user_id'], fallback_username=r['username'], fallback_global_name=r['global_name'])} "
                f"({r['event_type']}, {int(r['similarity'] * 100)}%)"
                for r in similar_flagged[:4]
            ]
            corr_lines.append("⚠️ **Pseudo proche d'un compte refusé/banni :** " + " ; ".join(sim_parts))
        else:
            corr_lines.append("• Aucun pseudo proche parmi les comptes refusés/bannis.")

        embed_discord.add_field(
            name="Corrélation interne (SQLite)",
            value=truncate("\n".join(corr_lines), 950),
            inline=False,
        )

        history_text = await self._format_history_lines(history, guild)
        embed_discord.add_field(
            name="Historique interne (SQLite)",
            value=history_text,
            inline=False,
        )

        embed_discord.add_field(
            name="Changements d'identité (SQLite)",
            value=self._format_profile_changes(profile_changes),
            inline=False,
        )

        # --- Embed 2: External OSINT, APIs & Pivots ---
        embed_ext = discord.Embed(
            title=f"🌐 OSINT Externe & Pivots (2/2) — {user.name}",
            color=user.accent_color or COLOR_INFO,
            timestamp=datetime.now(timezone.utc),
        )

        if user.avatar is not None:
            reverse_text = _build_reverse_image_links(full_avatar_url)
        else:
            reverse_text = "Avatar par défaut Discord — recherche inversée ignorée."
        embed_ext.add_field(
            name="Recherche inversée sur l'avatar",
            value=reverse_text,
            inline=False,
        )

        if handle_scans:
            for scan in handle_scans:
                section_lines: list[str] = []
                if scan["rich_hits"]:
                    section_lines.append("**APIs publiques confirmées :**\n" + "\n".join(scan["rich_hits"]))
                if scan["found_links"]:
                    section_lines.append("✅ **Profils trouvés :** " + " · ".join(scan["found_links"]))
                if scan["potential_links"]:
                    section_lines.append("⚠️ **Potentiels (à vérifier) :** " + " · ".join(scan["potential_links"]))
                if not section_lines:
                    section_lines.append("Aucun profil public détecté automatiquement.")
                embed_ext.add_field(
                    name=f"Empreinte numérique — `{scan['handle']}`",
                    value=truncate("\n".join(section_lines), 1000),
                    inline=False,
                )
        else:
            embed_ext.add_field(
                name="Empreinte numérique",
                value="Pseudo non compatible avec une recherche d'identifiant standard.",
                inline=False,
            )

        embed_ext.add_field(
            name="Google Dorks & Pivots",
            value=_build_google_dorks(user.name, user.id),
            inline=False,
        )
        embed_ext.set_footer(
            text=f"Note : Discord ne permet à aucun bot de lister les serveurs privés externes d'un compte • ID {user.id}"
        )

        dossier_text = self._build_txt_dossier(
            user=user,
            global_name=global_name,
            age_days=age_days,
            badges_str=badges_str,
            nitro_str=nitro_str,
            homoglyph_str=homoglyph_str,
            accent_str=accent_str,
            full_avatar_url=full_avatar_url,
            avatar_hash=avatar_hash,
            banner_url=user.banner.with_size(1024).url if user.banner else None,
            mutual_str=mutual_str,
            watch_matches=watch_matches,
            same_avatar_users=same_avatar_users,
            similar_flagged=similar_flagged,
            profile_changes=profile_changes,
            history=history,
            handle_scans=handle_scans,
        )
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", user.name).strip("_") or "user"
        export_view = OSINTExportView(
            dossier_text=dossier_text,
            filename=f"osint_{safe_name}_{user.id}.txt",
        )
        await interaction.followup.send(
            embeds=[embed_discord, embed_ext],
            view=export_view,
            ephemeral=True,
        )

    @app_commands.command(
        name="osint",
        description="Lance une pré-analyse OSINT approfondie sur un utilisateur Discord (réponse éphémère).",
    )
    @app_commands.describe(user="Membre, mention ou ID Discord à analyser")
    @admin_only_check()
    async def osint_command(
        self,
        interaction: discord.Interaction,
        user: discord.User,
    ) -> None:
        await self.run_osint_report(interaction, user.id)


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(OSINTCog(bot))
