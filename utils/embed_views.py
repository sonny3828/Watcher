"""Persistent interactive Discord components, modals, and interaction router."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord

from utils.helpers import format_user_searchable, is_admin, truncate

if TYPE_CHECKING:
    from bot import WatcherBot

logger = logging.getLogger("watcher.embed_views")

EMB_PREFIX = "emb:"
EMB_PREVIEW_PREFIX = "emb_preview:"
EMB_THREAD_CLOSE_PREFIX = "emb_thread_close:"

_CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([a-zA-Z0-9_]{1,32}):(\d{15,22})>$")
_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")

_BUTTON_STYLE_MAP: dict[str, discord.ButtonStyle] = {
    "link": discord.ButtonStyle.link,
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}

_CHANNEL_TYPE_MAP: dict[str, discord.ChannelType] = {
    "text": discord.ChannelType.text,
    "voice": discord.ChannelType.voice,
    "category": discord.ChannelType.category,
    "news": discord.ChannelType.news,
    "announcement": discord.ChannelType.news,
    "stage": discord.ChannelType.stage_voice,
    "forum": discord.ChannelType.forum,
    "media": getattr(discord.ChannelType, "media", discord.ChannelType.forum),
    "public_thread": discord.ChannelType.public_thread,
    "private_thread": discord.ChannelType.private_thread,
}


def parse_component_emoji(raw: Any) -> discord.PartialEmoji | str | None:
    """Safely parse a Unicode or custom Discord emoji without raising."""
    if raw is None or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _CUSTOM_EMOJI_RE.match(cleaned)
    if match:
        return discord.PartialEmoji(
            name=match.group(2),
            id=int(match.group(3)),
            animated=bool(match.group(1)),
        )
    return cleaned


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _make_custom_id(
    spec: dict[str, Any],
    *,
    fallback_key: str,
    prefix: str,
    used_ids: set[str] | None = None,
) -> str:
    raw_id = spec.get("custom_id")
    if isinstance(raw_id, str) and raw_id.strip():
        key = _SAFE_KEY_RE.sub("_", raw_id.strip())[:70] or fallback_key
    else:
        key = fallback_key

    candidate = f"{prefix}{key}"[:100]
    if used_ids is not None:
        base = candidate[:92]
        suffix = 1
        while candidate in used_ids:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used_ids.add(candidate)
    return candidate


# ----------------------------------------------------------------------
# Component builders (Classic View & Components V2)
# ----------------------------------------------------------------------


def build_interactive_item(
    spec: dict[str, Any],
    *,
    idx: int,
    preview: bool = False,
    allow_row: bool = True,
    used_ids: set[str] | None = None,
) -> tuple[discord.ui.Item[Any], str | None, dict[str, Any] | None]:
    """Build a Discord UI item and return (item, custom_id_or_None, stored_config_or_None)."""
    prefix = EMB_PREVIEW_PREFIX if preview else EMB_PREFIX
    ctype = spec["type"]
    row = spec.get("row") if allow_row else None

    if ctype == "button":
        style_name = spec.get("style", "primary")
        style = _BUTTON_STYLE_MAP.get(style_name, discord.ButtonStyle.primary)
        emoji = parse_component_emoji(spec.get("emoji"))
        label = spec.get("label")

        if style == discord.ButtonStyle.link:
            btn = discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=label,
                emoji=emoji,
                url=spec["url"],
                row=row,
            )
            return btn, None, None

        cid = _make_custom_id(spec, fallback_key=f"b{idx}", prefix=prefix, used_ids=used_ids)
        btn = discord.ui.Button(
            style=style,
            label=label,
            emoji=emoji,
            custom_id=cid,
            row=row,
        )
        return btn, cid, dict(spec)

    if ctype == "select":
        cid = _make_custom_id(spec, fallback_key=f"s{idx}", prefix=prefix, used_ids=used_ids)
        options = [
            discord.SelectOption(
                label=opt["label"],
                value=opt["value"],
                description=opt.get("description"),
                emoji=parse_component_emoji(opt.get("emoji")),
            )
            for opt in spec.get("options", [])
        ]
        sel = discord.ui.Select(
            custom_id=cid,
            placeholder=spec.get("placeholder"),
            min_values=int(spec.get("min_values", 1)),
            max_values=int(spec.get("max_values", 1)),
            options=options,
            row=row,
        )
        return sel, cid, dict(spec)

    # Native selects
    cid = _make_custom_id(spec, fallback_key=f"n{idx}", prefix=prefix, used_ids=used_ids)
    placeholder = spec.get("placeholder")
    min_v = int(spec.get("min_values", 1))
    max_v = int(spec.get("max_values", 1))

    if ctype == "user_select":
        item: discord.ui.Item[Any] = discord.ui.UserSelect(
            custom_id=cid,
            placeholder=placeholder,
            min_values=min_v,
            max_values=max_v,
            row=row,
        )
    elif ctype == "channel_select":
        raw_ctypes = spec.get("channel_types") or []
        mapped_ctypes = [_CHANNEL_TYPE_MAP[ct] for ct in raw_ctypes if ct in _CHANNEL_TYPE_MAP]
        item = discord.ui.ChannelSelect(
            custom_id=cid,
            placeholder=placeholder,
            min_values=min_v,
            max_values=max_v,
            channel_types=mapped_ctypes or discord.utils.MISSING,
            row=row,
        )
    elif ctype == "role_select_native":
        item = discord.ui.RoleSelect(
            custom_id=cid,
            placeholder=placeholder,
            min_values=min_v,
            max_values=max_v,
            row=row,
        )
    elif ctype == "mentionable_select":
        item = discord.ui.MentionableSelect(
            custom_id=cid,
            placeholder=placeholder,
            min_values=min_v,
            max_values=max_v,
            row=row,
        )
    else:  # pragma: no cover - guarded by validator
        raise ValueError(f"Type de composant inconnu : {ctype}")

    return item, cid, dict(spec)


def build_classic_view(
    components_spec: list[dict[str, Any]],
    *,
    preview: bool = False,
) -> tuple[discord.ui.View | None, dict[str, dict[str, Any]]]:
    """Build a persistent discord.ui.View from classic component specifications."""
    if not components_spec:
        return None, {}

    view = discord.ui.View(timeout=None)
    components_map: dict[str, dict[str, Any]] = {}
    used_ids: set[str] = set()

    for idx, spec in enumerate(components_spec):
        item, cid, cfg = build_interactive_item(
            spec,
            idx=idx,
            preview=preview,
            allow_row=True,
            used_ids=used_ids,
        )
        view.add_item(item)
        if cid and cfg is not None:
            components_map[cid] = cfg

    return view, components_map


def build_thread_close_view(
    thread_id: int,
    owner_id: int,
    label: str = "Fermer / Archiver le fil",
) -> discord.ui.View:
    """Build the persistent close/archive button placed inside created private threads."""
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            style=discord.ButtonStyle.danger,
            label=truncate(label, 80),
            emoji="🔒",
            custom_id=f"{EMB_THREAD_CLOSE_PREFIX}{thread_id}:{owner_id}",
        )
    )
    return view


# ----------------------------------------------------------------------
# Dynamic Modal
# ----------------------------------------------------------------------


class DynamicEmbedModal(discord.ui.Modal):
    """Dynamic 1..5 field modal that forwards submissions to a target Discord channel."""

    def __init__(
        self,
        *,
        bot: WatcherBot,
        title: str,
        target_channel_id: int,
        modal_fields: list[dict[str, Any]],
        confirm_message: str | None = None,
    ) -> None:
        super().__init__(title=truncate(title, 45))
        self.bot = bot
        self.target_channel_id = target_channel_id
        self.confirm_message = confirm_message or "✅ Votre formulaire a bien été envoyé."
        self._inputs: list[tuple[str, discord.ui.TextInput[Any]]] = []

        for mf in modal_fields[:5]:
            style = (
                discord.TextStyle.paragraph
                if mf.get("style") == "paragraph"
                else discord.TextStyle.short
            )
            text_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
                label=truncate(mf["label"], 45),
                style=style,
                placeholder=truncate(mf["placeholder"], 100) if mf.get("placeholder") else None,
                required=bool(mf.get("required", True)),
                max_length=int(mf["max_length"]) if mf.get("max_length") else 1000,
            )
            self._inputs.append((mf["label"], text_input))
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title=f"📋 {self.title}",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(
            name=f"{interaction.user} (ID: {interaction.user.id})",
            icon_url=interaction.user.display_avatar.url,
        )
        embed.description = f"**Auteur :** {format_user_searchable(interaction.user)}"

        for label, field_input in self._inputs:
            val = field_input.value.strip() if field_input.value else "*Non renseigné*"
            embed.add_field(
                name=truncate(label, 256),
                value=truncate(val, 1024),
                inline=False,
            )
        embed.set_footer(text=f"User ID: {interaction.user.id}")

        channel = self.bot.get_channel(self.target_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.target_channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.abc.Messageable):
            await _safe_ephemeral(
                interaction,
                "❌ Impossible d'envoyer le formulaire : salon cible introuvable ou inaccessible.",
            )
            return

        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            await _safe_ephemeral(
                interaction,
                "❌ Permission insuffisante pour poster dans le salon cible.",
            )
            return
        except discord.HTTPException as exc:
            logger.error("Erreur HTTP envoi modal vers %s : %s", self.target_channel_id, exc)
            await _safe_ephemeral(
                interaction,
                "❌ Une erreur Discord est survenue lors de l'envoi du formulaire.",
            )
            return

        await _safe_ephemeral(interaction, self.confirm_message)


# ----------------------------------------------------------------------
# Safe interaction reply helper
# ----------------------------------------------------------------------


async def _safe_ephemeral(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embeds: list[discord.Embed] | None = None,
) -> None:
    kwargs: dict[str, Any] = {"ephemeral": True}
    if content is not None:
        kwargs["content"] = content
    if embeds:
        kwargs["embeds"] = embeds

    try:
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)
    except discord.HTTPException as exc:
        logger.warning("Impossible de répondre à l'interaction %s : %s", interaction.id, exc)


# ----------------------------------------------------------------------
# Persistent Interaction Router
# ----------------------------------------------------------------------


async def _handle_thread_close(bot: WatcherBot, interaction: discord.Interaction, custom_id: str) -> None:
    payload = custom_id[len(EMB_THREAD_CLOSE_PREFIX) :]
    parts = payload.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await _safe_ephemeral(interaction, "❌ Identifiant de fil invalide.")
        return

    thread_id = int(parts[0])
    owner_id = int(parts[1])
    channel = interaction.channel

    if not isinstance(channel, discord.Thread):
        await _safe_ephemeral(interaction, "❌ Ce bouton ne peut être utilisé que dans un fil.")
        return

    is_owner = interaction.user.id == owner_id
    has_manage = (
        isinstance(interaction.user, discord.Member)
        and channel.permissions_for(interaction.user).manage_threads
    )
    user_is_admin = is_admin(
        interaction.user,
        bot.config.admin_role_id,
        bot.config.admin_user_ids,
    )

    if not (is_owner or has_manage or user_is_admin):
        await _safe_ephemeral(
            interaction,
            "⛔ Seul le créateur du fil ou un membre du staff peut fermer ce fil.",
        )
        return

    await _safe_ephemeral(interaction, "🔒 Fil fermé et archivé.")
    await bot.db.delete_embed_active_thread(thread_id)

    try:
        await channel.send(f"🔒 Fil fermé par {interaction.user.mention}.")
    except discord.HTTPException:
        pass

    try:
        await channel.edit(
            archived=True,
            locked=True,
            reason=f"Fermé via bouton par {interaction.user} ({interaction.user.id})",
        )
    except discord.Forbidden:
        await _safe_ephemeral(
            interaction,
            "⚠️ Je n'ai pas la permission d'archiver/verrouiller ce fil (`Manage Threads`).",
        )
    except discord.HTTPException as exc:
        logger.warning("Erreur archivage fil %s : %s", thread_id, exc)


async def _handle_toggle_role(interaction: discord.Interaction, cfg: dict[str, Any]) -> None:
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await _safe_ephemeral(interaction, "❌ Action disponible uniquement sur un serveur.")
        return

    role_id = _parse_int(cfg.get("role_id"))
    role = guild.get_role(role_id) if role_id else None
    if role is None:
        await _safe_ephemeral(interaction, "❌ Ce rôle n'existe plus sur le serveur.")
        return

    try:
        if role in member.roles:
            await member.remove_roles(role, reason="Interactive Embed toggle_role")
            await _safe_ephemeral(interaction, f"➖ Rôle {role.mention} retiré.")
        else:
            await member.add_roles(role, reason="Interactive Embed toggle_role")
            await _safe_ephemeral(interaction, f"➕ Rôle {role.mention} attribué.")
    except discord.Forbidden:
        await _safe_ephemeral(
            interaction,
            "❌ Impossible de modifier ce rôle (hiérarchie des rôles ou permission `Manage Roles` insuffisante).",
        )
    except discord.HTTPException as exc:
        logger.error("Erreur HTTP toggle_role %s : %s", role.id, exc)
        await _safe_ephemeral(interaction, "❌ Erreur Discord lors de la modification du rôle.")


async def _handle_create_thread(
    bot: WatcherBot,
    interaction: discord.Interaction,
    custom_id: str,
    cfg: dict[str, Any],
) -> None:
    from utils.embed_engine import build_embed_from_dict

    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member) or interaction.message is None:
        await _safe_ephemeral(interaction, "❌ Action disponible uniquement sur un serveur.")
        return

    await interaction.response.defer(ephemeral=True)

    # Anti-duplicate active thread check per user + button
    existing = await bot.db.get_embed_active_thread(
        interaction.message.id,
        custom_id,
        member.id,
    )
    if existing is not None:
        tid = int(existing["thread_id"])
        thread_obj = guild.get_thread(tid)
        if thread_obj is None:
            try:
                fetched = await bot.fetch_channel(tid)
                if isinstance(fetched, discord.Thread):
                    thread_obj = fetched
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                thread_obj = None

        if thread_obj is not None and not thread_obj.archived:
            await _safe_ephemeral(
                interaction,
                f"ℹ️ Vous avez déjà un fil actif ouvert ici : {thread_obj.mention} ({thread_obj.jump_url}).",
            )
            return
        await bot.db.delete_embed_active_thread(tid)

    # Resolve parent TextChannel
    parent_id = _parse_int(cfg.get("parent_channel_id"))
    parent_channel: discord.abc.GuildChannel | None = None
    if parent_id:
        parent_channel = guild.get_channel(parent_id)
        if parent_channel is None:
            try:
                fetched_ch = await bot.fetch_channel(parent_id)
                if isinstance(fetched_ch, discord.abc.GuildChannel):
                    parent_channel = fetched_ch
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                parent_channel = None
    else:
        ch = interaction.channel
        if isinstance(ch, discord.Thread):
            parent_channel = ch.parent
        elif isinstance(ch, discord.abc.GuildChannel):
            parent_channel = ch

    if not isinstance(parent_channel, discord.TextChannel):
        await _safe_ephemeral(
            interaction,
            "❌ Le salon parent doit être un salon textuel standard pour créer un fil privé.",
        )
        return

    raw_name = str(cfg.get("thread_name") or "ticket-{{username}}")
    thread_name = (
        raw_name.replace("{{username}}", member.name)
        .replace("{{display_name}}", member.display_name)
        .replace("{{user_id}}", str(member.id))
    ).strip() or f"ticket-{member.name}"
    thread_name = thread_name[:100]

    try:
        thread = await parent_channel.create_thread(
            name=thread_name,
            type=discord.ChannelType.private_thread,
            invitable=False,
            reason=f"Fil interactif ouvert par {member} ({member.id})",
        )
        await thread.add_user(member)
    except discord.Forbidden:
        await _safe_ephemeral(
            interaction,
            "❌ Permission insuffisante pour créer un fil privé (`Create Private Threads`).",
        )
        return
    except discord.HTTPException as exc:
        logger.error("Erreur création fil privé : %s", exc)
        await _safe_ephemeral(interaction, "❌ Erreur Discord lors de la création du fil.")
        return

    await bot.db.add_embed_active_thread(
        thread_id=thread.id,
        guild_id=guild.id,
        source_message_id=interaction.message.id,
        component_id=custom_id,
        user_id=member.id,
    )

    staff_mentions = [
        f"<@&{rid}>"
        for raw_rid in (cfg.get("staff_role_ids") or [])
        if (rid := _parse_int(raw_rid)) is not None
    ]
    mention_line = f"{member.mention}"
    if staff_mentions:
        mention_line += " · " + " ".join(staff_mentions)

    welcome_embed = None
    if isinstance(cfg.get("welcome_embed"), dict):
        welcome_embed = build_embed_from_dict(cfg["welcome_embed"])

    close_label = str(cfg.get("close_button_label") or "Fermer / Archiver le fil")
    close_view = build_thread_close_view(thread.id, member.id, label=close_label)

    try:
        await thread.send(
            content=mention_line,
            embed=welcome_embed,
            view=close_view,
            allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
        )
    except discord.HTTPException as exc:
        logger.warning("Impossible d'envoyer le message d'accueil dans le fil %s : %s", thread.id, exc)

    await _safe_ephemeral(
        interaction,
        f"✅ Fil privé créé : {thread.mention} ({thread.jump_url}).",
    )


async def _handle_role_select(interaction: discord.Interaction, cfg: dict[str, Any]) -> None:
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await _safe_ephemeral(interaction, "❌ Action disponible uniquement sur un serveur.")
        return

    selected_values = set((interaction.data or {}).get("values") or [])
    options = cfg.get("options") or []
    exclusive = bool(cfg.get("exclusive", False))

    option_role_map: dict[str, int] = {}
    all_menu_role_ids: set[int] = set()
    for opt in options:
        rid = _parse_int(opt.get("role_id"))
        val = opt.get("value")
        if rid and isinstance(val, str):
            option_role_map[val] = rid
            all_menu_role_ids.add(rid)

    desired_role_ids = {option_role_map[v] for v in selected_values if v in option_role_map}
    member_role_ids = {r.id for r in member.roles}

    to_add: list[discord.Role] = []
    to_remove: list[discord.Role] = []

    for rid in desired_role_ids:
        if rid not in member_role_ids:
            role = guild.get_role(rid)
            if role is not None:
                to_add.append(role)

    if exclusive or not exclusive:
        # Remove roles belonging to this menu that were NOT selected
        for rid in all_menu_role_ids - desired_role_ids:
            if rid in member_role_ids:
                role = guild.get_role(rid)
                if role is not None:
                    to_remove.append(role)

    errors: list[str] = []
    added_mentions: list[str] = []
    removed_mentions: list[str] = []

    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="Interactive Embed role_select")
            removed_mentions.extend(r.mention for r in to_remove)
        except (discord.Forbidden, discord.HTTPException):
            for role in to_remove:
                try:
                    await member.remove_roles(role, reason="Interactive Embed role_select")
                    removed_mentions.append(role.mention)
                except (discord.Forbidden, discord.HTTPException):
                    errors.append(role.name)

    if to_add:
        try:
            await member.add_roles(*to_add, reason="Interactive Embed role_select")
            added_mentions.extend(r.mention for r in to_add)
        except (discord.Forbidden, discord.HTTPException):
            for role in to_add:
                try:
                    await member.add_roles(role, reason="Interactive Embed role_select")
                    added_mentions.append(role.mention)
                except (discord.Forbidden, discord.HTTPException):
                    errors.append(role.name)

    parts: list[str] = []
    if added_mentions:
        parts.append("➕ **Ajouté(s) :** " + ", ".join(added_mentions))
    if removed_mentions:
        parts.append("➖ **Retiré(s) :** " + ", ".join(removed_mentions))
    if not added_mentions and not removed_mentions and not errors:
        parts.append("✅ Vos rôles sont déjà à jour.")
    if errors:
        parts.append(
            "⚠️ **Permission/hiérarchie insuffisante pour :** " + ", ".join(errors)
        )

    await _safe_ephemeral(interaction, "\n".join(parts))


async def _handle_info_select(interaction: discord.Interaction, cfg: dict[str, Any]) -> None:
    from utils.embed_engine import build_embed_from_dict

    selected_values = (interaction.data or {}).get("values") or []
    options_by_val = {
        opt["value"]: opt for opt in (cfg.get("options") or []) if isinstance(opt, dict) and "value" in opt
    }

    embeds: list[discord.Embed] = []
    for val in selected_values:
        opt = options_by_val.get(val)
        if opt and isinstance(opt.get("payload_embed"), dict):
            embeds.append(build_embed_from_dict(opt["payload_embed"]))

    if not embeds:
        await _safe_ephemeral(interaction, "❌ Aucune fiche d'information associée à cette sélection.")
        return

    await _safe_ephemeral(interaction, embeds=embeds[:10])


def _format_native_selection(
    interaction: discord.Interaction,
    ctype: str,
) -> list[str]:
    data = interaction.data or {}
    raw_values = [str(v) for v in (data.get("values") or [])]
    resolved = data.get("resolved") or {}
    guild = interaction.guild
    formatted: list[str] = []

    for val in raw_values:
        if not val.isdigit():
            formatted.append(f"`{val}`")
            continue
        eid = int(val)
        if ctype == "user_select":
            formatted.append(f"<@{eid}> (`{eid}`)")
        elif ctype == "channel_select":
            formatted.append(f"<#{eid}> (`{eid}`)")
        elif ctype == "role_select_native":
            formatted.append(f"<@&{eid}> (`{eid}`)")
        else:  # mentionable_select
            if str(eid) in (resolved.get("roles") or {}) or (guild and guild.get_role(eid)):
                formatted.append(f"<@&{eid}> (`{eid}`)")
            else:
                formatted.append(f"<@{eid}> (`{eid}`)")

    return formatted


async def _handle_native_select(
    bot: WatcherBot,
    interaction: discord.Interaction,
    cfg: dict[str, Any],
) -> None:
    ctype = str(cfg.get("type", ""))
    action = cfg.get("action")
    selected = _format_native_selection(interaction, ctype)
    selection_text = "\n".join(f"• {item}" for item in selected) if selected else "*Aucune sélection*"

    if action == "ephemeral_ack":
        template = cfg.get("confirm_message")
        if isinstance(template, str) and template.strip():
            if "{{selection}}" in template:
                msg = template.replace("{{selection}}", ", ".join(selected) or "Aucune")
            else:
                msg = f"{template}\n{selection_text}"
        else:
            msg = f"✅ **Sélection enregistrée :**\n{selection_text}"
        await _safe_ephemeral(interaction, truncate(msg, 1950))
        return

    if action == "log_selection":
        target_id = _parse_int(cfg.get("target_channel_id"))
        channel = bot.get_channel(target_id) if target_id else None
        if channel is None and target_id:
            try:
                channel = await bot.fetch_channel(target_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.abc.Messageable):
            await _safe_ephemeral(
                interaction,
                "❌ Salon de log introuvable ou inaccessible.",
            )
            return

        embed = discord.Embed(
            title="📌 Sélection enregistrée",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(
            name=f"{interaction.user} (ID: {interaction.user.id})",
            icon_url=interaction.user.display_avatar.url,
        )
        embed.description = (
            f"**Auteur :** {format_user_searchable(interaction.user)}\n"
            f"**Éléments sélectionnés ({len(selected)}) :**\n{truncate(selection_text, 3200)}"
        )
        embed.set_footer(text=f"User ID: {interaction.user.id}")

        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            await _safe_ephemeral(
                interaction,
                "❌ Permission insuffisante pour envoyer le log dans le salon cible.",
            )
            return
        except discord.HTTPException as exc:
            logger.error("Erreur HTTP log_selection : %s", exc)
            await _safe_ephemeral(interaction, "❌ Erreur Discord lors de l'envoi du log.")
            return

        confirm = cfg.get("confirm_message") or "✅ Votre sélection a bien été transmise."
        if isinstance(confirm, str) and "{{selection}}" in confirm:
            confirm = confirm.replace("{{selection}}", ", ".join(selected) or "Aucune")
        await _safe_ephemeral(interaction, truncate(str(confirm), 1950))


async def handle_embed_interaction(bot: WatcherBot, interaction: discord.Interaction) -> None:
    """Route all persistent interactive embed component interactions."""
    if interaction.type != discord.InteractionType.component:
        return

    data = interaction.data or {}
    custom_id = data.get("custom_id")
    if not isinstance(custom_id, str):
        return

    if custom_id.startswith(EMB_PREVIEW_PREFIX):
        await _safe_ephemeral(
            interaction,
            "👁️ **Mode aperçu :** les composants interactifs deviendront actifs après publication via `/embed send`.",
        )
        return

    if custom_id.startswith(EMB_THREAD_CLOSE_PREFIX):
        await _handle_thread_close(bot, interaction, custom_id)
        return

    if not custom_id.startswith(EMB_PREFIX):
        return

    if interaction.message is None:
        return

    try:
        record = await bot.db.get_interactive_message(interaction.message.id)
        if record is None:
            await _safe_ephemeral(
                interaction,
                "⚠️ Ce message interactif n'est plus enregistré ou a été remplacé.",
            )
            return

        components_map = json.loads(record["components_json"])
        cfg = components_map.get(custom_id)
        if not isinstance(cfg, dict):
            await _safe_ephemeral(
                interaction,
                "⚠️ Ce composant n'est plus actif sur ce message.",
            )
            return

        # Required role check
        req_role_id = _parse_int(cfg.get("required_role_id"))
        if req_role_id is not None:
            member = interaction.user
            has_role = isinstance(member, discord.Member) and any(
                r.id == req_role_id for r in member.roles
            )
            if not has_role:
                await _safe_ephemeral(
                    interaction,
                    f"⛔ Accès refusé : le rôle <@&{req_role_id}> est requis pour utiliser ce composant.",
                )
                return

        ctype = cfg.get("type")
        action = cfg.get("action")

        if ctype == "button":
            if action == "toggle_role":
                await _handle_toggle_role(interaction, cfg)
            elif action == "ephemeral_embed":
                from utils.embed_engine import build_embed_from_dict

                emb = build_embed_from_dict(cfg["payload_embed"])
                await _safe_ephemeral(interaction, embeds=[emb])
            elif action == "modal":
                target_id = _parse_int(cfg.get("target_channel_id"))
                if not target_id:
                    await _safe_ephemeral(interaction, "❌ Salon cible du formulaire invalide.")
                    return
                modal = DynamicEmbedModal(
                    bot=bot,
                    title=str(cfg.get("title") or "Formulaire"),
                    target_channel_id=target_id,
                    modal_fields=cfg.get("modal_fields") or [],
                    confirm_message=cfg.get("confirm_message"),
                )
                await interaction.response.send_modal(modal)
            elif action == "create_thread":
                await _handle_create_thread(bot, interaction, custom_id, cfg)
            else:
                await _safe_ephemeral(interaction, "❌ Action bouton inconnue.")

        elif ctype == "select":
            if action == "role_select":
                await _handle_role_select(interaction, cfg)
            elif action == "info_select":
                await _handle_info_select(interaction, cfg)
            else:
                await _safe_ephemeral(interaction, "❌ Action de menu inconnue.")

        elif ctype in {"user_select", "channel_select", "role_select_native", "mentionable_select"}:
            await _handle_native_select(bot, interaction, cfg)

        else:
            await _safe_ephemeral(interaction, "❌ Type de composant inconnu.")

    except Exception:
        logger.exception("Erreur lors du traitement de l'interaction composant %s", custom_id)
        await _safe_ephemeral(
            interaction,
            "❌ Une erreur interne est survenue lors du traitement de cette interaction.",
        )
